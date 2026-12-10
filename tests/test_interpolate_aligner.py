# coding: utf-8
"""段内线性插值对齐器契约测试（CW_ALIGNER_BACKEND=interpolate）。

本后端不加载任何模型，CI 无需 GPU/llama.cpp，直接驱动真实实现代码，覆盖：

1. 配置解析：CW_ALIGNER_BACKEND=interpolate（大小写与首尾空白）解析为
   'interpolate'；未设/纯空白回落 gguf；非法值仍 fail-fast（隔离 exec 加载
   config_server.py，严禁 reload）。
2. EngineFactory.create_align_engine 在 aligner_backend='interpolate' 时返回
   InterpolateAligner，且不触发任何模型加载或推理第三方导入。
3. InterpolateAligner.align 契约：逐字切分（"".join(tokens)==text）、长度相等、
   时间戳单调非降且落在 [offset_sec, offset_sec+段长]、空串返回空 items、
   非空纯空白也逐字符保留、0 长度音频退化为 offset_sec 零时长、cleanup 幂等。
4. 与 TaskPipeline._fill_segment 联调：tokens/timestamps 长度与逐字拼接契约。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import config_server
from config_server import ServerConfig
from core.server.engines.aligner_reconcile import ForcedAlignItem, ForcedAlignResult
from core.server.engines.base import EngineCapabilities
from core.server.engines.factory import EngineFactory
from core.server.engines.interpolate_aligner import InterpolateAligner
from core.server.schema import Task
from core.server.state import WorkerState
from core.server.worker import pipeline as pipeline_module

REPO_ROOT = Path(__file__).resolve().parents[1]

# 段内采样率固定 16kHz：32000 采样 = 2.0 秒
TWO_SECONDS = 32000


def _load_config_isolated():
    """把 config_server 源码 exec 到独立临时 module（不触碰 sys.modules）。"""
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated_interpolate_aligner", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ═════════════════════════════════════════════ 1. 配置解析（隔离加载）


@pytest.mark.parametrize("raw", ["interpolate", "INTERPOLATE", " Interpolate "])
def test_aligner_backend_accepts_interpolate(monkeypatch, raw):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", raw)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "interpolate"


def test_aligner_backend_default_stays_gguf(monkeypatch):
    """默认后端零回归：未设置 CW_ALIGNER_BACKEND 仍是 gguf。"""
    monkeypatch.delenv("CW_ALIGNER_BACKEND", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "gguf"


def test_aligner_backend_blank_still_falls_back_to_gguf(monkeypatch):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", "   ")
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "gguf"


@pytest.mark.parametrize("bad", ["interp", "interpolate2", "linear", "interpolate cuda"])
def test_aligner_backend_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", bad)
    with pytest.raises(
        ValueError, match="CW_ALIGNER_BACKEND 必须是 gguf、mlx、cuda 或 interpolate"
    ):
        _load_config_isolated()


# ═════════════════════════════════════════════ 2. 工厂接线


def test_factory_returns_interpolate_aligner(monkeypatch):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "interpolate")
    aligner = EngineFactory.create_align_engine()
    assert isinstance(aligner, InterpolateAligner)


def test_factory_interpolate_loads_no_inference_dependency():
    """工厂走 interpolate 分支时不导入任何推理后端（子进程内验证 sys.modules）。"""
    script = (
        "import sys\n"
        "from config_server import ServerConfig\n"
        "assert ServerConfig.aligner_backend == 'interpolate', ServerConfig.aligner_backend\n"
        "from core.server.engines.factory import EngineFactory\n"
        "engine = EngineFactory.create_align_engine()\n"
        "print(type(engine).__name__)\n"
        "heavy = [m for m in ('torch', 'mlx', 'mlx_qwen3_asr', 'onnxruntime',\n"
        "                     'llama_cpp', 'transformers', 'vllm') if m in sys.modules]\n"
        "print('HEAVY=' + ','.join(heavy))\n"
    )
    env = {"PATH": "/usr/bin:/bin", "CW_ALIGNER_BACKEND": "interpolate"}
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, check=True,
    )
    assert "InterpolateAligner" in result.stdout
    assert "HEAVY=\n" in result.stdout, result.stdout


# ═════════════════════════════════════════════ 3. align 契约


def _assert_contract(res: ForcedAlignResult, text: str, offset_sec: float, duration: float):
    """逐字拼接、长度、单调非降与区间四项不变式。"""
    assert isinstance(res, ForcedAlignResult)
    assert len(res.items) == len(text)
    assert "".join(it.text for it in res.items) == text
    lower = offset_sec
    upper = offset_sec + duration
    previous_end = lower
    for item in res.items:
        assert isinstance(item, ForcedAlignItem)
        assert lower <= item.start_time <= upper
        assert lower <= item.end_time <= upper
        assert item.start_time <= item.end_time
        assert item.start_time >= previous_end  # 单调非降，且不重叠倒退
        previous_end = item.end_time


def test_align_mixed_text_keeps_every_char():
    """中英混排含标点空格：逐字切分，标点与空格原样保留。"""
    text = "你好，world! 这是 test。"
    aligner = InterpolateAligner()
    res = aligner.align(np.zeros(TWO_SECONDS, dtype=np.float32), text)
    _assert_contract(res, text, 0.0, 2.0)
    assert [it.text for it in res.items] == list(text)
    assert res.items[0].start_time == 0.0
    assert res.items[-1].end_time == 2.0


def test_align_applies_offset_sec():
    text = "你好，宝贝。"
    aligner = InterpolateAligner()
    res = aligner.align(np.zeros(TWO_SECONDS, dtype=np.float32), text, offset_sec=12.5)
    _assert_contract(res, text, 12.5, 2.0)
    assert res.items[0].start_time == 12.5
    assert res.items[-1].end_time == 14.5


def test_align_empty_text_returns_empty_items():
    """仅空串返回空 items（空串无字符可切）。"""
    aligner = InterpolateAligner()
    res = aligner.align(np.zeros(TWO_SECONDS, dtype=np.float32), "")
    assert res.items == []


@pytest.mark.parametrize("text", ["   ", "\n\t ", " a "])
@pytest.mark.parametrize("offset_sec", [0.0, 4.5])
def test_align_whitespace_text_keeps_every_char(text, offset_sec):
    """非空纯空白也逐字符插值：不许因 strip() 为空而静默丢弃字符。"""
    aligner = InterpolateAligner()
    res = aligner.align(
        np.zeros(TWO_SECONDS, dtype=np.float32), text, offset_sec=offset_sec
    )
    _assert_contract(res, text, offset_sec, 2.0)
    assert [it.text for it in res.items] == list(text)
    assert "".join(it.text for it in res.items) == text


@pytest.mark.parametrize("audio", [None, np.zeros(0, dtype=np.float32)])
def test_align_zero_length_audio_collapses_to_offset(audio):
    """音频缺失或 0 长度：段长按 0 处理，所有时间戳落在 offset_sec。"""
    text = "零长度"
    aligner = InterpolateAligner()
    res = aligner.align(audio, text, offset_sec=7.25)
    _assert_contract(res, text, 7.25, 0.0)
    assert {it.start_time for it in res.items} == {7.25}
    assert {it.end_time for it in res.items} == {7.25}


def test_align_accepts_language_and_extra_kwargs():
    """签名与 BaseAlignEngine 子类一致：language 与额外 kwargs 不影响插值。"""
    text = "接口一致"
    aligner = InterpolateAligner()
    res = aligner.align(
        np.zeros(TWO_SECONDS, dtype=np.float32), text,
        language="english", offset_sec=0.0, unused_option=True,
    )
    _assert_contract(res, text, 0.0, 2.0)


def test_cleanup_is_idempotent_and_keeps_align_usable():
    aligner = InterpolateAligner()
    assert aligner.cleanup() is None
    assert aligner.cleanup() is None
    res = aligner.align(np.zeros(TWO_SECONDS, dtype=np.float32), "幂等")
    assert "".join(it.text for it in res.items) == "幂等"


# ═════════════════════════════════════════════ 4. 与 TaskPipeline 联调


class _FakeStream:
    def __init__(self, text):
        self.result = SimpleNamespace(text=text, tokens=[], timestamps=[])

    def accept_waveform(self, sample_rate, audio):
        pass


class _FakeRecognizer:
    """[ASR, PUNC] 能力（无 TIMESTAMPS）：file 任务触发外挂对齐分支。"""

    capabilities = [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    def __init__(self, text):
        self._text = text

    def create_stream(self):
        return _FakeStream(self._text)

    def decode_stream(self, stream, context=None, language=None):
        # 文本已由 create_stream 合入；这里只需与真实识别引擎同形不报错
        pass


def _make_task(samples=TWO_SECONDS):
    return Task(
        type="file", data=np.zeros(samples, dtype=np.float32).tobytes(),
        offset=0.0, overlap=0.0, task_id="interpolate-seg-0", socket_id="socket-a",
        is_final=False, time_start=0.0, time_submit=0.0,
        language="chinese", context="", seq_no=0,
    )


def test_pipeline_fill_segment_contract_with_interpolate_aligner(monkeypatch):
    """_fill_segment 交付契约：len(tokens)==len(timestamps) 且逐字拼接等于原文。"""
    text = "过来，宝贝，过来。"
    monkeypatch.setattr(pipeline_module.Config, "gpu_boost_enabled", False)
    pipeline = pipeline_module.TaskPipeline(
        recognizer=_FakeRecognizer(text), punc_model=None,
        aligner=InterpolateAligner(), state=WorkerState(),
    )
    segment = pipeline.process_segment(_make_task())
    assert segment.raw_text == text
    assert len(segment.tokens) == len(segment.timestamps)
    assert "".join(segment.tokens) == text
    assert segment.timestamps[0] >= 0.0
    assert segment.timestamps[-1] <= 2.0
