# coding: utf-8
"""Paraformer 后处理：BPE 子词合并时合法 0.0 时间戳不得被当作缺失（#118 F3）。

合并 BPE 子词时 bpe_ts or ts 的真值判断会把合法的 0.0 起点丢弃，
首词时间漂移为后一个子词的 0.23。修：一致使用 is None 判缺失。
测试经真实适配器后处理 _post_process_tokens。

桩注入收敛在 paraformer_engine_cls fixture 内（monkeypatch 作用域），
禁止模块顶层改 sys.modules——收集阶段的全局污染会击穿同会话其他用例
（CI 运行 46499250776：空 onnxruntime 桩使 SileroVAD 构造失败）。
"""
import importlib
import sys
import types

import pytest

from core.server import engines

ASR_ENGINE_PACKAGE = "core.server.engines.paraformer_onnx"
ASR_ENGINE_MODULE = f"{ASR_ENGINE_PACKAGE}.asr_engine"


@pytest.fixture()
def paraformer_engine_cls(monkeypatch):
    """sherpa_onnx 缺时注入桩（含 OfflineRecognizer 注解属性），
    并在桩下真实导入被测适配器；fixture 结束随 monkeypatch 恢复。
    已装真依赖则直接导入，不替换。"""
    if "sherpa_onnx" not in sys.modules:
        sherpa_stub = types.ModuleType("sherpa_onnx")
        # ParaformerStream.__init__ 形参注解在类体求值时需要该属性
        sherpa_stub.OfflineRecognizer = type("OfflineRecognizer", (), {})
        monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa_stub)
        # 先登记包和子模块的原值，以便首次导入的缓存也能自动清除。
        for name in (ASR_ENGINE_PACKAGE, ASR_ENGINE_MODULE):
            monkeypatch.setitem(sys.modules, name, None)
            del sys.modules[name]
        monkeypatch.setattr(engines, "paraformer_onnx", None, raising=False)
    return importlib.import_module(ASR_ENGINE_MODULE).ParaformerEngine


def test_zero_second_bpe_start_kept(paraformer_engine_cls):
    tokens, timestamps = paraformer_engine_cls._post_process_tokens(
        ["hel@@", "lo"], [0.0, 0.23],
    )
    assert tokens == ["hello"]
    assert timestamps == [0.0]


def test_nonzero_bpe_start_unchanged(paraformer_engine_cls):
    # 非零起点对照：修复前后保持一致
    tokens, timestamps = paraformer_engine_cls._post_process_tokens(
        ["hel@@", "lo"], [0.08, 0.23],
    )
    assert tokens == ["hello"]
    assert timestamps == [0.08]


def test_length_mismatch_fails_fast_instead_of_truncating(paraformer_engine_cls):
    # tokens 与 timestamps 不等长时必须立刻抛错，不得静默截掉尾词
    with pytest.raises(RuntimeError, match="PARAFORMER_TIMESTAMP_MISMATCH.*tokens=2"):
        paraformer_engine_cls._post_process_tokens(["你", "好"], [0.1])


def test_empty_timestamps_fails_fast_for_no_ts_header_model(paraformer_engine_cls):
    # 无时间戳头的模型导出（timestamps=[]）也不得返回截断结果，须立刻报错
    with pytest.raises(RuntimeError, match="PARAFORMER_TIMESTAMP_MISMATCH.*timestamps=0"):
        paraformer_engine_cls._post_process_tokens(["你", "好"], [])
