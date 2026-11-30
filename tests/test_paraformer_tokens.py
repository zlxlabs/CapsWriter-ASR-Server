# coding: utf-8
"""Paraformer 后处理：BPE 子词合并时合法 0.0 时间戳不得被当作缺失（#118 F3）。

合并 BPE 子词时 bpe_ts or ts 的真值判断会把合法的 0.0 起点丢弃，
首词时间漂移为后一个子词的 0.23。修：一致使用 is None 判缺失。
测试经真实适配器后处理 _post_process_tokens。
"""
import sys
import types

# CI 只装 requirements-dev.txt，不含模型原生依赖 sherpa_onnx；
# 被测 _post_process_tokens 不触碰 sherpa-onnx 会话，注入桩模块绕开顶层导入。
if "sherpa_onnx" not in sys.modules:
    sherpa_stub = types.ModuleType("sherpa_onnx")
    sherpa_stub.OfflineRecognizer = type("OfflineRecognizer", (), {})
    sys.modules["sherpa_onnx"] = sherpa_stub

from core.server.engines.paraformer_onnx.asr_engine import ParaformerEngine


def test_zero_second_bpe_start_kept():
    tokens, timestamps = ParaformerEngine._post_process_tokens(
        ["hel@@", "lo"], [0.0, 0.23],
    )
    assert tokens == ["hello"]
    assert timestamps == [0.0]


def test_nonzero_bpe_start_unchanged():
    # 非零起点对照：修复前后保持一致
    tokens, timestamps = ParaformerEngine._post_process_tokens(
        ["hel@@", "lo"], [0.08, 0.23],
    )
    assert tokens == ["hello"]
    assert timestamps == [0.08]
