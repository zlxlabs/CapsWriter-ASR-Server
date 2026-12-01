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
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest
import srt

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


def test_srt_clamps_reversed_and_submillisecond_cues_without_dropping_text(sensevoice_modules):
    exporters = importlib.import_module(f"{SENSEVOICE_PACKAGE}.inference.exporters")
    tokens = [("甲", 16.19), ("。", 16.22), ("后句", 16.06), ("续", 17.2)]
    result = _chunk_result(sensevoice_modules, tokens)
    cues = list(srt.parse(exporters.results_to_srt(result.results)))
    assert [cue.content for cue in cues] == ["甲", "后句续"]
    assert [(cue.start, cue.end) for cue in cues] == [
        (timedelta(milliseconds=16190), timedelta(milliseconds=16220)),
        (timedelta(milliseconds=16220), timedelta(milliseconds=17700)),
    ]

    result = _chunk_result(sensevoice_modules, [("先。", 1.2348), ("再", 1.2349), ("续", 2.6789)])
    cues = list(srt.parse(exporters.results_to_srt(result.results)))
    assert [cue.content for cue in cues] == ["先", "再续"]
    assert [(cue.start, cue.end) for cue in cues] == [
        (timedelta(milliseconds=1234), timedelta(milliseconds=1235)),
        (timedelta(milliseconds=1235), timedelta(milliseconds=3178)),
    ]


def test_overlap_token_survives_exactly_once_with_time(sensevoice_modules):
    # 6 秒音频产生 101 帧 -> 两片，第二片 offset = 3.0s。
    engine = _engine(sensevoice_modules)
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    hits = [r for r in result.results if r.text == "确认"]
    assert len(hits) == 1  # 两侧各自识别一次，合并后恰保留一份
    assert hits[0].start == 3.0
    assert result.text == "开始确认结束后续"


def test_single_chunk_result_passes_through_unchanged(sensevoice_modules):
    # 5.99 秒音频产生 100 帧 -> 只有一片，合并路径原样返回。
    engine = _engine(sensevoice_modules)
    result = engine.recognize(
        np.zeros(95840, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    assert result.text == "开始确认结束"
    assert [r.start for r in result.results] == [0.0, 3.0, 5.0]


@pytest.mark.parametrize("seconds", [41, 50, 80], ids=["short-tail", "two-chunks", "three-chunks"])
def test_recognize_keeps_sentences_after_the_actual_overlap(sensevoice_modules, seconds):
    engine = _engine(sensevoice_modules)
    calls = []

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        calls.append(offset_sec)
        if len(calls) == 1:
            tokens = [("前片", 32.0), ("会", 38.25)]
        elif len(calls) == 2:
            tokens = [("后片重叠窗外整句", 40.2), ("会", 40.5)]
            if seconds == 80:
                tokens.append(("尾", 74.1))
        else:
            tokens = [("末片重叠窗外整句", 75.2), ("尾", 75.4)]
        return _chunk_result(sensevoice_modules, tokens)

    engine._recognize_lfr = recognize_chunk
    result = engine.recognize(np.zeros(seconds * 16_000, dtype=np.float32))

    assert calls == pytest.approx([0.0, 34.98, 69.96] if seconds == 80 else [0.0, 34.98])
    kept = [(r.text, r.start) for r in result.results]
    assert ("后片重叠窗外整句", 40.2) in kept, "Second chunk lost a sentence outside overlap"
    if seconds == 80:
        assert ("末片重叠窗外整句", 75.2) in kept, "Third chunk lost a sentence outside overlap"
    assert result.text == "".join(r.text for r in result.results)


@pytest.mark.parametrize("left, right, expected", [
    (
        [("开始", 0.0), ("请确认", 3.0), ("结束", 4.5)],
        [("请", 3.0), ("确", 3.06), ("认", 3.12), ("后续", 4.5)],
        [("开始", 0.0), ("请确认", 3.0), ("结束", 4.5), ("后续", 4.5)],
    ),
    (
        [("开始", 0.0), ("请", 3.0), ("确", 3.06), ("认", 3.12), ("结束", 5.0)],
        [("请确认", 3.0), ("后续", 6.0)],
        [("开始", 0.0), ("请", 3.0), ("确", 3.06), ("认", 3.12), ("结束", 5.0), ("后续", 6.0)],
    ),
    (
        [("开始", 0.0), ("请确认", 3.0), ("结束", 6.0)],
        [("请", 3.0), ("确", 3.06), ("认", 3.12), ("后续", 6.0)],
        [("开始", 0.0), ("请确认", 3.0), ("结束", 6.0), ("后续", 6.0)],
    ),
    (
        [("开始请", 0.0), ("确认结束", 2.94)],
        [("请确", 3.0), ("认后", 3.12), ("续", 6.0)],
        [("开始请", 0.0), ("确认结束", 2.94), ("请确", 3.0), ("认后", 3.12), ("续", 6.0)],
    ),
], ids=["left-whole", "right-whole", "long-pause", "preserve-outside-window"])
def test_overlap_with_different_token_boundaries_keeps_whole_tokens(
    sensevoice_modules, left, right, expected,
):
    engine = _engine(sensevoice_modules)

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        return _chunk_result(sensevoice_modules, left if offset_sec == 0.0 else right)

    engine._recognize_lfr = recognize_chunk
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    assert result.text == "".join(text for text, _ in expected)
    assert [(r.text, r.start) for r in result.results] == expected


@pytest.mark.parametrize("left, right", [
    ([("好，", 0.0), ("明天", 3.12)], [("天见", 3.0), ("！", 3.24)]),
    ([("好，", 0.0), ("明天再说", 3.24)], [("天", 3.0), ("见", 3.12), ("！", 3.24)]),
    ([("好，", 0.0), ("明天", 3.24)], [("天见", 3.0), ("！", 3.12)]),
], ids=["original-right", "original-left", "review-crossed-starts"])
def test_single_character_overlap_keeps_times_in_order(sensevoice_modules, left, right):
    engine = _engine(sensevoice_modules)

    def recognize_chunk(chunk_lfr, lid, itn, offset_sec, top_k):
        return _chunk_result(sensevoice_modules, left if offset_sec == 0.0 else right)

    engine._recognize_lfr = recognize_chunk
    result = engine.recognize(
        np.zeros(96000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )

    kept = sorted(left + right, key=lambda token: token[1])
    assert result.text == "".join(text for text, _ in kept)
    assert [(r.text, r.start) for r in result.results] == kept
    starts = [r.start for r in result.results]
    assert starts == sorted(starts)
