# coding: utf-8
"""
qwen_asr_vllm：配置 fail-fast、纯函数、本地假 vLLM 并发保序，以及工厂/预检/部署路由。

不依赖真实 GPU 或外网。HTTP 行为由本文件里的 aiohttp 假侧车锁死。
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import wave
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from aiohttp import web

import config_server
from config_server import QwenASRVLLMArgs, ServerConfig
from core.server.engines.base import EngineCapabilities
from core.server.engines.factory import EngineFactory
from core.server.engines.qwen_asr_vllm.asr_engine import (
    QwenASRVLLMEngine,
    VLLMEngineConfig,
    build_chat_payload,
    encode_pcm16_wav_bytes,
    normalize_iso_language,
    strip_qwen3_asr_tags,
)
from core.server.reorder_merger import ReorderMerger
from core.server.schema import Task
from core.server.segmenter import engine_segment_limit
from core.server.state import WorkerState
from core.server.worker.pipeline import TaskPipeline

REPO_ROOT = Path(__file__).resolve().parents[1]
_VLLM_ENV_KEYS = (
    "CW_VLLM_BASE_URL",
    "CW_VLLM_MODEL",
    "CW_VLLM_API_KEY",
    "CW_VLLM_ENDPOINT",
    "CW_VLLM_BATCH_SIZE",
    "CW_VLLM_BATCH_WAIT_MS",
    "CW_VLLM_TIMEOUT_SEC",
    "CW_VLLM_MAX_TOKENS",
    "CW_VLLM_TEMPERATURE",
    "CW_VLLM_FREQUENCY_PENALTY",
)


def _load_config_isolated():
    """把 config_server 源码 exec 进独立模块。环境变量在类体求值时读取。"""
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated_vllm", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clear_vllm_env(monkeypatch):
    for key in _VLLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def make_audio(index: int) -> np.ndarray:
    """用采样数编码段序号：1600+index。WAV 帧数可以无损还原，不受 PCM 量化影响。"""
    if index < 0:
        raise ValueError(index)
    audio = np.zeros(1600 + index, dtype=np.float32)
    audio[0] = 0.25
    return audio


def index_from_wav(wav_bytes: bytes) -> int:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        return wav_file.getnframes() - 1600


class FakeVLLM:
    """本机 aiohttp 假侧车。health_status / fail / slow 由测试在请求前写好。"""

    def __init__(self):
        self.health_status = 200
        self.fail = None
        self.fail_indexes = set()
        self.texts = {}
        self.finish_reason = None
        self.hold_until = {}
        self.pace_barrier = 0
        self.seen = []
        self.health_auths = []
        self.completion_order = []
        self.inflight = 0
        self.max_inflight = 0
        self.port = None
        self._loop = None
        self._thread = None
        self._runner = None
        self._stop_event = None
        self._completion_cond = None
        self._completed_indexes = set()
        self._pace_gate = None
        self._pace_waiting = 0
        self._lock = threading.Lock()
        self._timeout_entered = threading.Event()
        self._timeout_releases = []
        self._ready = threading.Event()
        self._start_error = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        def _thread():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self._serve())
            finally:
                loop.close()

        self._thread = threading.Thread(target=_thread, name="fake-vllm", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("假 vLLM 启动超时")
        if self._start_error is not None:
            raise self._start_error

    def release_timeout_handlers(self, *, wait_entered: bool = False) -> int:
        if wait_entered and not self._timeout_entered.wait(timeout=2.0):
            raise AssertionError("假 vLLM 超时 handler 未被触发")
        with self._lock:
            pending = self._timeout_releases
            self._timeout_releases = []
            self._timeout_entered.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            for event in pending:
                loop.call_soon_threadsafe(event.set)
        return len(pending)

    def stop(self):
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None or not thread.is_alive():
            return
        self.release_timeout_handlers(wait_entered=False)
        if self._stop_event is not None:
            loop.call_soon_threadsafe(self._stop_event.set)
        thread.join(timeout=5)
        if thread.is_alive():
            raise RuntimeError("假 vLLM 未能停止")

    async def _serve(self):
        try:
            self._stop_event = asyncio.Event()
            self._completion_cond = asyncio.Condition()
            self._pace_gate = asyncio.Event()
            app = web.Application()
            app.router.add_get("/health", self._health)
            app.router.add_post("/v1/chat/completions", self._chat)
            app.router.add_post("/v1/audio/transcriptions", self._transcriptions)
            self._runner = web.AppRunner(app)
            await self._runner.setup()
            site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await site.start()
            self.port = site._server.sockets[0].getsockname()[1]
        except Exception as exc:
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        await self._stop_event.wait()
        await self._runner.cleanup()

    async def _health(self, request):
        self.health_auths.append(request.headers.get("Authorization"))
        if self.health_status != 200:
            return web.Response(status=self.health_status, text="unready")
        return web.Response(text="ok")

    async def _fail_response(self, kind: str):
        if self.fail == "timeout":
            release = asyncio.Event()
            with self._lock:
                self._timeout_releases.append(release)
                self._timeout_entered.set()
            await asyncio.wait_for(release.wait(), timeout=5.0)
            return None
        if self.fail == "500":
            return web.Response(status=500, text="boom")
        if self.fail == "bad_json":
            return web.Response(status=200, text="{not-json", content_type="application/json")
        if self.fail == "missing":
            if kind == "chat":
                return web.json_response({"choices": [{"message": {"content": 3}}]})
            return web.json_response({"text": None})
        if self.fail == "missing_key":
            if kind == "chat":
                return web.json_response({"choices": []})
            return web.json_response({"ok": True})
        return None

    async def _finish(self, kind: str, index: int, record: dict):
        self.seen.append(record)
        if index in self.fail_indexes:
            return web.Response(status=500, text=f"segment {index} failed")
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        waited = self.hold_until.get(index)
        if waited:
            async with self._completion_cond:
                await asyncio.wait_for(
                    self._completion_cond.wait_for(
                        lambda: waited.issubset(self._completed_indexes)
                    ),
                    timeout=2.0,
                )
        if self.pace_barrier:
            gate = self._pace_gate
            self._pace_waiting += 1
            if self._pace_waiting >= self.pace_barrier:
                self._pace_waiting = 0
                self._pace_gate = asyncio.Event()
                gate.set()
                await asyncio.sleep(0)
            else:
                await asyncio.wait_for(gate.wait(), timeout=2.0)
        self.inflight -= 1
        self.completion_order.append(index)
        async with self._completion_cond:
            self._completed_indexes.add(index)
            self._completion_cond.notify_all()
        text = self.texts.get(index, f"段{index}")
        tagged = f"language Chinese<asr_text>{text}"
        if kind == "chat":
            response = {"choices": [{"message": {"content": tagged}}]}
            if self.finish_reason is not None:
                response["choices"][0]["finish_reason"] = self.finish_reason
            return web.json_response(response)
        return web.json_response({"text": tagged})

    async def _chat(self, request):
        failed = await self._fail_response("chat")
        if failed is not None:
            return failed
        body = await request.json()
        url = _find_data_url(body)
        wav_bytes = base64.b64decode(url.split(",", 1)[1])
        index = index_from_wav(wav_bytes)
        return await self._finish("chat", index, {
            "endpoint": "chat",
            "index": index,
            "auth": request.headers.get("Authorization"),
            "body": body,
        })

    async def _transcriptions(self, request):
        failed = await self._fail_response("transcriptions")
        if failed is not None:
            return failed
        form = await request.post()
        wav_bytes = form["file"].file.read()
        index = index_from_wav(wav_bytes)
        language = form.get("language")
        prompt = form.get("prompt")
        return await self._finish("transcriptions", index, {
            "endpoint": "transcriptions",
            "index": index,
            "auth": request.headers.get("Authorization"),
            "model": form.get("model"),
            "language": None if language is None else str(language),
            "prompt": None if prompt is None else str(prompt),
        })


def _find_data_url(payload: dict) -> str:
    for message in payload["messages"]:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "audio_url":
                return part["audio_url"]["url"]
    raise AssertionError(f"请求里没有 audio_url: {payload!r}")


@pytest.fixture
def vllm_server():
    server = FakeVLLM()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _config(server: FakeVLLM, **overrides) -> VLLMEngineConfig:
    data = dict(
        base_url=server.base_url,
        model="Qwen/Qwen3-ASR-1.7B",
        api_key="test-key",
        endpoint="chat",
        chunk_size=80.0,
        batch_size=16,
        batch_wait_ms=50,
        timeout_sec=5.0,
        max_tokens=64,
        temperature=0.0,
    )
    data.update(overrides)
    return VLLMEngineConfig(**data)


@contextmanager
def open_engine(server: FakeVLLM, **overrides):
    engine = QwenASRVLLMEngine(_config(server, **overrides))
    try:
        yield engine
    finally:
        engine.cleanup()


def _stream(engine, index: int):
    stream = engine.create_stream()
    stream.accept_waveform(16000, make_audio(index))
    return stream


def _by_index(server: FakeVLLM) -> dict:
    return {item["index"]: item for item in server.seen}


# ═══════════════════════════════════════════════════ 1. 配置解析（隔离加载）


def test_vllm_env_defaults_and_field_parity(monkeypatch):
    _clear_vllm_env(monkeypatch)
    cfg = _load_config_isolated()
    args = cfg.QwenASRVLLMArgs
    assert args.base_url == "http://127.0.0.1:8018"
    assert args.model == "Qwen/Qwen3-ASR-1.7B"
    assert args.api_key == ""
    assert args.endpoint == "chat"
    assert args.chunk_size == 80.0
    assert args.batch_size == 16
    assert args.batch_wait_ms == 50
    assert args.timeout_sec == 120.0
    assert args.max_tokens == 512
    assert args.temperature == 0.0
    fields = {item.name: item.default for item in dataclasses.fields(VLLMEngineConfig)}
    args_keys = {key for key in vars(args) if not key.startswith("_")}
    assert args_keys == set(fields)
    for name, default in fields.items():
        assert getattr(args, name) == default


def test_vllm_env_reads_valid_overrides(monkeypatch):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_BASE_URL", "http://asr.example:9000")
    monkeypatch.setenv("CW_VLLM_MODEL", "org/custom-asr")
    monkeypatch.setenv("CW_VLLM_API_KEY", "test-key")
    monkeypatch.setenv("CW_VLLM_ENDPOINT", " Transcriptions ")
    monkeypatch.setenv("CW_VLLM_BATCH_SIZE", "32")
    monkeypatch.setenv("CW_VLLM_BATCH_WAIT_MS", "0")
    monkeypatch.setenv("CW_VLLM_TIMEOUT_SEC", " 12.5 ")
    monkeypatch.setenv("CW_VLLM_MAX_TOKENS", "128")
    monkeypatch.setenv("CW_VLLM_TEMPERATURE", "0")
    cfg = _load_config_isolated()
    args = cfg.QwenASRVLLMArgs
    assert args.base_url == "http://asr.example:9000"
    assert args.model == "org/custom-asr"
    assert args.api_key == "test-key"
    assert args.endpoint == "transcriptions"
    assert args.batch_size == 32
    assert args.batch_wait_ms == 0
    assert args.timeout_sec == 12.5
    assert args.max_tokens == 128
    assert args.temperature == 0.0


def test_vllm_env_blank_falls_back_to_default(monkeypatch):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_ENDPOINT", "   ")
    monkeypatch.setenv("CW_VLLM_TIMEOUT_SEC", "")
    monkeypatch.setenv("CW_VLLM_TEMPERATURE", "  ")
    monkeypatch.setenv("CW_VLLM_BATCH_SIZE", "")
    monkeypatch.setenv("CW_VLLM_BATCH_WAIT_MS", "")
    cfg = _load_config_isolated()
    assert cfg.QwenASRVLLMArgs.endpoint == "chat"
    assert cfg.QwenASRVLLMArgs.timeout_sec == 120.0
    assert cfg.QwenASRVLLMArgs.temperature == 0.0
    assert cfg.QwenASRVLLMArgs.batch_size == 16
    assert cfg.QwenASRVLLMArgs.batch_wait_ms == 50


@pytest.mark.parametrize("bad", ["whisper", "chat completions", "0"])
def test_vllm_endpoint_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_ENDPOINT", bad)
    with pytest.raises(ValueError, match=f"CW_VLLM_ENDPOINT 必须是 chat 或 transcriptions，当前值: {bad}"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "1.5"])
def test_vllm_batch_size_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_BATCH_SIZE", bad)
    with pytest.raises(ValueError, match="CW_VLLM_BATCH_SIZE 必须是正整数"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["-1", "abc", "1.5"])
def test_vllm_batch_wait_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_BATCH_WAIT_MS", bad)
    with pytest.raises(ValueError, match="CW_VLLM_BATCH_WAIT_MS 必须是非负整数"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf", "+inf", "abc"])
def test_vllm_timeout_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_TIMEOUT_SEC", bad)
    with pytest.raises(ValueError, match="CW_VLLM_TIMEOUT_SEC 必须是有限正数"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["0", "-2", "abc"])
def test_vllm_max_tokens_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_MAX_TOKENS", bad)
    with pytest.raises(ValueError, match="CW_VLLM_MAX_TOKENS 必须是正整数"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["-0.1", "nan", "inf", "abc"])
def test_vllm_temperature_rejects_invalid(monkeypatch, bad):
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_TEMPERATURE", bad)
    with pytest.raises(ValueError, match="CW_VLLM_TEMPERATURE 必须是有限非负数"):
        _load_config_isolated()


# ═══════════════════════════════════════════════════════════════ 2. 纯函数


def test_encode_pcm16_wav_header_length_and_clip():
    audio = np.array([0.0, 0.5, 2.0, -2.0], dtype=np.float32)
    wav_bytes = encode_pcm16_wav_bytes(audio, sr=16000)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.getframerate() == 16000
        assert wav_file.getnframes() == 4
        pcm = np.frombuffer(wav_file.readframes(4), dtype="<i2")
    assert pcm.tolist() == [0, 16384, 32767, -32767]


def test_strip_qwen3_asr_tags():
    assert strip_qwen3_asr_tags("language Chinese<asr_text>你好") == "你好"
    assert strip_qwen3_asr_tags("language Chinese<asr_text> 你好 ") == "你好"
    assert strip_qwen3_asr_tags("a<asr_text>b<asr_text> 尾部 ") == "尾部"
    assert strip_qwen3_asr_tags("  没有标签  ") == "没有标签"
    assert strip_qwen3_asr_tags("<asr_text>") == ""


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("auto", None),
        ("AUTO", None),
        ("none", None),
        ("None", None),
        ("chinese", "zh"),
        ("Chinese", "zh"),
        ("zh", "zh"),
        ("zh-CN", "zh"),
        ("zh_cn", "zh"),
        ("en_US", "en"),
        ("en-US", "en"),
        ("english", "en"),
        ("cantonese", "yue"),
        ("yue", "yue"),
        ("yue-HK", "yue"),
        ("french", "fr"),
    ],
)
def test_normalize_iso_language(language, expected):
    assert normalize_iso_language(language) == expected


def test_normalize_iso_language_rejects_unknown():
    with pytest.raises(ValueError, match="无法识别的语种: Klingon"):
        normalize_iso_language("Klingon")


def test_build_chat_payload_with_and_without_context():
    wav_bytes = encode_pcm16_wav_bytes(np.array([0.0, 0.25], dtype=np.float32))
    with_context = build_chat_payload(
        wav_bytes, model="m", language="Chinese", context="前文", temperature=0.2, max_tokens=32,
    )
    assert with_context["model"] == "m"
    assert with_context["temperature"] == 0.2
    assert with_context["max_tokens"] == 32
    assert with_context["messages"][0] == {"role": "system", "content": "前文"}
    user = with_context["messages"][1]
    assert user["content"][1] == {"type": "text", "text": "Transcribe in Chinese."}
    url = user["content"][0]["audio_url"]["url"]
    assert url.startswith("data:audio/wav;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == wav_bytes

    bare = build_chat_payload(wav_bytes, model="m", context="   ", language=None)
    assert bare["messages"] == [{
        "role": "user",
        "content": [{"type": "audio_url", "audio_url": {"url": url}}],
    }]


# ═══════════════════════════════════════════════════════════════ 3. 启动预检


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"base_url": "ftp://127.0.0.1:9"}, "base_url"),
        ({"endpoint": "whisper"}, "endpoint"),
        ({"model": "  "}, "model"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_wait_ms": -1}, "batch_wait_ms"),
        ({"chunk_size": 0}, "chunk_size"),
        ({"timeout_sec": float("nan")}, "timeout_sec"),
        ({"max_tokens": 0}, "max_tokens"),
        ({"temperature": -0.1}, "temperature"),
        ({"temperature": float("inf")}, "temperature"),
    ],
)
def test_engine_rejects_invalid_config_before_network(overrides, match):
    with pytest.raises(ValueError, match=match):
        QwenASRVLLMEngine(VLLMEngineConfig(**overrides))


def test_health_200_constructs_and_sends_bearer(vllm_server):
    with open_engine(vllm_server, api_key="test-key", base_url=vllm_server.base_url + "/") as engine:
        assert engine.config.base_url == vllm_server.base_url
        assert engine.capabilities == [EngineCapabilities.ASR, EngineCapabilities.PUNC]
        assert EngineCapabilities.TIMESTAMPS not in engine.capabilities
        assert engine.max_batch_size == 16
        assert engine.batch_wait_ms == 50
    assert vllm_server.health_auths == ["Bearer test-key"]


def test_health_503_raises_vllm_health_failed(vllm_server):
    vllm_server.health_status = 503
    with pytest.raises(RuntimeError, match="vllm-health-failed") as caught:
        QwenASRVLLMEngine(_config(vllm_server))
    message = str(caught.value)
    assert vllm_server.base_url in message
    assert "503" in message


def test_health_unreachable_raises_vllm_health_failed():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    with pytest.raises(RuntimeError, match="vllm-health-failed") as caught:
        QwenASRVLLMEngine(_config_closed(base_url))
    assert base_url in str(caught.value)


def _config_closed(base_url: str) -> VLLMEngineConfig:
    return VLLMEngineConfig(
        base_url=base_url, model="m", api_key="", endpoint="chat", chunk_size=80.0,
        batch_size=2, batch_wait_ms=0, timeout_sec=2.0, max_tokens=16, temperature=0.0,
    )


# ═══════════════════════════════════════════════════════════════ 4. 并发解码


def test_chat_decode_preserves_order_and_strips_tags(vllm_server):
    vllm_server.texts = {0: "甲", 1: "乙", 2: "丙"}
    vllm_server.hold_until = {0: {1, 2}}
    with open_engine(vllm_server) as engine:
        streams = [_stream(engine, 0), _stream(engine, 1), _stream(engine, 2)]
        engine.decode_streams(
            streams,
            contexts=["前文", None, ""],
            languages=["chinese", "zh-CN", "auto"],
        )
        assert [item.result.text for item in streams] == ["甲", "乙", "丙"]
        assert engine.max_batch_size == 16
    assert vllm_server.completion_order[-1] == 0
    assert vllm_server.completion_order[0] != 0
    seen = _by_index(vllm_server)
    assert seen[0]["auth"] == "Bearer test-key"
    body0 = seen[0]["body"]
    assert body0["messages"][0] == {"role": "system", "content": "前文"}
    assert "Transcribe in Chinese." in json.dumps(body0, ensure_ascii=False)
    body1 = seen[1]["body"]
    assert all(message["role"] != "system" for message in body1["messages"])
    assert "Transcribe in zh-CN." in json.dumps(body1, ensure_ascii=False)
    body2 = seen[2]["body"]
    assert "Transcribe in" not in json.dumps(body2, ensure_ascii=False)


def test_chat_length_finish_reason_is_a_visible_failure(vllm_server):
    vllm_server.finish_reason = "length"
    with open_engine(vllm_server) as engine:
        stream = _stream(engine, 0)
        with pytest.raises(RuntimeError, match="响应被截断"):
            engine.decode_stream(stream)
    assert stream.result.text == ""


def test_transcriptions_decode_preserves_order_and_maps_language(vllm_server):
    vllm_server.texts = {0: "甲", 1: "乙"}
    with open_engine(vllm_server, endpoint=" Transcriptions ") as engine:
        assert engine.config.endpoint == "transcriptions"
        streams = [_stream(engine, 0), _stream(engine, 1)]
        engine.decode_stream(streams[0], context="ctx", language="english")
        # 第二段走批接口，和第一段分开，避免和单段委托搅在同一次断言里。
        vllm_server.hold_until = {0: {1}}
        engine.decode_streams(streams, contexts=["ctx", "   "], languages=["english", "auto"])
        assert [item.result.text for item in streams] == ["甲", "乙"]
    batch = [item for item in vllm_server.seen if item["endpoint"] == "transcriptions"]
    # 单段一次 + 批里两段
    assert len(batch) == 3
    batched = {item["index"]: item for item in batch[-2:]}
    assert batched[0]["language"] == "en"
    assert batched[0]["prompt"] == "ctx"
    assert batched[0]["model"] == "Qwen/Qwen3-ASR-1.7B"
    assert batched[0]["auth"] == "Bearer test-key"
    assert batched[1]["language"] is None
    assert batched[1]["prompt"] is None
    assert vllm_server.completion_order[-1] == 0


def test_empty_segments_are_skipped_without_losing_order(vllm_server):
    vllm_server.texts = {0: "甲", 3: "丁"}
    with open_engine(vllm_server, api_key="") as engine:
        first = _stream(engine, 0)
        empty = engine.create_stream()
        empty.accept_waveform(16000, np.zeros(0, dtype=np.float32))
        missing = engine.create_stream()
        last = _stream(engine, 3)
        engine.decode_streams(
            [first, empty, missing, last],
            contexts=["c0", None, "ignored", ""],
            languages=["chinese", "english", "auto", "en_US"],
        )
        assert [item.result.text for item in (first, empty, missing, last)] == ["甲", "", "", "丁"]
    assert vllm_server.health_auths == [None]
    seen = _by_index(vllm_server)
    assert set(seen) == {0, 3}
    assert "Transcribe in en_US." in json.dumps(seen[3]["body"], ensure_ascii=False)


def test_chunk_size_overflow_is_recorded_per_segment(vllm_server):
    with open_engine(vllm_server, chunk_size=0.05) as engine:
        stream = engine.create_stream()
        stream.accept_waveform(16000, np.zeros(801, dtype=np.float32))
        engine.decode_streams([stream])
        assert isinstance(stream.result.error, ValueError)
        assert "chunk_size" in str(stream.result.error)
        assert stream.result.text == ""
    assert vllm_server.seen == []


def test_contexts_length_mismatch_raises(vllm_server):
    with open_engine(vllm_server) as engine:
        streams = [_stream(engine, 0), _stream(engine, 1)]
        with pytest.raises(ValueError, match="contexts 长度必须等于 streams 长度"):
            engine.decode_streams(streams, contexts=["only-one"])
    assert vllm_server.seen == []


def test_unknown_language_is_not_silently_dropped(vllm_server):
    with open_engine(vllm_server, endpoint="transcriptions") as engine:
        stream = _stream(engine, 0)
        engine.decode_streams([stream], languages=["Klingon"])
        assert isinstance(stream.result.error, ValueError)
        assert "Klingon" in str(stream.result.error)
        assert vllm_server.seen == []
    with open_engine(vllm_server, endpoint="chat") as engine:
        stream = _stream(engine, 0)
        vllm_server.texts = {0: "原文"}
        engine.decode_streams([stream], languages=["Klingon"])
        assert stream.result.text == "原文"
    body = vllm_server.seen[-1]["body"]
    assert "Transcribe in Klingon." in json.dumps(body, ensure_ascii=False)


@pytest.mark.parametrize(
    ("endpoint", "fail", "match"),
    [
        ("chat", "500", "HTTP 500"),
        ("chat", "bad_json", "非法 JSON"),
        ("chat", "missing", "不是字符串"),
        ("chat", "missing_key", "响应缺少"),
        ("transcriptions", "500", "HTTP 500"),
        ("transcriptions", "bad_json", "非法 JSON"),
        ("transcriptions", "missing", "不是字符串"),
        ("transcriptions", "missing_key", "响应缺少"),
    ],
)
def test_http_failures_raise_vllm_request_failed(vllm_server, endpoint, fail, match):
    vllm_server.fail = fail
    with open_engine(vllm_server, endpoint=endpoint) as engine:
        stream = _stream(engine, 0)
        with pytest.raises(RuntimeError, match="vllm-request-failed") as caught:
            engine.decode_stream(stream)
        message = str(caught.value)
        assert match in message
        assert "段序号=0" in message
        assert f"endpoint={endpoint}" in message
        assert f"/v1/{'chat/completions' if endpoint == 'chat' else 'audio/transcriptions'}" in message
        assert stream.result.text == ""


def test_indexed_http_500_isolated_to_failing_segment(vllm_server):
    vllm_server.fail_indexes = {1}
    vllm_server.texts = {0: "甲", 1: "乙"}
    with open_engine(vllm_server) as engine:
        streams = [_stream(engine, 0), _stream(engine, 1)]
        engine.decode_streams(streams)
        assert streams[0].result.text == "甲"
        assert streams[0].result.error is None
        assert isinstance(streams[1].result.error, RuntimeError)
        assert "vllm-request-failed" in str(streams[1].result.error)
        assert "段序号=1" in str(streams[1].result.error)


def test_timeout_raises_vllm_request_failed(vllm_server):
    vllm_server.fail = "timeout"
    with open_engine(vllm_server, timeout_sec=0.4) as engine:
        stream = _stream(engine, 0)
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="vllm-request-failed") as caught:
            engine.decode_stream(stream)
        # 耗时上界：客户端按 timeout_sec=0.4 超时，远低于假服务 5.0s 挂起上界。
        assert time.monotonic() - started < 1.5
        # 双侧确认：请求确已进入挂起 handler 且客户端已完成真实 aiohttp 超时后再释放。
        assert vllm_server.release_timeout_handlers(wait_entered=True) == 1
        assert "段序号=0" in str(caught.value)
        assert "Timeout" in str(caught.value)
        assert stream.result.text == ""

        batched = _stream(engine, 0)
        started = time.monotonic()
        engine.decode_streams([batched])
        assert time.monotonic() - started < 1.5
        assert vllm_server.release_timeout_handlers(wait_entered=True) == 1
        assert isinstance(batched.result.error, RuntimeError)
        assert "vllm-request-failed" in str(batched.result.error)
        assert "段序号=0" in str(batched.result.error)
        assert "Timeout" in str(batched.result.error)
        assert batched.result.text == ""


def test_semaphore_caps_inflight_requests(vllm_server):
    vllm_server.pace_barrier = 2
    with open_engine(vllm_server, batch_size=2) as engine:
        streams = [_stream(engine, index) for index in range(4)]
        engine.decode_streams(streams)
        assert [item.result.text for item in streams] == ["段0", "段1", "段2", "段3"]
    assert vllm_server.max_inflight == 2


def test_cleanup_is_idempotent_and_blocks_later_decode(vllm_server):
    engine = QwenASRVLLMEngine(_config(vllm_server))
    engine.cleanup()
    engine.cleanup()
    stream = engine.create_stream()
    stream.accept_waveform(16000, make_audio(0))
    with pytest.raises(RuntimeError, match="已关闭"):
        engine.decode_streams([stream])


def test_update_hotwords_is_noop(vllm_server):
    with open_engine(vllm_server) as engine:
        assert engine.update_hotwords(["热词"]) is None


# ═══════════════════════════════════════════════════════════════ 5. 工厂与路由


def test_factory_loader_and_create(vllm_server, monkeypatch):
    assert "qwen_asr_vllm" in EngineFactory._ASR_LOADERS
    engine_cls, config_cls, args_obj = EngineFactory._load_qwen_asr_vllm()
    assert engine_cls is QwenASRVLLMEngine
    assert config_cls is VLLMEngineConfig
    assert args_obj is QwenASRVLLMArgs
    monkeypatch.setattr(QwenASRVLLMArgs, "base_url", vllm_server.base_url)
    monkeypatch.setattr(QwenASRVLLMArgs, "model", "org/from-factory")
    monkeypatch.setattr(QwenASRVLLMArgs, "api_key", "factory-key")
    monkeypatch.setattr(QwenASRVLLMArgs, "endpoint", "chat")
    monkeypatch.setattr(QwenASRVLLMArgs, "chunk_size", 80.0)
    monkeypatch.setattr(QwenASRVLLMArgs, "batch_size", 8)
    monkeypatch.setattr(QwenASRVLLMArgs, "batch_wait_ms", 0)
    monkeypatch.setattr(QwenASRVLLMArgs, "timeout_sec", 5.0)
    monkeypatch.setattr(QwenASRVLLMArgs, "max_tokens", 32)
    monkeypatch.setattr(QwenASRVLLMArgs, "temperature", 0.0)
    engine = EngineFactory.create_asr_engine("qwen_asr_vllm")
    try:
        assert isinstance(engine, QwenASRVLLMEngine)
        assert engine.config.model == "org/from-factory"
        assert engine.config.base_url == vllm_server.base_url
        assert engine.max_batch_size == 8
        assert engine.batch_wait_ms == 0
        assert vllm_server.health_auths[-1] == "Bearer factory-key"
    finally:
        engine.cleanup()


def test_check_model_accepts_http_url_and_rejects_bad_url(monkeypatch):
    from core.server.worker import check_model as check_model_module

    printed = []
    monkeypatch.setattr(check_model_module.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))
    monkeypatch.setattr(check_model_module.Config, "model_type", "qwen_asr_vllm")
    monkeypatch.setattr(QwenASRVLLMArgs, "base_url", "  https://asr.example/v1  ")
    check_model_module.check_model()
    assert any("https://asr.example/v1" in line for line in printed)

    monkeypatch.setattr(QwenASRVLLMArgs, "base_url", "ftp://nope")
    with pytest.raises(SystemExit) as caught:
        check_model_module.check_model()
    assert caught.value.code == 1

    monkeypatch.setattr(QwenASRVLLMArgs, "base_url", "")
    with pytest.raises(SystemExit) as caught:
        check_model_module.check_model()
    assert caught.value.code == 1


def test_check_model_unsupported_list_mentions_vllm(monkeypatch):
    from core.server.worker import check_model as check_model_module

    printed = []
    monkeypatch.setattr(check_model_module.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))
    monkeypatch.setattr(check_model_module.Config, "model_type", "not_a_real_engine")
    with pytest.raises(SystemExit):
        check_model_module.check_model()
    assert "qwen_asr_vllm" in "\n".join(printed)


def test_engine_segment_limit_uses_vllm_chunk_size(monkeypatch):
    monkeypatch.setattr(ServerConfig, "model_type", "Qwen_ASR_VLLM")
    assert engine_segment_limit() == 80.0


class _CharAligner:
    def align(self, audio, text, language, offset_sec):
        items = [
            SimpleNamespace(text=char, start_time=float(index) * 0.1)
            for index, char in enumerate(text)
        ]
        return SimpleNamespace(items=items)


def test_pipeline_batch_keeps_token_timestamp_contract(vllm_server, monkeypatch):
    monkeypatch.setattr(ServerConfig, "format_num", False)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    monkeypatch.setattr(ServerConfig, "gpu_boost_enabled", False)
    vllm_server.texts = {0: "你好世界"}
    with open_engine(vllm_server, api_key="") as engine:
        pipeline = TaskPipeline(
            recognizer=engine, punc_model=None, aligner=_CharAligner(), state=WorkerState(),
        )
        task = Task(
            type="file",
            data=make_audio(0).tobytes(),
            offset=0.0,
            overlap=0.0,
            task_id="task-vllm",
            socket_id="sock",
            is_final=True,
            time_start=0.0,
            time_submit=0.0,
            context="前文",
            language="chinese",
            seq_no=0,
        )
        segment = pipeline.process_segments_batch([task])[0]
        assert segment.error_code == ""
        assert segment.raw_text == "你好世界"
        assert len(segment.tokens) == len(segment.timestamps)
        assert "".join(segment.tokens) == "你好世界"
        merger = ReorderMerger()
        try:
            finals = asyncio.run(merger.ingest(segment))
        finally:
            merger.close()
    assert len(finals) == 1
    final = finals[0]
    assert final.is_final is True
    assert len(final.tokens) == len(final.timestamps)
    assert "".join(final.tokens) == final.text_accu == "你好世界"


# ═══════════════════════════════════════════════════════════════ 6. update.sh


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        body = json.dumps(self.server.health_payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


class _HealthService:
    def __init__(self, payload):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
        self.server.health_payload = payload
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self):
        return self.server.server_port

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *map(str, args)], cwd=cwd, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _init_update_origin(root: Path) -> tuple[Path, str]:
    origin = root / "origin.git"
    seed = root / "seed"
    seed.mkdir(parents=True)
    _git("init", "--bare", "--initial-branch=main", origin)
    _git("init", "--initial-branch=main", cwd=seed)
    _git("-C", seed, "config", "user.name", "vllm-update-test")
    _git("-C", seed, "config", "user.email", "vllm-update-test@example.invalid")
    for name in ("requirements-server-macos.txt", "requirements-server-linux.txt", "requirements-server.txt"):
        (seed / name).write_text("# fake requirements\n", encoding="utf-8")
    (seed / "deploy").mkdir()
    shutil.copy2(REPO_ROOT / "deploy" / "update.sh", seed / "deploy" / "update.sh")
    (seed / "core" / "server" / "engines").mkdir(parents=True)
    (seed / "core" / "server" / "engines" / "llama_build_info.py").write_text(
        'LLAMA_BUILD = "b10621"\n', encoding="utf-8",
    )
    _git(
        "-C", seed, "add",
        "requirements-server-macos.txt", "requirements-server-linux.txt", "requirements-server.txt",
        "deploy/update.sh", "core/server/engines/llama_build_info.py",
    )
    _git("-C", seed, "commit", "-m", "update script fixture")
    _git("-C", seed, "remote", "add", "origin", origin)
    _git("-C", seed, "push", "-u", "origin", "main")
    sha = _git("-C", seed, "rev-parse", "--short", "HEAD").stdout.strip()
    return origin, sha


def _install_fake_tools(bin_dir: Path):
    bin_dir.mkdir()
    (bin_dir / "deploy-python").write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$UPDATE_TEST_PYTHON_ARGS\"\nexit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "pm2").write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$UPDATE_TEST_PM2_ARGS\"\nexit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "uname").write_text(
        "#!/bin/sh\nprintf '%s\\n' \"${DEPLOY_TEST_UNAME:-Linux}\"\n",
        encoding="utf-8",
    )
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)


def _run_update_case(root: Path, origin: Path, sha: str, health_port: int, *,
                     uname: str, model: str, backend: str | None, case: str):
    clone = root / case
    case_dir = root / f"{case}-meta"
    case_dir.mkdir()
    _git("clone", origin, clone)
    bin_dir = case_dir / "bin"
    _install_fake_tools(bin_dir)
    env = os.environ.copy()
    env.pop("CW_ALIGNER_BACKEND", None)
    env.update({
        "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        "DEPLOY_PYTHON": str(bin_dir / "deploy-python"),
        "CW_MODEL_TYPE": model,
        "DEPLOY_PROCESS_NAME": "fake-server",
        "DEPLOY_PORT": str(health_port),
        "DEPLOY_HEALTH_TIMEOUT": "3",
        "DEPLOY_HEALTH_INTERVAL": "1",
        "DEPLOY_TEST_UNAME": uname,
        "UPDATE_TEST_PYTHON_ARGS": str(case_dir / "python-args.log"),
        "UPDATE_TEST_PM2_ARGS": str(case_dir / "pm2-args.log"),
    })
    if backend is not None:
        env["CW_ALIGNER_BACKEND"] = backend
    result = subprocess.run(
        ["bash", str(clone / "deploy" / "update.sh"), "main"],
        cwd=clone, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )
    return result, case_dir


def test_update_script_qwen_asr_vllm_preflight(tmp_path):
    syntax = subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "deploy" / "update.sh")],
        capture_output=True, text=True,
    )
    assert syntax.returncode == 0, syntax.stderr

    origin, sha = _init_update_origin(tmp_path / "repo")
    with _HealthService({"status": "ok", "git_sha": sha}) as health:
        ok, meta = _run_update_case(
            tmp_path, origin, sha, health.port,
            uname="Linux", model="qwen_asr_vllm", backend="mlx", case="linux-mlx",
        )
        assert ok.returncode == 0, ok.stderr
        assert "跳过 llama 预检" in ok.stdout
        assert "requirements-server-linux.txt" in (meta / "python-args.log").read_text(encoding="utf-8")
        assert "restart" in (meta / "pm2-args.log").read_text(encoding="utf-8")

        cuda, _meta = _run_update_case(
            tmp_path, origin, sha, health.port,
            uname="Linux", model="qwen_asr_vllm", backend=" CUDA ", case="linux-cuda",
        )
        assert cuda.returncode == 0, cuda.stderr
        assert "CW_ALIGNER_BACKEND=cuda" in cuda.stdout
        assert "跳过 llama 预检" in cuda.stdout

        darwin, meta = _run_update_case(
            tmp_path, origin, sha, health.port,
            uname="Darwin", model="qwen_asr_vllm", backend="mlx", case="darwin-vllm",
        )
        assert darwin.returncode == 0, darwin.stderr
        assert "requirements-server-macos.txt" in (meta / "python-args.log").read_text(encoding="utf-8")

    for case, model, backend, uname in (
        ("unset", "qwen_asr_vllm", None, "Linux"),
        ("blank", "qwen_asr_vllm", "   ", "Linux"),
        ("gguf", "qwen_asr_vllm", "gguf", "Linux"),
        ("mlx-cuda", "qwen_asr_mlx", "cuda", "Darwin"),
        ("qwen-cuda", "qwen_asr", "cuda", "Linux"),
    ):
        failed, meta = _run_update_case(
            tmp_path, origin, sha, 9,
            uname=uname, model=model, backend=backend, case=case,
        )
        assert failed.returncode != 0, failed.stdout
        assert "llama 预检失败" in failed.stderr
        assert "跳过 llama 预检" not in failed.stdout
        assert not (meta / "pm2-args.log").exists()
        assert not (meta / "python-args.log").exists()
