# coding: utf-8
"""
qwen_asr_mlx 适配层逻辑测试（无需真机 MLX，使用注入的假 Session）。

覆盖 decode_stream 的关键分支：能力声明、空音频早退、文本写回、
超 chunk_size 报错、语言映射、cleanup，以及 quant_bits 的配置解析与
加载期量化顺序（quantize_model → mx.eval → mx.clear_cache）。
"""
import sys

import numpy as np
import pytest
from types import SimpleNamespace

from core.server.engines.base import EngineCapabilities, RecognitionStream
from tests.conftest import make_audio
from tests.test_qwen_asr_mlx_batch import _load_config_isolated


def test_capabilities_asr_punc(mlx_engine):
    """初版能力声明应为 [ASR, PUNC]，不含 TIMESTAMPS（交外挂 Aligner）。"""
    caps = mlx_engine.capabilities
    assert EngineCapabilities.ASR in caps
    assert EngineCapabilities.PUNC in caps
    assert EngineCapabilities.TIMESTAMPS not in caps
    assert EngineCapabilities.HOTWORDS not in caps


def test_create_stream_and_accept_waveform(mlx_engine):
    """create_stream 返回识别流；accept_waveform 存为 float32。"""
    stream = mlx_engine.create_stream()
    assert isinstance(stream, RecognitionStream)
    audio = np.ones(1600, dtype=np.float64)  # 故意给 float64
    stream.accept_waveform(16000, audio)
    assert stream.audio_data.dtype == np.float32


def test_decode_none_audio_is_noop(mlx_engine):
    """audio_data 为 None 时 decode_stream 不应推理、text 保持空。"""
    stream = mlx_engine.create_stream()
    mlx_engine.decode_stream(stream)
    assert stream.result.text == ""
    assert mlx_engine._session.transcribe_calls == []


def test_decode_writes_text(mlx_engine):
    """正常音频：decode_stream 把 Session.transcribe().text 写回 result.text。"""
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, make_audio(2.0))
    mlx_engine.decode_stream(stream)
    assert stream.result.text == "你好世界。"
    assert len(mlx_engine._session.transcribe_calls) == 1


def test_decode_rejects_audio_over_chunk_size(mlx_engine):
    """音频超过 chunk_size*16000 应报错，不能截断后继续推理。"""
    over = make_audio(100.0)  # 100s > chunk_size 80s
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, over)
    with pytest.raises(ValueError, match=r"100\.000s.*80\.000s"):
        mlx_engine.decode_stream(stream)
    assert mlx_engine._session.transcribe_calls == []


def test_decode_no_truncate_under_chunk_size(mlx_engine):
    """音频不超过 chunk_size 时应原样喂入。"""
    audio = make_audio(10.0)
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, audio)
    mlx_engine.decode_stream(stream)
    assert mlx_engine._session.transcribe_calls[0]["audio_len"] == len(audio)


def test_decode_language_mapping_chinese(mlx_engine):
    """language='chinese' 应映射成 Qwen 英文明称 'Chinese' 传给 transcribe。"""
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, make_audio(1.0))
    mlx_engine.decode_stream(stream, language="chinese")
    kwargs = mlx_engine._session.transcribe_calls[0]["kwargs"]
    assert kwargs.get("language") == "Chinese"


def test_decode_language_auto_omits_kwarg(mlx_engine):
    """language='auto' 映射为 None，不应传 language 给 transcribe。"""
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, make_audio(1.0))
    mlx_engine.decode_stream(stream, language="auto")
    kwargs = mlx_engine._session.transcribe_calls[0]["kwargs"]
    assert "language" not in kwargs


def test_decode_no_language_omits_kwarg(mlx_engine):
    """language=None 时不应传 language。"""
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, make_audio(1.0))
    mlx_engine.decode_stream(stream, language=None)
    kwargs = mlx_engine._session.transcribe_calls[0]["kwargs"]
    assert "language" not in kwargs


def test_decode_does_not_request_timestamps(mlx_engine):
    """初版 mic 路径只要文本，不应向 MLX 索取时间戳（交外挂 Aligner）。"""
    stream = mlx_engine.create_stream()
    stream.accept_waveform(16000, make_audio(1.0))
    mlx_engine.decode_stream(stream)
    kwargs = mlx_engine._session.transcribe_calls[0]["kwargs"]
    assert kwargs.get("return_timestamps") is False


def test_cleanup_releases_session(mlx_engine):
    """cleanup 后 _session 应置空，便于 GC 释放 Metal 显存。"""
    mlx_engine.cleanup()
    assert mlx_engine._session is None


def test_dtype_none_not_passed(mlx_engine):
    """默认 dtype=None 时不应把 dtype 传给 Session（用库默认 float16）。"""
    assert "dtype" not in mlx_engine._session.init_kwargs


def _inject_fake_mx(monkeypatch):
    """注入假 mlx.core（含 float16/bfloat16 哨兵），供 dtype 映射测试。"""
    import sys
    import types
    fake_mx = types.ModuleType("mlx.core")
    fake_mx.float16 = "MX_FLOAT16"
    fake_mx.bfloat16 = "MX_BFLOAT16"
    mlx_pkg = types.ModuleType("mlx")
    mlx_pkg.core = fake_mx
    monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)


def test_dtype_string_mapped_to_mx(monkeypatch, fake_mlx):
    """dtype 字符串 'float16' 应映射成 mlx.core.float16 对象传给 Session。"""
    _inject_fake_mx(monkeypatch)
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig
    eng = QwenASRMLXEngine(MLXEngineConfig(model="x", dtype="float16"))
    assert eng._session.init_kwargs["dtype"] == "MX_FLOAT16"


def test_invalid_dtype_raises(monkeypatch, fake_mlx):
    """非法 dtype 名应抛 RuntimeError，而不是把坏值塞给 Session。"""
    _inject_fake_mx(monkeypatch)
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig
    with pytest.raises(RuntimeError):
        QwenASRMLXEngine(MLXEngineConfig(model="x", dtype="not_a_dtype"))


# ------------------------------------------------------------------ quant_bits

@pytest.fixture
def fake_mlx_quant(monkeypatch):
    """注入带 .model 的假 Session + 假 mlx.core + 假 quantize_model。

    三者的每次调用按发生顺序写进 events，用来断言「量化 → eval → clear_cache」
    的先后，以及非法 quant_bits 在构造 Session 之前就被拒绝。
    """
    import types
    events = []
    sessions = []

    class _Model:
        def __init__(self):
            self.params = ["weights"]

        def parameters(self):
            return self.params

    class _Session:
        def __init__(self, **kwargs):
            events.append(("session", dict(kwargs)))
            self.model = _Model()
            sessions.append(self)

    def quantize_model(model, *, bits, group_size):
        events.append(("quantize", model, bits, group_size))

    mx = types.ModuleType("mlx.core")
    mx.eval = lambda *args: events.append(("eval", args))
    mx.clear_cache = lambda: events.append(("clear_cache",))
    mlx_pkg = types.ModuleType("mlx")
    mlx_pkg.core = mx
    pkg = types.ModuleType("mlx_qwen3_asr")
    pkg.Session = _Session
    convert = types.ModuleType("mlx_qwen3_asr.convert")
    convert.quantize_model = quantize_model
    pkg.convert = convert
    for name, module in (
        ("mlx", mlx_pkg), ("mlx.core", mx),
        ("mlx_qwen3_asr", pkg), ("mlx_qwen3_asr.convert", convert),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return SimpleNamespace(events=events, sessions=sessions)


def test_quant_env_defaults_to_zero(monkeypatch):
    """CW_MLX_QUANT_BITS 未设或为空串时默认 0（FP16，零回归）。"""
    monkeypatch.delenv("CW_MLX_QUANT_BITS", raising=False)
    assert _load_config_isolated().QwenASRMLXArgs.quant_bits == 0
    monkeypatch.setenv("CW_MLX_QUANT_BITS", "")
    assert _load_config_isolated().QwenASRMLXArgs.quant_bits == 0


@pytest.mark.parametrize("raw", ["0", "4", "8"])
def test_quant_env_reads_valid_values(monkeypatch, raw):
    monkeypatch.setenv("CW_MLX_QUANT_BITS", raw)
    assert _load_config_isolated().QwenASRMLXArgs.quant_bits == int(raw)


@pytest.mark.parametrize("bad", ["2", "16", "-4", "1.5", "abc"])
def test_quant_env_rejects_invalid(monkeypatch, bad):
    """非 0/4/8 的值在加载配置时立刻报错，不拖到模型加载之后。"""
    monkeypatch.setenv("CW_MLX_QUANT_BITS", bad)
    with pytest.raises(ValueError, match="CW_MLX_QUANT_BITS 必须是 0、4 或 8"):
        _load_config_isolated()


def test_factory_passes_quant_bits_to_engine_config(fake_mlx, monkeypatch):
    """工厂把 QwenASRMLXArgs.quant_bits 原样展开进 MLXEngineConfig（字段名严格一致）。"""
    import dataclasses

    from config_server import QwenASRMLXArgs
    from core.server.engines.factory import EngineFactory
    from core.server.engines.qwen_asr_mlx.asr_engine import MLXEngineConfig

    monkeypatch.setattr(QwenASRMLXArgs, "quant_bits", 8)
    engine = EngineFactory.create_asr_engine("qwen_asr_mlx")
    assert engine.config.quant_bits == 8
    assert "quant_bits" in {f.name for f in dataclasses.fields(MLXEngineConfig)}


@pytest.mark.parametrize("bits", [0, 4, 8])
def test_engine_accepts_legal_quant_bits_without_model(fake_mlx, bits):
    """0/4/8 均合法；假 Session 没有 .model 时不量化也不碰 mlx.core。"""
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig

    engine = QwenASRMLXEngine(MLXEngineConfig(model="x", quant_bits=bits))
    assert engine.config.quant_bits == bits


@pytest.mark.parametrize("bad", [2, 16, -4, "8"])
def test_engine_rejects_invalid_quant_bits_before_loading_model(fake_mlx_quant, bad):
    """非法 quant_bits 在构造 Session 之前就抛 ValueError：加载要下载/转换数 GB 权重。"""
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig

    with pytest.raises(ValueError, match="quant_bits 必须是 0、4 或 8"):
        QwenASRMLXEngine(MLXEngineConfig(model="x", quant_bits=bad))
    assert fake_mlx_quant.events == []


@pytest.mark.parametrize("bits", [4, 8])
def test_engine_quantizes_then_evals_and_clears_cache(fake_mlx_quant, bits):
    """quant_bits=4/8：先 quantize_model(model, bits=…, group_size=64)，
    再 eval 落图，最后 clear_cache，顺序与 MLXForceAligner 同源。"""
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig

    QwenASRMLXEngine(MLXEngineConfig(model="x", quant_bits=bits))

    model = fake_mlx_quant.sessions[0].model
    events = fake_mlx_quant.events
    assert [event[0] for event in events] == ["session", "quantize", "eval", "clear_cache"]
    assert events[1] == ("quantize", model, bits, 64)
    assert events[2] == ("eval", (model.params,))


def test_engine_quant_bits_zero_keeps_fp16_weights(fake_mlx_quant):
    """默认 quant_bits=0 不量化：没有 quantize 调用，eval + clear_cache 照常。"""
    from core.server.engines.qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig

    QwenASRMLXEngine(MLXEngineConfig(model="x"))

    assert [event[0] for event in fake_mlx_quant.events] == ["session", "eval", "clear_cache"]
