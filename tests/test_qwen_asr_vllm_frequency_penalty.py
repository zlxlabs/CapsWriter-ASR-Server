# coding: utf-8
"""
qwen_asr_vllm CW_VLLM_FREQUENCY_PENALTY 专项单测（Card 9 R2 续修）。

tests/test_qwen_asr_vllm_engine.py 已达 file-size 封存上限（1015 行净 0），
本文件承接 frequency_penalty 全链路契约：

1. 配置解析（隔离 exec 加载 config_server，严禁模块级 reload）：
   默认 0.1、纯空白回落、合法覆盖精确解析、非法值 ValueError fail-fast、
   Args 公开属性与 VLLMEngineConfig 字段 1-to-1（含 frequency_penalty）。
2. build_chat_payload：=0/默认省略键、>0 携带键、非法值 fail-fast。
3. VLLMEngineConfig 构造期校验：非法值在 /health 网络探测之前抛 ValueError。
4. 端到端 FakeVLLM：请求体携带/省略 frequency_penalty。

辅助设施（隔离加载器、假侧车、引擎上下文）原样复用
tests.test_qwen_asr_vllm_engine，不在本文件复制第二份。
"""
from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from core.server.engines.qwen_asr_vllm.asr_engine import (
    QwenASRVLLMEngine,
    VLLMEngineConfig,
    build_chat_payload,
    encode_pcm16_wav_bytes,
)
# 跨文件复用既有辅助设施与 fixture（tests 是包，同仓既有先例）；
# vllm_server 以同名再导出让 pytest 在本模块识别为同一 fixture。
from tests.test_qwen_asr_vllm_engine import (  # noqa: F401
    _by_index,
    _clear_vllm_env,
    _config,
    _load_config_isolated,
    _stream,
    make_audio,
    open_engine,
    vllm_server,
)


# ════════════════════════ 1. 配置解析（隔离 exec，严禁 reload）


def test_frequency_penalty_default(monkeypatch):
    """未设置 CW_VLLM_FREQUENCY_PENALTY：默认 0.1（重复幻觉抑制实测值）。"""
    _clear_vllm_env(monkeypatch)
    cfg = _load_config_isolated()
    assert cfg.QwenASRVLLMArgs.frequency_penalty == 0.1


def test_frequency_penalty_blank_falls_back_to_default(monkeypatch):
    """纯空白等同未设置：回落默认 0.1，不当作非法值。"""
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_FREQUENCY_PENALTY", "   ")
    cfg = _load_config_isolated()
    assert cfg.QwenASRVLLMArgs.frequency_penalty == 0.1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0", 0.0), ("0.25", 0.25), ("2.0", 2.0), (" 0.1 ", 0.1)],
)
def test_frequency_penalty_valid_overrides(monkeypatch, raw, expected):
    """合法覆盖（含 0 禁用与上边界 2.0）精确解析为对应浮点数。"""
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_FREQUENCY_PENALTY", raw)
    cfg = _load_config_isolated()
    assert cfg.QwenASRVLLMArgs.frequency_penalty == expected


@pytest.mark.parametrize("bad", ["-0.1", "2.1", "nan", "inf", "-inf", "abc"])
def test_frequency_penalty_rejects_invalid(monkeypatch, bad):
    """非数值、NaN/inf（含 -inf）与越界值一律立即 ValueError，不回落默认。"""
    _clear_vllm_env(monkeypatch)
    monkeypatch.setenv("CW_VLLM_FREQUENCY_PENALTY", bad)
    with pytest.raises(ValueError, match="CW_VLLM_FREQUENCY_PENALTY"):
        _load_config_isolated()


def test_frequency_penalty_args_config_parity(monkeypatch):
    """QwenASRVLLMArgs 公开类属性集合与 VLLMEngineConfig 字段严格一致，
    且 frequency_penalty 在两侧都存在、默认值严格相等（工厂展开 1-to-1 契约）。"""
    _clear_vllm_env(monkeypatch)
    cfg = _load_config_isolated()
    args = cfg.QwenASRVLLMArgs
    args_keys = {key for key in vars(args) if not key.startswith("_")}
    fields = {item.name: item.default for item in dataclasses.fields(VLLMEngineConfig)}
    assert "frequency_penalty" in args_keys
    assert "frequency_penalty" in fields
    assert args_keys == set(fields)
    assert args.frequency_penalty == fields["frequency_penalty"] == 0.1


# ════════════════════════════════════════ 2. build_chat_payload 校验与透传


def _wav() -> bytes:
    return encode_pcm16_wav_bytes(np.array([0.0, 0.25], dtype=np.float32))


def test_build_chat_payload_omits_key_when_zero_or_default():
    """默认（=0.0）与显式 0.0 都不携带 frequency_penalty 键：
    CW_VLLM_FREQUENCY_PENALTY=0 完全禁用且兼容拒绝未知参数的严格代理。"""
    assert "frequency_penalty" not in build_chat_payload(_wav(), model="m")
    assert "frequency_penalty" not in build_chat_payload(
        _wav(), model="m", frequency_penalty=0.0,
    )


@pytest.mark.parametrize(
    ("penalty", "expected"),
    [(0.1, 0.1), (2.0, 2.0), (1, 1.0)],
)
def test_build_chat_payload_carries_positive_penalty(penalty, expected):
    """>0.0 时请求体携带 float 化的 frequency_penalty。"""
    payload = build_chat_payload(_wav(), model="m", frequency_penalty=penalty)
    assert payload["frequency_penalty"] == expected
    assert isinstance(payload["frequency_penalty"], float)


@pytest.mark.parametrize(
    "bad",
    [True, False, -0.1, 2.1, float("nan"), float("inf"), "0.1"],
)
def test_build_chat_payload_rejects_invalid(bad):
    """bool（True/False 是 int 子类）、越界、NaN/inf、字符串一律 ValueError。"""
    with pytest.raises(ValueError, match="frequency_penalty"):
        build_chat_payload(_wav(), model="m", frequency_penalty=bad)


# ══════════════════════════════ 3. VLLMEngineConfig 构造期校验


@pytest.mark.parametrize("bad", [True, -0.1, 2.1, float("nan"), float("inf")])
def test_engine_rejects_invalid_frequency_penalty_before_health(bad):
    """非法 frequency_penalty 在引擎构造期立即抛 ValueError。

    base_url 指向不可达端口（/health 探测必失败）：若校验被挪到探测之后，
    这里会先抛 vllm-health-failed RuntimeError 而非 ValueError，本测试即红，
    以此锁死「配置校验先于网络探测」的顺序。"""
    config = VLLMEngineConfig(
        base_url="http://127.0.0.1:1",   # 不可达端口
        model="m", api_key="", endpoint="chat", chunk_size=80.0,
        batch_size=1, batch_wait_ms=0, timeout_sec=0.5, max_tokens=8,
        temperature=0.0, frequency_penalty=bad,
    )
    with pytest.raises(ValueError, match="frequency_penalty"):
        QwenASRVLLMEngine(config)


# ════════════════════════════════════ 4. 端到端 FakeVLLM 请求体透传


def test_decode_streams_carries_default_frequency_penalty(vllm_server):
    """默认配置（frequency_penalty=0.1）：发往 FakeVLLM 的请求体含 0.1。"""
    with open_engine(vllm_server) as engine:
        stream = _stream(engine, 0)
        engine.decode_streams([stream])
        assert stream.result.text == "段0"
    body = _by_index(vllm_server)[0]["body"]
    assert body["frequency_penalty"] == 0.1


def test_decode_streams_omits_frequency_penalty_when_disabled(vllm_server):
    """frequency_penalty=0（禁用）：请求体完全省略该键，非 0.0 数值。"""
    with open_engine(vllm_server, frequency_penalty=0.0) as engine:
        stream = _stream(engine, 0)
        engine.decode_streams([stream])
        assert stream.result.text == "段0"
    body = _by_index(vllm_server)[0]["body"]
    assert "frequency_penalty" not in body
