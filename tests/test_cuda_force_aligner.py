# coding: utf-8
"""
CUDA 原生 ForceAligner 适配层契约测试（无需真机 GPU，使用注入的假模块）。

CI 环境没有 torch / qwen-asr，因此本文件用「假 torch + 假 Qwen3ForcedAligner」
驱动真实适配层代码，覆盖五类不变式：

1. 配置解析：CW_ALIGNER_BACKEND=cuda（大小写与空白）与 CW_CUDA_ALIGNER_* 的
   默认值、覆盖、非法 dtype fail-fast（隔离 exec 加载 config_server.py，
   严禁 reload）；ForceAlignerCUDAArgs 与 CUDAAlignerConfig 字段 1-to-1 契约。
2. CUDAForceAligner 构造与推理：非法配置抛 cuda-aligner-invalid-config（先于
   torch 导入）、缺依赖抛 cuda-aligner-import-failed、from_pretrained 参数
   透传、固定 bs=1 契约、offset_sec 叠加、标点还原、漏保留字符 fail-fast、
   空返回不造假时间戳、cleanup 调 torch.cuda.empty_cache。
3. 共享模块契约：force_aligner_mlx.align_engine.reconcile_aligned_items is
   aligner_reconcile.reconcile_aligned_items（两个真实消费者同一实现）。
4. EngineFactory.create_align_engine 后端分流：cuda / 非法值 fail-fast。
5. 与 TaskPipeline.process_segments_batch 联调：len(tokens) == len(timestamps)
   且 "".join(tokens) == text_accu 契约。
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import config_server
from config_server import ForceAlignerCUDAArgs, ServerConfig
from core.server.engines import aligner_reconcile
from core.server.engines.aligner_reconcile import clamp_aligned_items
from core.server.engines.base import EngineCapabilities
from core.server.engines.factory import EngineFactory
from core.server.engines.force_aligner_cuda.align_engine import (
    CUDAAlignerConfig,
    CUDAForceAligner,
)
from core.server.engines.force_aligner_mlx.align_engine import (
    ForcedAlignItem,
    reconcile_aligned_items as mlx_reconcile,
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
        "_config_server_isolated_cuda_aligner", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("raw", ["cuda", "CUDA", " Cuda "])
def test_aligner_backend_accepts_cuda(monkeypatch, raw):
    monkeypatch.setenv("CW_ALIGNER_BACKEND", raw)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.aligner_backend == "cuda"


def test_cuda_aligner_args_defaults(monkeypatch):
    monkeypatch.delenv("CW_CUDA_ALIGNER_MODEL", raising=False)
    monkeypatch.delenv("CW_CUDA_ALIGNER_DTYPE", raising=False)
    monkeypatch.delenv("CW_CUDA_ALIGNER_DEVICE", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerCUDAArgs.model == "Qwen/Qwen3-ForcedAligner-0.6B"
    assert cfg.ForceAlignerCUDAArgs.dtype == "bfloat16"
    assert cfg.ForceAlignerCUDAArgs.device == "cuda:0"


def test_cuda_aligner_args_env_overrides(monkeypatch):
    monkeypatch.setenv("CW_CUDA_ALIGNER_MODEL", "/local/cuda-aligner-dir")
    monkeypatch.setenv("CW_CUDA_ALIGNER_DTYPE", "float16")
    monkeypatch.setenv("CW_CUDA_ALIGNER_DEVICE", "cuda:1")
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerCUDAArgs.model == "/local/cuda-aligner-dir"
    assert cfg.ForceAlignerCUDAArgs.dtype == "float16"
    assert cfg.ForceAlignerCUDAArgs.device == "cuda:1"


def test_cuda_aligner_dtype_normalizes_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("CW_CUDA_ALIGNER_DTYPE", " BFloat16 ")
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerCUDAArgs.dtype == "bfloat16"


def test_cuda_aligner_dtype_blank_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("CW_CUDA_ALIGNER_DTYPE", "   ")
    cfg = _load_config_isolated()
    assert cfg.ForceAlignerCUDAArgs.dtype == "bfloat16"


@pytest.mark.parametrize("bad", ["int32", "bool_", "float32", "not_a_dtype"])
def test_cuda_aligner_dtype_rejects_non_float(monkeypatch, bad):
    monkeypatch.setenv("CW_CUDA_ALIGNER_DTYPE", bad)
    with pytest.raises(ValueError, match="CW_CUDA_ALIGNER_DTYPE 必须是 bfloat16 或 float16"):
        _load_config_isolated()


def test_cuda_aligner_args_fields_match_config():
    """Args 公开类属性集合必须与 CUDAAlignerConfig dataclass 字段严格一一对应，
    否则工厂展开 CUDAAlignerConfig(**kwargs) 时直接报未知字段。"""
    import dataclasses

    args_keys = {k for k in vars(ForceAlignerCUDAArgs) if not k.startswith("_")}
    config_fields = {f.name for f in dataclasses.fields(CUDAAlignerConfig)}
    assert args_keys == config_fields, (
        f"Args 与 CUDAAlignerConfig 字段不一致: args={args_keys} config={config_fields}"
    )


# ════════════════════════════════ 2. 假 torch 生态注入 + 引擎构造与推理


class _FakeQwen3ForcedAligner:
    """模拟 qwen_asr.Qwen3ForcedAligner：记录 from_pretrained 与 align 调用。"""
    instances = []

    def __init__(self):
        self.align_calls = []
        self.raw_batch = []
        type(self).instances.append(self)

    @classmethod
    def from_pretrained(cls, model, dtype=None, device_map=None):
        cls.last_pretrained = {
            "model": model, "dtype": dtype, "device_map": device_map,
        }
        return cls()

    def align(self, audio, text, language):
        self.align_calls.append({
            "audio": audio,
            "text": text,
            "language": language,
        })
        return list(self.raw_batch)


@pytest.fixture
def fake_cuda_env(monkeypatch):
    """注入假 torch + 假 qwen_asr，返回调用记录 log。

    fake torch 带 bfloat16/float16 与 int32 哨兵（int32 存在才能证明白名单
    校验而非 hasattr 缺属性在拒绝非权重浮点 dtype）以及 cuda.is_available /
    cuda.empty_cache 替身。
    """
    log = {"empty_cache_calls": 0, "cuda_available": True}

    fake_torch = types.ModuleType("torch")
    fake_torch.bfloat16 = "TORCH_BFLOAT16"
    fake_torch.float16 = "TORCH_FLOAT16"
    fake_torch.int32 = "TORCH_INT32"
    fake_torch.cuda = SimpleNamespace(
        is_available=lambda: log["cuda_available"],
        empty_cache=lambda: log.__setitem__(
            "empty_cache_calls", log["empty_cache_calls"] + 1
        ),
    )

    qwen_asr_pkg = types.ModuleType("qwen_asr")
    qwen_asr_pkg.Qwen3ForcedAligner = _FakeQwen3ForcedAligner

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "qwen_asr", qwen_asr_pkg)

    _FakeQwen3ForcedAligner.instances = []
    _FakeQwen3ForcedAligner.last_pretrained = None
    return log


def _make_engine(dtype="bfloat16", device="cuda:0", model="test-aligner"):
    return CUDAForceAligner(
        CUDAAlignerConfig(model=model, dtype=dtype, device=device)
    )


def _aligner() -> _FakeQwen3ForcedAligner:
    return _FakeQwen3ForcedAligner.instances[0]


# ---- 2a. 构造期严格配置校验（先于 torch 导入，不依赖注入环境）


@pytest.mark.parametrize("bad_model", ["", "   ", None, 123])
def test_invalid_model_raises_invalid_config(bad_model):
    """model 非空白字符串：非法配置立即抛 RuntimeError，无需 torch 可用。"""
    with pytest.raises(RuntimeError, match="cuda-aligner-invalid-config"):
        _make_engine(model=bad_model)


@pytest.mark.parametrize("bad_dtype", ["int32", "float32", "not_a_dtype", "Int32", "", "   ", None])
def test_invalid_dtype_raises_invalid_config(bad_dtype):
    """dtype 白名单（含空串/纯空白拒绝）：非法配置立即抛 RuntimeError。"""
    with pytest.raises(RuntimeError, match="cuda-aligner-invalid-config"):
        _make_engine(dtype=bad_dtype)
    # 白名单校验先于 torch 导入：不应构造出任何底层对齐器
    assert _FakeQwen3ForcedAligner.instances == []


def test_invalid_config_checked_before_torch_import(monkeypatch):
    """配置校验必须先于 torch 导入：即使 import torch 必然失败，
    非法 dtype 也报 cuda-aligner-invalid-config 而非 import-failed。"""
    monkeypatch.setitem(sys.modules, "torch", None)  # import torch 必失败
    with pytest.raises(RuntimeError, match="cuda-aligner-invalid-config"):
        _make_engine(dtype="int32")


@pytest.mark.parametrize("bad_device", ["", "   ", None, 0])
def test_invalid_device_raises_invalid_config(bad_device):
    with pytest.raises(RuntimeError, match="cuda-aligner-invalid-config"):
        _make_engine(device=bad_device)


# ---- 2b. 延迟导入失败路径


def test_import_failure_raises_import_failed(monkeypatch):
    """torch 导入失败：抛含 cuda-aligner-import-failed 与安装提示的 RuntimeError。"""
    monkeypatch.setitem(sys.modules, "torch", None)  # import torch 必失败
    with pytest.raises(RuntimeError, match="cuda-aligner-import-failed") as excinfo:
        _make_engine()
    assert "pip install torch qwen-asr accelerate" in str(excinfo.value)


def test_qwen_asr_import_failure_raises_import_failed(monkeypatch):
    """qwen_asr 导入失败：同样抛 cuda-aligner-import-failed。"""
    monkeypatch.setitem(sys.modules, "qwen_asr", None)
    with pytest.raises(RuntimeError, match="cuda-aligner-import-failed"):
        _make_engine()


# ---- 2c. 正常构造：from_pretrained 参数透传


def test_from_pretrained_kwargs_passthrough(fake_cuda_env):
    _make_engine(dtype=" BFloat16 ", device="cuda:1", model="/local/aligner")
    assert _FakeQwen3ForcedAligner.last_pretrained == {
        "model": "/local/aligner",
        "dtype": "TORCH_BFLOAT16",   # 规范化后的名字映射到 torch dtype 对象
        "device_map": "cuda:1",
    }


def test_dtype_float16_mapped(fake_cuda_env):
    _make_engine(dtype="float16")
    assert _FakeQwen3ForcedAligner.last_pretrained["dtype"] == "TORCH_FLOAT16"


def test_torch_missing_dtype_attr_raises_invalid_config(monkeypatch):
    """torch 缺指定 dtype 属性（异常环境）也要在构造期报 invalid-config，
    不能带着 None dtype 拖到 from_pretrained。"""
    _FakeQwen3ForcedAligner.instances = []   # 本测不用 fixture，先重置调用记录
    fake_torch = types.ModuleType("torch")
    fake_torch.float16 = "TORCH_FLOAT16"
    # 刻意不设 bfloat16 属性
    fake_torch.cuda = SimpleNamespace(
        is_available=lambda: True, empty_cache=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    qwen_asr_pkg = types.ModuleType("qwen_asr")
    qwen_asr_pkg.Qwen3ForcedAligner = _FakeQwen3ForcedAligner
    monkeypatch.setitem(sys.modules, "qwen_asr", qwen_asr_pkg)

    with pytest.raises(RuntimeError, match="cuda-aligner-invalid-config"):
        _make_engine(dtype="bfloat16")
    assert _FakeQwen3ForcedAligner.instances == []


# ---- 2d. 推理：bs=1 契约、offset、标点还原、fail-fast


def test_align_fixed_bs1_contract(fake_cuda_env):
    """固定单段 bs=1：audio/text/language 都必须是单元素列表，
    audio 元素为 (float32 numpy, 16000)。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[SimpleNamespace(text="过来", start_time=0.0, end_time=0.5)]]
    audio = np.zeros(32000, dtype=np.float64)  # 故意给 float64；2.0s 覆盖 0.5s 假时间戳
    res = engine.align(audio, "过来", language="chinese")

    call = aligner.align_calls[0]
    assert len(call["audio"]) == 1, "必须固定按 bs=1 单段调用"
    segment_audio, sample_rate = call["audio"][0]
    assert isinstance(segment_audio, np.ndarray) and segment_audio.dtype == np.float32
    assert sample_rate == 16000
    assert call["text"] == ["过来"]
    assert call["language"] == ["Chinese"]
    assert [it.text for it in res.items] == ["过来"]


def test_align_empty_batch_res_returns_empty(fake_cuda_env):
    """底层返回空批：返回空结果，绝不造假时间戳。"""
    engine = _make_engine()
    _aligner().raw_batch = []
    res = engine.align(np.zeros(1600, dtype=np.float32), "过来")
    assert res.items == []


def test_align_empty_segment_items_returns_empty(fake_cuda_env):
    """底层返回批但首段 items 为空：同样返回空结果。"""
    engine = _make_engine()
    _aligner().raw_batch = [[]]
    res = engine.align(np.zeros(1600, dtype=np.float32), "过来")
    assert res.items == []


@pytest.mark.parametrize("text", ["", "   "])
def test_align_empty_text_early_return_without_bottom_call(fake_cuda_env, text):
    """空文本（含纯空白）早退返回空结果，不调底层 aligner。"""
    engine = _make_engine()
    res = engine.align(np.zeros(1600, dtype=np.float32), text)
    assert res.items == []
    assert aligner_calls_empty()


def aligner_calls_empty():
    return _FakeQwen3ForcedAligner.instances[0].align_calls == []


def test_align_reconciles_punctuation(fake_cuda_env):
    """标点还原：join 还原原文，标点挂前字 end_time。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=0.6, end_time=1.0),
    ]]
    # 32000 采样 = 2.0s，覆盖 1.0s 内的假时间戳（分段时长裁剪不影响合法值）
    res = engine.align(np.zeros(32000, dtype=np.float32), "过来，宝贝。")
    assert [(it.text, it.start_time, it.end_time) for it in res.items] == [
        ("过来", 0.0, 0.5),
        ("，", 0.5, 0.5),
        ("宝贝", 0.6, 1.0),
        ("。", 1.0, 1.0),
    ]
    assert "".join(it.text for it in res.items) == "过来，宝贝。"


def test_align_offset_sec_added(fake_cuda_env):
    """offset_sec 应叠加到全部 item 的时间戳（含还原出的标点间隙项）。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=0.6, end_time=1.0),
    ]]
    res = engine.align(
        np.zeros(32000, dtype=np.float32), "过来，宝贝。", offset_sec=30.0,
    )
    assert [(it.text, it.start_time, it.end_time) for it in res.items] == [
        ("过来", 30.0, 30.5),
        ("，", 30.5, 30.5),
        ("宝贝", 30.6, 31.0),
        ("。", 31.0, 31.0),
    ]


def test_align_missing_kept_char_failfast(fake_cuda_env):
    """对齐器漏掉正文（"好"）：间隙含保留字符必须 fail-fast，
    绝不能把正文字符打上零时长时间戳。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="你", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="界", start_time=1.5, end_time=2.0),
    ]]
    with pytest.raises(RuntimeError, match="对齐器漏掉原文中的正文字符") as excinfo:
        engine.align(np.zeros(32000, dtype=np.float32), "你好，世界")
    assert "gap_text='好，世'" in str(excinfo.value)


def test_cleanup_clears_aligner_and_torch_cache(fake_cuda_env):
    engine = _make_engine()
    assert _FakeQwen3ForcedAligner.instances
    engine.cleanup()
    assert engine._aligner is None
    assert fake_cuda_env["empty_cache_calls"] == 1


def test_cleanup_without_cuda_available_skips_empty_cache(fake_cuda_env):
    """cuda 不可用时 cleanup 只置空引用，不触发 empty_cache。"""
    engine = _make_engine()
    fake_cuda_env["cuda_available"] = False
    engine.cleanup()
    assert engine._aligner is None
    assert fake_cuda_env["empty_cache_calls"] == 0


def test_cleanup_without_torch_in_sys_modules(monkeypatch):
    """torch 不在 sys.modules 时 cleanup 仅置空引用，不导入也不炸。"""
    engine = object.__new__(CUDAForceAligner)   # 绕过 __init__（无需 torch）
    engine._aligner = SimpleNamespace()
    engine.cleanup()
    assert engine._aligner is None


# ═════════════════════════════════════ 3. 共享模块契约（两真实消费者同源）


def test_mlx_engine_reconcile_is_shared_implementation():
    """force_aligner_mlx.align_engine 再导出的 reconcile_aligned_items
    必须就是 aligner_reconcile 的同一实现（抽离原样、无副本）。"""
    assert mlx_reconcile is aligner_reconcile.reconcile_aligned_items


def test_cuda_engine_uses_shared_reconcile():
    """CUDA 引擎用的 ForcedAlignItem / ForcedAlignResult 也来自共享模块。"""
    from core.server.engines.force_aligner_cuda import align_engine as cuda_mod
    assert cuda_mod.ForcedAlignItem is aligner_reconcile.ForcedAlignItem
    assert cuda_mod.ForcedAlignResult is aligner_reconcile.ForcedAlignResult


def test_shared_reconcile_failfast_contract():
    """共享模块自身保留严格 fail-fast：无法定位 token 上抛不静默。"""
    with pytest.raises(RuntimeError, match="对齐 token 无法在原文中定位"):
        aligner_reconcile.reconcile_aligned_items(
            "你好世界",
            [ForcedAlignItem(text="不存在", start_time=0.1, end_time=0.2)],
        )


# ═══════════ clamp_aligned_items：段级时间戳裁剪（纯标准库，跨平台可单测）


def test_clamp_negative_start_clamped_to_zero():
    """负 start 裁到 0.0，end 保留原值。"""
    out = clamp_aligned_items(
        [ForcedAlignItem(text="测", start_time=-0.5, end_time=0.3)], max_duration=1.0,
    )
    assert (out[0].start_time, out[0].end_time) == (0.0, 0.3)


def test_clamp_end_beyond_limit_trimmed():
    """end 超出分段时长裁到上限，start 保留原值。"""
    out = clamp_aligned_items(
        [ForcedAlignItem(text="测", start_time=0.2, end_time=5.0)], max_duration=1.0,
    )
    assert (out[0].start_time, out[0].end_time) == (0.2, 1.0)


def test_clamp_end_before_start_becomes_zero_length():
    """end < start 时 end 被抬到 start（零时长项），不产生倒序时间戳。"""
    out = clamp_aligned_items(
        [ForcedAlignItem(text="测", start_time=0.8, end_time=0.2)], max_duration=1.0,
    )
    assert (out[0].start_time, out[0].end_time) == (0.8, 0.8)


def test_clamp_in_range_items_pass_through_exactly():
    """全部落在 [0, max_duration] 且 start <= end 的项零误差原样保留。"""
    items = [
        ForcedAlignItem(text="测", start_time=0.0, end_time=0.5),
        ForcedAlignItem(text="试", start_time=0.5, end_time=1.0),
    ]
    out = clamp_aligned_items(items, max_duration=1.0)
    assert [(it.text, it.start_time, it.end_time) for it in out] == [
        ("测", 0.0, 0.5),
        ("试", 0.5, 1.0),
    ]


def test_clamp_empty_items_returns_empty():
    assert clamp_aligned_items([], max_duration=1.0) == []


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True, "1.0"])
def test_clamp_invalid_max_duration_failfast(bad):
    """非法 max_duration（负数/NaN/inf/bool/字符串）一律立即抛 ValueError。"""
    with pytest.raises(ValueError):
        clamp_aligned_items(
            [ForcedAlignItem(text="测", start_time=0.0, end_time=0.1)],
            max_duration=bad,
        )


# ═══════════ CUDAForceAligner.align：越界时间戳裁剪端到端


def test_align_far_beyond_segment_clamped_into_segment_window(fake_cuda_env):
    """底层吐出远超分段时长的时间戳（51.0s/52.0s vs 1.0s 音频）且带末尾
    标点：全部 token 与标点严格裁进 [offset_sec, offset_sec + seg_duration]，
    join 保持原文。复现真实压测中 3636.096s > 3600s 越界与跨段交错缺陷。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="过来", start_time=51.0, end_time=51.5),
        SimpleNamespace(text="宝贝", start_time=51.6, end_time=52.0),
    ]]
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


def test_align_mixed_normal_and_overflow_timestamps(fake_cuda_env):
    """正常 token 零误差保留、越界 token 裁到段尾：同一分段内两种情形并存。"""
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=51.0, end_time=52.0),
    ]]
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


# ═════════════════════════════════════ 4. EngineFactory 后端分流


def test_factory_cuda_backend_returns_cuda_aligner(monkeypatch, fake_cuda_env):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "cuda")
    engine = EngineFactory.create_align_engine()
    assert type(engine).__name__ == "CUDAForceAligner"
    # ForceAlignerCUDAArgs 原样展开进 CUDAAlignerConfig
    assert engine.config.model == ForceAlignerCUDAArgs.model
    assert engine.config.dtype == ForceAlignerCUDAArgs.dtype
    assert engine.config.device == ForceAlignerCUDAArgs.device


def test_factory_backend_case_insensitive(monkeypatch, fake_cuda_env):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "CUDA")
    engine = EngineFactory.create_align_engine()
    assert type(engine).__name__ == "CUDAForceAligner"


def test_factory_invalid_backend_raises(monkeypatch):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "onnx")
    with pytest.raises(ValueError, match="仅支持 gguf / mlx / cuda"):
        EngineFactory.create_align_engine()


# ══════════════════════════ 5. 与 TaskPipeline.process_segments_batch 联调


class _FakeStream:
    def __init__(self, text):
        self.result = SimpleNamespace(text=text, tokens=[], timestamps=[])

    def accept_waveform(self, sample_rate, audio):
        pass


class _FakeRecognizer:
    """[ASR, PUNC] 能力（无 TIMESTAMPS）：file 任务触发外挂对齐分支。"""

    capabilities = [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    def __init__(self, texts):
        self._texts = list(texts)

    def create_stream(self):
        # 按创建顺序弹出对应文本（batch 路径按 pending 顺序逐个建流）
        return _FakeStream(self._texts.pop(0))

    def decode_streams(self, streams, contexts, languages):
        pass


def _make_task(task_id, samples=32000):
    # 32000 采样 = 2.0s：假时间戳最长 1.5s，必须落在分段音频时长内（越界会被裁剪）
    data = np.zeros(samples, dtype=np.float32).tobytes()
    return Task(
        type="file", data=data, offset=0.0, overlap=0.0, task_id=task_id,
        socket_id="socket-a", is_final=False, time_start=0.0, time_submit=0.0,
        language="chinese", context="", seq_no=0,
    )


def test_pipeline_batch_contract_with_cuda_aligner(monkeypatch, fake_cuda_env):
    """批路径联调：产出 len(tokens) == len(timestamps) 且 "".join(tokens) == 原文。"""
    text = "过来，宝贝，过来。"
    engine = _make_engine()
    aligner = _aligner()
    aligner.raw_batch = [[
        SimpleNamespace(text="过来", start_time=0.0, end_time=0.5),
        SimpleNamespace(text="宝贝", start_time=0.6, end_time=1.0),
        SimpleNamespace(text="过来", start_time=1.1, end_time=1.5),
    ]]
    monkeypatch.setattr(pipeline_module.Config, "gpu_boost_enabled", False)
    pipeline = pipeline_module.TaskPipeline(
        recognizer=_FakeRecognizer([text, text]), punc_model=None, aligner=engine,
        state=WorkerState(),
    )
    segments = pipeline.process_segments_batch(
        [_make_task("cuda-batch-0"), _make_task("cuda-batch-1")]
    )
    assert len(segments) == 2
    for segment in segments:
        assert len(segment.tokens) == len(segment.timestamps)
        assert "".join(segment.tokens) == text
        assert segment.timestamps == [0.0, 0.5, 0.6, 1.0, 1.1, 1.5]
