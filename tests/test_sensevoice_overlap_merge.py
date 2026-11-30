# coding: utf-8
"""SenseVoice 分片重叠合并：跨命中中点的 token 不得双侧裁切丢失（#121 D4）。

两侧在重叠区同一时刻识别出同一 token（示例「确认」@3.0s）时，
旧实现左侧保留到命中 token 之前、右侧从命中 token 之后开始，
该 token 在两侧都被丢弃。修：选择并保留一个完整副本及其时间。
测试经真实 recognize() 分片循环与合并逻辑，仅替换声学模型输出。
"""
import importlib
import sys
import types
from types import SimpleNamespace

import numpy as np
import pytest

from core.server import engines

SENSEVOICE_PACKAGE = "core.server.engines.sensevoice_onnx"


@pytest.fixture()
def sensevoice_modules(monkeypatch):
    for dependency in ("onnxruntime", "sentencepiece"):
        if dependency not in sys.modules:
            monkeypatch.setitem(sys.modules, dependency, types.ModuleType(dependency))
    for name in tuple(sys.modules):
        if name == SENSEVOICE_PACKAGE or name.startswith(SENSEVOICE_PACKAGE + "."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(engines, "sensevoice_onnx", None, raising=False)
    try:
        yield importlib.import_module(f"{SENSEVOICE_PACKAGE}.inference.engine")
    finally:
        # 先清掉桩下导入的整棵子树，再由 monkeypatch 恢复之前的缓存及父包属性。
        for name in tuple(sys.modules):
            if name == SENSEVOICE_PACKAGE or name.startswith(SENSEVOICE_PACKAGE + "."):
                del sys.modules[name]

# chunk_size=6s -> 100 LFR 帧/片；overlap=3s -> 50 帧；stride=50 帧（3.0s）
CHUNK_SIZE, OVERLAP = 6, 3


def _chunk_result(modules, tokens):
    results = [modules.RecognitionResult(text=text, start=start) for text, start in tokens]
    return modules.TranscriptionResult(
        text="".join(r.text for r in results),
        results=results,
        hotwords=[],
        timings=modules.Timings(),
    )


def _engine(modules):
    """绕过 ONNX/分词器加载，使用真实前端和分片逻辑。"""
    engine = modules.SenseVoiceInference.__new__(modules.SenseVoiceInference)
    engine.config = SimpleNamespace(top_k=10)
    engine.frontend = modules.NumPyMelExtractor()

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        if offset_sec < 3.0:
            tokens = [("开始", 0.0), ("确认", 3.0), ("结束", 5.0)]
        else:
            tokens = [("确认", 3.0), ("后续", 6.0)]
        return _chunk_result(modules, tokens)

    engine._recognize_lfr = recognize_chunk
    return engine


def test_overlap_token_survives_exactly_once_with_time(sensevoice_modules):
    # 6 秒音频产生 101 帧 -> 两片，第二片 offset = 3.0s。
    engine = _engine(sensevoice_modules)
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    hits = [r for r in result.results if r.text == "确认"]
    assert len(hits) == 1  # 两侧各自识别一次，合并后恰保留一份
    assert hits[0].start == 3.0
    assert result.text == "开始确认后续"


def test_single_chunk_result_passes_through_unchanged(sensevoice_modules):
    # 5.99 秒音频产生 100 帧 -> 只有一片，合并路径原样返回。
    engine = _engine(sensevoice_modules)
    result = engine.recognize(
        np.zeros(95840, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    assert result.text == "开始确认结束"
    assert [r.start for r in result.results] == [0.0, 3.0, 5.0]


@pytest.mark.parametrize("left, right, expected", [
    (
        [("开始", 0.0), ("请确认", 3.0), ("结束", 5.0)],
        [("请", 3.0), ("确", 3.06), ("认", 3.12), ("后续", 6.0)],
        [("开始", 0.0), ("请确认", 3.0), ("后续", 6.0)],
    ),
    (
        [("开始", 0.0), ("请", 3.0), ("确", 3.06), ("认", 3.12), ("结束", 5.0)],
        [("请确认", 3.0), ("后续", 6.0)],
        [("开始", 0.0), ("请", 3.0), ("确", 3.06), ("认", 3.12), ("后续", 6.0)],
    ),
    (
        [("开始请", 0.0), ("确认结束", 3.0)],
        [("请确", 3.0), ("认后", 3.12), ("续", 6.0)],
        [("开始请", 0.0), ("确认", 3.0), ("后", 3.12), ("续", 6.0)],
    ),
], ids=["left-whole", "right-whole", "no-shared-boundary"])
def test_overlap_with_different_token_boundaries_keeps_one_copy(
    sensevoice_modules, left, right, expected,
):
    engine = _engine(sensevoice_modules)

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        return _chunk_result(sensevoice_modules, left if offset_sec == 0.0 else right)

    engine._recognize_lfr = recognize_chunk
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    assert result.text == "开始请确认后续"
    assert [(r.text, r.start) for r in result.results] == expected


@pytest.mark.parametrize("left, right, suffix_latest", [
    (
        [("好，", 0.0), ("明天", 3.12)],
        [("天见", 3.0), ("！", 3.24)],
        3.24,
    ),
    (
        [("好，", 0.0), ("明天再说", 3.24)],
        [("天", 3.0), ("见", 3.12), ("！", 3.24)],
        3.12,  # 「见」是完整 token，时间不变。
    ),
], ids=["trimmed-right", "trimmed-left"])
def test_single_character_overlap_keeps_times_in_order(
    sensevoice_modules, left, right, suffix_latest,
):
    engine = _engine(sensevoice_modules)

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        return _chunk_result(sensevoice_modules, left if offset_sec == 0.0 else right)

    engine._recognize_lfr = recognize_chunk
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )

    assert result.text == "好，明天见！"
    assert [r.text for r in result.results] == ["好，", "明天", "见", "！"]
    starts = [r.start for r in result.results]
    assert starts[0] == 0.0
    assert starts[1] == 3.12
    assert 3.12 <= starts[2] <= suffix_latest
    assert starts[3] == 3.24
    assert starts == sorted(starts)
