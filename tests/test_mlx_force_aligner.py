# coding: utf-8
"""
原生 MLX ForceAligner 适配层契约测试（无需真机 MLX，使用注入的假模块）。

CI 环境没有 mlx / mlx-qwen3-asr，因此本文件用「假 mlx.core + 假 ForcedAligner +
假 quantize_model」驱动真实适配层代码，覆盖五类不变式：

1. 配置解析：CW_ALIGNER_BACKEND / CW_MLX_ALIGNER_* 的默认值、合法值、
   非法值 fail-fast（隔离 exec 加载 config_server.py，严禁 reload）。
2. reconcile_aligned_items 标点还原契约：中文含标点、首字前前置符号、
   中英混排含空格撇号、空 items 不伪造 0.0 假时间戳。
3. MLXForceAligner 假 MLX 全流程：量化位数分流（4/8 量化、0 只清缓存）、
   offset_sec 叠加、语言映射、dtype 映射、空文本早退、cleanup。
4. EngineFactory.create_align_engine 后端分流：mlx / gguf / 非法值 fail-fast。
5. 与 TaskPipeline.process_segment 联调：tokens/timestamps 长度与拼接契约、
   对齐器返回空列表时按「对齐器未返回时间戳」显式 fail-fast。
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tests.test_qwen_asr_vllm_engine import _HealthService

import config_server
from config_server import ForceAlignerMLXArgs, ServerConfig
from core.server.engines.base import EngineCapabilities
from core.server.engines.factory import EngineFactory
from core.server.engines.force_aligner_mlx.align_engine import (
    ForcedAlignItem,
    ForcedAlignResult,
    MLXAlignerConfig,
    MLXForceAligner,
    clamp_aligned_items,
    reconcile_aligned_items,
)
from core.server.schema import Task
from core.server.state import WorkerState
from core.server.worker import pipeline as pipeline_module

REPO_ROOT = Path(__file__).resolve().parents[1]


# ═══════════════════════════════════════════════════ 1. 配置解析（隔离加载）


def _load_config_isolated():
    """把 config_server 源码 exec 到独立临时 module（不触碰 sys.modules）。

    环境变量在 exec（类体求值）时读取；调用方先用 monkeypatch.setenv/delenv
    固定环境。严禁对 config_server 做模块级 reload。
    """
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated_mlx_aligner", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_aligner_backend_default_is_gguf(monkeypatch):
    monkeypatch.delenv("CW_ALIGNER_BACKEND", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "gguf"


@pytest.mark.parametrize("raw", ["mlx", "MLX", " Mlx "])
def test_aligner_backend_accepts_mlx(monkeypatch, raw):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", raw)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "mlx"


def test_aligner_backend_blank_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", "   ")
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "gguf"


@pytest.mark.parametrize("bad", ["onnx", "gguf2", "mlx gguf"])
def test_aligner_backend_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", bad)
    with pytest.raises(ValueError, match="CW_ALIGNER_BACKEND 必须是 gguf、mlx、cuda 或 interpolate"):
        _load_config_isolated()


def test_mlx_aligner_bits_default_is_4(monkeypatch):
    monkeypatch.delenv("CW_MLX_ALIGNER_BITS", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerMLXArgs.bits == 4


@pytest.mark.parametrize("raw,expected", [("0", 0), ("4", 4), ("8", 8), (" 8 ", 8)])
def test_mlx_aligner_bits_accepts_valid(monkeypatch, raw, expected):
    monkeypatch.setenv("CW_MLX_ALIGNER_BITS", raw)
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerMLXArgs.bits == expected


@pytest.mark.parametrize("bad", ["2", "16", "abc", "-4"])
def test_mlx_aligner_bits_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("CW_MLX_ALIGNER_BITS", bad)
    with pytest.raises(ValueError, match="CW_MLX_ALIGNER_BITS 必须是 0、4 或 8"):
        _load_config_isolated()


def test_mlx_aligner_args_defaults(monkeypatch):
    monkeypatch.delenv("CW_MLX_ALIGNER_MODEL", raising=False)
    monkeypatch.delenv("CW_MLX_ALIGNER_DTYPE", raising=False)
    monkeypatch.delenv("CW_MLX_ALIGNER_BITS", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerMLXArgs.model == "Qwen/Qwen3-ForcedAligner-0.6B"
    assert cfg.ForceAlignerMLXArgs.dtype is None
    assert cfg.ForceAlignerMLXArgs.bits == 4


def test_mlx_aligner_args_env_overrides(monkeypatch):
    monkeypatch.setenv("CW_MLX_ALIGNER_MODEL", "/local/aligner-dir")
    monkeypatch.setenv("CW_MLX_ALIGNER_DTYPE", "bfloat16")
    monkeypatch.setenv("CW_MLX_ALIGNER_BITS", "8")
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerMLXArgs.model == "/local/aligner-dir"
    assert cfg.ForceAlignerMLXArgs.dtype == "bfloat16"
    assert cfg.ForceAlignerMLXArgs.bits == 8


def test_mlx_aligner_dtype_normalizes_case(monkeypatch):
    monkeypatch.setenv("CW_MLX_ALIGNER_DTYPE", " BFloat16 ")
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerMLXArgs.dtype == "bfloat16"


@pytest.mark.parametrize("bad", ["int32", "bool_", "float32", "not_a_dtype"])
def test_mlx_aligner_dtype_rejects_non_float(monkeypatch, bad):
    monkeypatch.setenv("CW_MLX_ALIGNER_DTYPE", bad)
    with pytest.raises(ValueError, match="CW_MLX_ALIGNER_DTYPE 必须是 float16 或 bfloat16"):
        _load_config_isolated()


def test_mlx_aligner_args_fields_match_config():
    """Args 公开类属性集合必须与 MLXAlignerConfig dataclass 字段严格一一对应，
    否则工厂展开 MLXAlignerConfig(**kwargs) 时直接报未知字段。"""
    import dataclasses

    args_keys = {k for k in vars(ForceAlignerMLXArgs) if not k.startswith("_")}
    config_fields = {f.name for f in dataclasses.fields(MLXAlignerConfig)}
    assert args_keys == config_fields, (
        f"Args 与 MLXAlignerConfig 字段不一致: args={args_keys} config={config_fields}"
    )


# ══════════════════════════════════ 2. reconcile_aligned_items 标点还原契约


def test_reconcile_chinese_punctuation_restored():
    """中文含标点：join 还原原文，标点挂前字 end_time，时间戳单调非降。"""
    original = "过来，宝贝，过来。"
    items = [
        ForcedAlignItem(text="过来", start_time=0.0, end_time=0.5),
        ForcedAlignItem(text="宝贝", start_time=0.6, end_time=1.0),
        ForcedAlignItem(text="过来", start_time=1.1, end_time=1.5),
    ]
    result = reconcile_aligned_items(original, items)
    assert [(it.text, it.start_time, it.end_time) for it in result] == [
        ("过来", 0.0, 0.5),
        ("，", 0.5, 0.5),   # 第一个逗号挂「过来」end_time
        ("宝贝", 0.6, 1.0),
        ("，", 1.0, 1.0),   # 第二个逗号挂「宝贝」end_time
        ("过来", 1.1, 1.5),
        ("。", 1.5, 1.5),   # 末尾句号挂最后一个字 end_time
    ]
    assert "".join(it.text for it in result) == original
    times = []
    for it in result:
        times.extend([it.start_time, it.end_time])
    assert times == sorted(times), "时间戳应单调非降"


def test_reconcile_leading_punctuation_hangs_on_first_start():
    """首字之前的前置符号挂 items[0].start_time。"""
    original = "「你好」"
    items = [
        ForcedAlignItem(text="你", start_time=0.2, end_time=0.4),
        ForcedAlignItem(text="好", start_time=0.5, end_time=0.8),
    ]
    result = reconcile_aligned_items(original, items)
    assert [(it.text, it.start_time, it.end_time) for it in result] == [
        ("「", 0.2, 0.2),
        ("你", 0.2, 0.4),
        ("好", 0.5, 0.8),
        ("」", 0.8, 0.8),
    ]
    assert "".join(it.text for it in result) == original


def test_reconcile_mixed_language_with_space_and_apostrophe():
    """中英混排含空格、撇号与标点：还原完整不丢字符。"""
    original = "Hello, world! 你好，AI's 时代。"
    items = [
        ForcedAlignItem(text="Hello", start_time=0.0, end_time=0.3),
        ForcedAlignItem(text="world", start_time=0.3, end_time=0.6),
        ForcedAlignItem(text="你", start_time=0.6, end_time=0.8),
        ForcedAlignItem(text="好", start_time=0.8, end_time=1.0),
        ForcedAlignItem(text="AI's", start_time=1.0, end_time=1.3),
        ForcedAlignItem(text="时代", start_time=1.3, end_time=1.6),
    ]
    result = reconcile_aligned_items(original, items)
    assert "".join(it.text for it in result) == original
    times = []
    for it in result:
        times.extend([it.start_time, it.end_time])
    assert times == sorted(times), "时间戳应单调非降"


def test_reconcile_empty_items_never_fakes_timestamps():
    """items 为空时返回 []：绝不伪造 0.0 假时间戳蒙混过关。"""
    assert reconcile_aligned_items("有文本但没有对齐", []) == []
    assert reconcile_aligned_items("", []) == []
    assert reconcile_aligned_items("", None) == []


def test_reconcile_unmatched_token_failfast():
    """token 无法在原文定位时必须 fail-fast 抛 RuntimeError，绝不返回重复文本。

    静默降级（保持原样且不推进 curr_ptr）会让末尾残余补齐把未消费的原文
    整段重复拼进去，破坏 "".join(tokens) == original_text 契约。
    """
    with pytest.raises(RuntimeError) as excinfo:
        reconcile_aligned_items(
            "你好世界", [ForcedAlignItem(text="不存在", start_time=0.1, end_time=0.2)],
        )
    message = str(excinfo.value)
    assert "不存在" in message
    assert "index=0" in message
    assert "curr_ptr=0" in message


def test_reconcile_missing_leading_chars_failfast():
    """对齐器漏掉首部正文（"你好"）：间隙含保留字符必须 fail-fast，
    绝不能把正文字符打上零时长时间戳。"""
    with pytest.raises(RuntimeError, match="漏掉原文中的正文字符") as excinfo:
        reconcile_aligned_items(
            "你好，世界",
            [ForcedAlignItem(text="世", start_time=1.0, end_time=1.5),
             ForcedAlignItem(text="界", start_time=1.5, end_time=2.0)],
        )
    assert "gap_text='你好，'" in str(excinfo.value)


def test_reconcile_missing_middle_chars_failfast():
    """对齐器漏掉中部正文（"好"）：间隙含保留字符必须 fail-fast。"""
    with pytest.raises(RuntimeError, match="漏掉原文中的正文字符"):
        reconcile_aligned_items(
            "你好，世界",
            [ForcedAlignItem(text="你", start_time=0.0, end_time=0.5),
             ForcedAlignItem(text="界", start_time=1.5, end_time=2.0)],
        )


def test_reconcile_missing_tail_chars_failfast():
    """对齐器漏掉尾部正文（"好世界"）：残余含保留字符必须 fail-fast。"""
    with pytest.raises(RuntimeError, match="漏掉原文末尾的正文字符"):
        reconcile_aligned_items(
            "你好，世界",
            [ForcedAlignItem(text="你", start_time=0.0, end_time=0.5)],
        )


def test_forced_align_result_container_protocol():
    """ForcedAlignResult 支持 __iter__ / __len__ / __getitem__，供 TaskPipeline 消费。"""
    items = [
        ForcedAlignItem(text="测", start_time=0.0, end_time=0.5),
        ForcedAlignItem(text="试", start_time=0.5, end_time=1.0),
    ]
    res = ForcedAlignResult(items=items)
    assert list(res) == items
    assert len(res) == 2
    assert res[0] is items[0]
    assert res.items is items


def test_mlx_engine_clamp_is_shared_implementation():
    """force_aligner_mlx.align_engine 再导出的 clamp_aligned_items 必须就是
    aligner_reconcile 的同一实现（与 reconcile_aligned_items 同源，无副本）。"""
    import core.server.engines.aligner_reconcile as aligner_reconcile_mod
    assert clamp_aligned_items is aligner_reconcile_mod.clamp_aligned_items


def test_clamp_aligned_items_reexported_in_all():
    """clamp_aligned_items 在模块 __all__ 中再导出（既有导出全部保留）。"""
    from core.server.engines.force_aligner_mlx import align_engine as mlx_align_engine
    assert "clamp_aligned_items" in mlx_align_engine.__all__
    assert "reconcile_aligned_items" in mlx_align_engine.__all__


# ═══════════════════════════════════════ 3. MLXForceAligner 假 MLX 全流程


class _FakeModel:
    def parameters(self):
        return ["fake-params"]


class _FakeForcedAligner:
    """模拟 mlx_qwen3_asr.forced_aligner.ForcedAligner：记录构造与 align 调用。"""
    attach_backend = True   # 类属性：测试可用 monkeypatch 改为 False
    instances = []

    def __init__(self, **kwargs):
        self.init_kwargs = kwargs
        self._backend = (
            SimpleNamespace(model=_FakeModel()) if type(self).attach_backend else None
        )
        self.ensure_loaded_calls = 0
        self.align_calls = []
        self.raw_items = []
        type(self).instances.append(self)

    def _ensure_loaded(self):
        self.ensure_loaded_calls += 1

    def align(self, audio, text, language):
        self.align_calls.append({
            "audio_len": len(audio),
            "audio_dtype": str(audio.dtype),
            "text": text,
            "language": language,
        })
        return list(self.raw_items)


@pytest.fixture
def fake_mlx_aligner(monkeypatch):
    """注入假 mlx 生态（forced_aligner / convert / mlx.core），返回调用记录 log。"""
    log = {"quantize_calls": [], "eval_calls": [], "clear_cache": 0}

    fake_mx = types.ModuleType("mlx.core")
    fake_mx.float16 = "MX_FLOAT16"
    fake_mx.bfloat16 = "MX_BFLOAT16"
    # 真实 mlx.core 也有非权重浮点 dtype；哨兵必须存在，才能验证白名单校验
    # （而非 hasattr 缺属性）拒绝了 int32/bool_ 这类值
    fake_mx.int32 = "MX_INT32"
    fake_mx.bool_ = "MX_BOOL"
    fake_mx.eval = lambda params: log["eval_calls"].append(params)
    fake_mx.clear_cache = lambda: log.__setitem__("clear_cache", log["clear_cache"] + 1)
    mlx_pkg = types.ModuleType("mlx")
    mlx_pkg.core = fake_mx
    monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)

    pkg = types.ModuleType("mlx_qwen3_asr")
    aligner_mod = types.ModuleType("mlx_qwen3_asr.forced_aligner")
    aligner_mod.ForcedAligner = _FakeForcedAligner
    pkg.forced_aligner = aligner_mod
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", pkg)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.forced_aligner", aligner_mod)

    convert_mod = types.ModuleType("mlx_qwen3_asr.convert")

    def _quantize_model(model, bits=None, group_size=None):
        log["quantize_calls"].append({"bits": bits, "group_size": group_size})

    convert_mod.quantize_model = _quantize_model
    pkg.convert = convert_mod
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.convert", convert_mod)

    _FakeForcedAligner.instances = []
    return log


def _make_engine(bits=4, dtype=None):
    return MLXForceAligner(MLXAlignerConfig(model="test-aligner", dtype=dtype, bits=bits))


def _aligner() -> _FakeForcedAligner:
    return _FakeForcedAligner.instances[0]


@pytest.mark.parametrize("bits", [4, 8])
def test_quantize_triggered_for_bits_4_and_8(fake_mlx_aligner, bits):
    engine = _make_engine(bits=bits)
    assert _aligner().ensure_loaded_calls == 1, "构造期应立即 _ensure_loaded 完成加载"
    assert fake_mlx_aligner["quantize_calls"] == [{"bits": bits, "group_size": 64}]
    assert fake_mlx_aligner["eval_calls"] == [["fake-params"]]
    assert fake_mlx_aligner["clear_cache"] == 1


def test_bits_zero_skips_quantize_but_still_clears_cache(fake_mlx_aligner):
    """bits=0（FP16）不量化，但加载了真实模型仍 eval + clear_cache 释放临时缓冲。"""
    _make_engine(bits=0)
    assert fake_mlx_aligner["quantize_calls"] == []
    assert fake_mlx_aligner["eval_calls"] == [["fake-params"]]
    assert fake_mlx_aligner["clear_cache"] == 1


def test_no_backend_model_skips_mlx_calls(monkeypatch, fake_mlx_aligner):
    """底层对象没有 _backend.model（假替身）时不触发任何 mlx 调用。"""
    monkeypatch.setattr(_FakeForcedAligner, "attach_backend", False)
    _make_engine(bits=4)
    assert fake_mlx_aligner["quantize_calls"] == []
    assert fake_mlx_aligner["eval_calls"] == []
    assert fake_mlx_aligner["clear_cache"] == 0


@pytest.mark.parametrize("bad_bits", [2, 16, -4])
def test_invalid_bits_raises_before_any_import(bad_bits):
    with pytest.raises(ValueError, match="bits 必须是 0、4 或 8"):
        _make_engine(bits=bad_bits)


def test_import_failure_raises_runtime_error(monkeypatch):
    """无法导入 mlx_qwen3_asr 时抛清晰 RuntimeError（说明仅 Apple Silicon 可用）。"""
    # 即使真机装了 mlx_qwen3_asr，也强制走导入失败分支
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", None)
    with pytest.raises(RuntimeError, match="Apple Silicon"):
        MLXForceAligner(MLXAlignerConfig(model="x", bits=4))


def test_dtype_mapped_to_mx_object(fake_mlx_aligner):
    _make_engine(dtype="float16")
    assert _aligner().init_kwargs == {"model_path": "test-aligner", "dtype": "MX_FLOAT16"}


@pytest.mark.parametrize("bad_dtype", ["int32", "bool_", "not_a_dtype", "Int32"])
def test_non_float_dtype_rejected_by_engine(fake_mlx_aligner, bad_dtype):
    """dtype 白名单：非权重浮点 dtype（int32/bool_ 即使 mx 有该属性）必须在
    启动预检期被拒绝，不能拖到推理阶段才炸。"""
    with pytest.raises(RuntimeError, match="仅允许 float16"):
        _make_engine(dtype=bad_dtype)
    # 被拒绝的 dtype 不应构造出底层对齐器
    assert _FakeForcedAligner.instances == []


def test_dtype_none_not_passed(fake_mlx_aligner):
    _make_engine(dtype=None)
    assert _aligner().init_kwargs == {"model_path": "test-aligner"}


def test_dtype_with_whitespace_and_case_normalized(fake_mlx_aligner):
    """编程直传 dtype=" Float16 "：先 strip().lower() 规范化再白名单/映射，
    正常映射到 mx.float16，不能在 hasattr 处漏网报错。"""
    _make_engine(dtype=" Float16 ")
    assert _aligner().init_kwargs == {"model_path": "test-aligner", "dtype": "MX_FLOAT16"}


def test_invalid_dtype_raises(fake_mlx_aligner):
    with pytest.raises(RuntimeError, match="无效的 dtype"):
        _make_engine(dtype="not_a_dtype")


def test_align_converts_audio_to_float32(fake_mlx_aligner):
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [SimpleNamespace(text="测", start_time=0.0, end_time=0.5)]
    audio = np.zeros(32000, dtype=np.float64)  # 故意给 float64；2.0s 覆盖 0.5s 假时间戳
    res = engine.align(audio, "测", language="chinese")
    call = aligner.align_calls[0]
    assert call["audio_dtype"] == "float32"
    assert call["text"] == "测"
    assert [it.text for it in res.items] == ["测"]


@pytest.mark.parametrize(
    "lang,expected",
    [("zh", "Chinese"), ("chinese", "Chinese"), ("english", "English"),
     (None, "Chinese"), ("auto", "Chinese")],
)
def test_language_mapping(fake_mlx_aligner, lang, expected):
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [SimpleNamespace(text="测", start_time=0.0, end_time=0.5)]
    engine.align(np.zeros(32000, dtype=np.float32), "测", language=lang)
    assert aligner.align_calls[0]["language"] == expected


def test_offset_sec_added_to_all_items(fake_mlx_aligner):
    """offset_sec 应叠加到全部 item 的时间戳（含还原出的标点间隙项）。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=0.6, end_time=1.0),
    ]
    res = engine.align(
        np.zeros(32000, dtype=np.float32), "过来，宝贝。", offset_sec=30.0,
    )
    assert [(it.text, it.start_time, it.end_time) for it in res.items] == [
        ("过来", 30.0, 30.5),
        ("，", 30.5, 30.5),
        ("宝贝", 30.6, 31.0),
        ("。", 31.0, 31.0),
    ]


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_text_early_return_without_bottom_call(fake_mlx_aligner, text):
    """空文本（含纯空白）早退返回空结果，不调底层 aligner。"""
    engine = _make_engine()
    res = engine.align(np.zeros(1600, dtype=np.float32), text)
    assert res.items == []
    assert _aligner().align_calls == []


def test_empty_raw_items_returns_empty_result(fake_mlx_aligner):
    """底层返回空列表时返回空结果（上游按「对齐器未返回时间戳」fail-fast）。"""
    engine = _make_engine()
    _aligner().raw_items = []
    res = engine.align(np.zeros(1600, dtype=np.float32), "过来")
    assert res.items == []


def test_cleanup_sets_none_and_clears_cache(fake_mlx_aligner):
    engine = _make_engine()
    engine.cleanup()
    assert engine._aligner is None
    assert fake_mlx_aligner["clear_cache"] == 2  # 构造期 1 次 + cleanup 1 次


def test_align_far_beyond_segment_clamped_into_segment_window(fake_mlx_aligner):
    """底层吐出远超分段时长的时间戳（51.0s/52.0s vs 1.0s 音频）且带末尾
    标点：全部 token 与标点严格裁进 [offset_sec, offset_sec + seg_duration]，
    join 保持原文。复现真实压测中越界时间戳跨段交错缺陷。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [
        SimpleNamespace(text="过来", start_time=51.0, end_time=51.5),
        SimpleNamespace(text="宝贝", start_time=51.6, end_time=52.0),
    ]
    # 16000 采样 = 1.0s 分段；offset 3585.0 → 合法窗口 [3585.0, 3586.0]
    res = engine.align(
        np.zeros(16000, dtype=np.float32), "过来，宝贝。", offset_sec=3585.0,
    )
    assert [(it.text, it.start_time, it.end_time) for it in res.items] == [
        ("过来", 3586.0, 3586.0),
        ("，", 3586.0, 3586.0),
        ("宝贝", 3586.0, 3586.0),
        ("。", 3586.0, 3586.0),
    ]
    assert "".join(it.text for it in res.items) == "过来，宝贝。"
    for it in res.items:
        assert 3585.0 <= it.start_time <= it.end_time <= 3586.0


def test_align_mixed_normal_and_overflow_timestamps(fake_mlx_aligner):
    """正常 token 零误差保留、越界 token 裁到段尾：同一分段内两种情形并存。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=51.0, end_time=52.0),
    ]
    res = engine.align(
        np.zeros(16000, dtype=np.float32), "过来，宝贝。", offset_sec=3585.0,
    )
    assert [(it.text, it.start_time, it.end_time) for it in res.items] == [
        ("过来", 3585.0, 3585.5),
        ("，", 3585.5, 3585.5),
        ("宝贝", 3586.0, 3586.0),
        ("。", 3586.0, 3586.0),
    ]
    assert "".join(it.text for it in res.items) == "过来，宝贝。"
    for it in res.items:
        assert 3585.0 <= it.start_time <= it.end_time <= 3586.0


# ═══════════════════════════════════════ 4. EngineFactory 后端分流


def _fake_module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def test_factory_mlx_backend_returns_mlx_aligner(monkeypatch, fake_mlx_aligner):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "mlx")
    engine = EngineFactory.create_align_engine()
    assert type(engine).__name__ == "MLXForceAligner"
    # ForceAlignerMLXArgs 原样展开进 MLXAlignerConfig
    assert engine.config.model == ForceAlignerMLXArgs.model
    assert engine.config.bits == ForceAlignerMLXArgs.bits
    assert engine.config.dtype == ForceAlignerMLXArgs.dtype


def test_factory_backend_case_insensitive(monkeypatch, fake_mlx_aligner):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "MLX")
    engine = EngineFactory.create_align_engine()
    assert type(engine).__name__ == "MLXForceAligner"


def test_factory_gguf_backend_keeps_original_path(monkeypatch):
    """aligner_backend=gguf（默认）保持既有 GGUF 加载路径与 Args 展开逻辑。"""
    from config_server import ForceAlignerGGUFArgs

    monkeypatch.setattr(ServerConfig, "aligner_backend", "gguf")
    captured = {}

    class _FakeConfig:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    class _FakeGGUFAligner:
        def __init__(self, config):
            self.config = config

    module_name = "core.server.engines.force_aligner_gguf.align_engine"
    monkeypatch.setitem(sys.modules, module_name, _fake_module(
        module_name, AlignerConfig=_FakeConfig, QwenForceAligner=_FakeGGUFAligner,
    ))
    engine = EngineFactory.create_align_engine()
    assert isinstance(engine, _FakeGGUFAligner)
    assert captured["model_dir"] == ForceAlignerGGUFArgs.model_dir


def test_factory_invalid_backend_raises(monkeypatch):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "onnx")
    with pytest.raises(ValueError, match="不支持的对齐器后端 'onnx'"):
        EngineFactory.create_align_engine()


# ══════════════════════════════ 5. 与 TaskPipeline.process_segment 联调


class _FakeStream:
    def __init__(self, text):
        self.result = SimpleNamespace(text=text, tokens=[], timestamps=[])

    def accept_waveform(self, sample_rate, audio):
        pass


class _FakeRecognizer:
    """[ASR, PUNC] 能力（无 TIMESTAMPS）：file 任务触发外挂对齐分支。"""
    capabilities = [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    def __init__(self, text):
        self.text = text

    def create_stream(self):
        return _FakeStream(self.text)

    def decode_stream(self, stream, **kwargs):
        pass


def _make_task(samples=32000):
    # 32000 采样 = 2.0s：假时间戳最长 1.5s，必须落在分段音频时长内（越界会被裁剪）
    data = np.zeros(samples, dtype=np.float32).tobytes()
    return Task(
        type="file", data=data, offset=0.0, overlap=0.0, task_id="align-t",
        socket_id="socket-a", is_final=False, time_start=0.0, time_submit=0.0,
        language="chinese", context="", seq_no=0,
    )


def _run_file_segment(monkeypatch, aligner, text):
    monkeypatch.setattr(pipeline_module.Config, "gpu_boost_enabled", False)
    pipeline = pipeline_module.TaskPipeline(
        recognizer=_FakeRecognizer(text), punc_model=None, aligner=aligner,
        state=WorkerState(),
    )
    return pipeline.process_segment(_make_task())


def test_pipeline_contract_with_mlx_aligner(monkeypatch, fake_mlx_aligner):
    """联调：产出 len(tokens) == len(timestamps) 且 "".join(tokens) == 原文。"""
    text = "过来，宝贝，过来。"
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_items = [
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=0.6, end_time=1.0),
        SimpleNamespace(text="过来", start_time=1.1, end_time=1.5),
    ]
    segment = _run_file_segment(monkeypatch, engine, text)
    assert len(segment.tokens) == len(segment.timestamps)
    assert "".join(segment.tokens) == text
    assert segment.timestamps == [0.0, 0.5, 0.6, 1.0, 1.1, 1.5]


def test_pipeline_failfast_when_aligner_returns_empty(monkeypatch, fake_mlx_aligner):
    """底层对齐器返回空列表：TaskPipeline 按「对齐器未返回时间戳」显式 fail-fast。"""
    engine = _make_engine()
    _aligner().raw_items = []
    with pytest.raises(RuntimeError, match="对齐器未返回时间戳"):
        _run_file_segment(monkeypatch, engine, "过来，宝贝，过来。")


# ══════════════════════════════════ 6. deploy/update.sh 对齐后端空白处理（R2 门禁）


def _run_git(*args, cwd=None):
    return subprocess.run(
        ["git", *map(str, args)], cwd=cwd, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _make_update_script_repo(root):
    """seed → bare origin → clone 的最小 git 链（含 update.sh + llama_build_info）。

    参照 tests/test_deploy_scripts.py 的 deployment_clone 精简而来：只保留
    预检阶段必需的文件；llama 动态库目录刻意不建（缺库触发预检失败路径）。
    """
    origin = root / "origin.git"
    seed = root / "seed"
    clone = root / "clone"
    seed.mkdir(parents=True)
    _run_git("init", "--bare", "--initial-branch=main", origin)
    _run_git("init", "--initial-branch=main", cwd=seed)
    _run_git("-C", seed, "config", "user.name", "mlx-aligner-test")
    _run_git("-C", seed, "config", "user.email", "mlx-aligner-test@example.invalid")
    for name in ("requirements-server-macos.txt", "requirements-server-linux.txt",
                 "requirements-server.txt"):
        (seed / name).write_text("# fake requirements\n", encoding="utf-8")
    (seed / "deploy").mkdir()
    shutil.copy2(REPO_ROOT / "deploy" / "update.sh", seed / "deploy" / "update.sh")
    (seed / "core" / "server" / "engines").mkdir(parents=True)
    (seed / "core" / "server" / "engines" / "llama_build_info.py").write_text(
        'LLAMA_BUILD = "b10621"\n', encoding="utf-8"
    )
    _run_git("-C", seed, "add", "requirements-server-macos.txt",
             "requirements-server-linux.txt", "requirements-server.txt",
             "deploy/update.sh", "core/server/engines/llama_build_info.py")
    _run_git("-C", seed, "commit", "-m", "update script fixture")
    _run_git("-C", seed, "remote", "add", "origin", origin)
    _run_git("-C", seed, "push", "-u", "origin", "main")
    _run_git("clone", origin, clone)
    return clone


def _make_fake_tools(bin_dir):
    """fake deploy-python / pm2 / uname；健康检查使用真实本地 HTTP 服务。"""
    deploy_python = bin_dir / "deploy-python"
    deploy_python.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$UPDATE_TEST_PYTHON_ARGS\"\nexit 0\n",
        encoding="utf-8",
    )
    pm2 = bin_dir / "pm2"
    pm2.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$UPDATE_TEST_PM2_ARGS\"\nexit 0\n",
        encoding="utf-8",
    )
    uname = bin_dir / "uname"
    uname.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"${UPDATE_TEST_UNAME:-Darwin}\"\n", encoding="utf-8",
    )
    for tool in (deploy_python, pm2, uname):
        tool.chmod(0o755)


def _run_update_script(clone, bin_dir, *, aligner_backend):
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env.update({
        "DEPLOY_PYTHON": str(bin_dir / "deploy-python"),
        "CW_MODEL_TYPE": "qwen_asr_mlx",
        "DEPLOY_PROCESS_NAME": "fake-server",
        "DEPLOY_HEALTH_TIMEOUT": "1",
        "DEPLOY_HEALTH_INTERVAL": "1",
        "UPDATE_TEST_PYTHON_ARGS": str(clone.parent / "python-args.log"),
        "UPDATE_TEST_PM2_ARGS": str(clone.parent / "pm2-args.log"),
        "CW_ALIGNER_BACKEND": aligner_backend,
    })
    sha = _run_git("rev-parse", "--short", "HEAD", cwd=clone).stdout.strip()
    with _HealthService({"status": "ok", "git_sha": sha}) as health:
        env["DEPLOY_PORT"] = str(health.port)
        return subprocess.run(
            ["bash", str(clone / "deploy" / "update.sh"), "main"],
            cwd=clone, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )


def test_update_script_aligner_backend_whitespace_handling(tmp_path):
    """CW_ALIGNER_BACKEND 空白/大小写处理与 config_server 语义一致：
    " Mlx " 规范化为 mlx 跳过 llama 预检；纯空白回退 gguf，缺库时阻止部署。
    （bash -n 语法检查内联在本函数首步。）"""
    # bash -n 语法护栏
    syntax = subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "deploy" / "update.sh")],
        capture_output=True, text=True,
    )
    assert syntax.returncode == 0, syntax.stderr

    # 场景 A：" Mlx "（首尾空白 + 混合大小写）→ 规范化为 mlx → 跳过预检走到 pm2
    clone_a = _make_update_script_repo(tmp_path / "case-mixed")
    bin_dir_a = tmp_path / "bin-a"
    bin_dir_a.mkdir()
    _make_fake_tools(bin_dir_a)
    result_a = _run_update_script(clone_a, bin_dir_a, aligner_backend=" Mlx ")
    assert "跳过 llama 预检" in result_a.stdout, (
        f"带空白的 mlx 后端未跳过预检：stdout={result_a.stdout!r} stderr={result_a.stderr!r}"
    )
    assert "llama 预检失败" not in result_a.stderr
    assert (tmp_path / "case-mixed" / "pm2-args.log").is_file(), (
        "跳过预检后应继续走到 pm2 restart（pm2 argv log 缺失说明被预检拦截）"
    )

    # 场景 B："   "（纯空白）→ 回退 gguf → 缺 llama 动态库时预检失败阻止部署
    clone_b = _make_update_script_repo(tmp_path / "case-blank")
    bin_dir_b = tmp_path / "bin-b"
    bin_dir_b.mkdir()
    _make_fake_tools(bin_dir_b)
    result_b = _run_update_script(clone_b, bin_dir_b, aligner_backend="   ")
    assert result_b.returncode != 0, "纯空白后端应回退 gguf 并被缺库预检阻止"
    assert "llama 预检失败" in result_b.stderr
    assert not (tmp_path / "case-blank" / "pm2-args.log").is_file(), (
        "预检失败后不得走到 pm2 restart"
    )


def test_mlx_aligner_dependencies_declared():
    """requirements-server-macos.txt 必须显式声明 mlx 与 mlx-qwen3-asr。

    R2 门禁 finding reliability.mlx-aligner-dependency-not-declared 的核验证据：
    依赖声明一直存在（mlx>=0.18.0 / mlx-qwen3-asr==0.3.5），本测试防后续误删，
    并在 CI/diff 中给出可查的明确契约。
    """
    content = (REPO_ROOT / "requirements-server-macos.txt").read_text(encoding="utf-8")
    assert re.search(r"(?m)^mlx[><=~!]", content), "缺少 mlx 依赖声明"
    assert re.search(r"(?m)^mlx-qwen3-asr[><=~!]", content), "缺少 mlx-qwen3-asr 依赖声明"
