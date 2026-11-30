# coding: utf-8
"""SenseVoice 分片重叠合并：跨命中中点的 token 不得双侧裁切丢失（#121 D4）。

两侧在重叠区同一时刻识别出同一 token（示例「确认」@3.0s）时，
旧实现左侧保留到命中 token 之前、右侧从命中 token 之后开始，
该 token 在两侧都被丢弃。修：选择并保留一个完整副本及其时间。
测试经真实 recognize() 分片循环与合并逻辑，仅替换声学模型输出。
"""
import sys
import types
from types import SimpleNamespace

import numpy as np

# 本环境不装 onnxruntime/sentencepiece：合并逻辑不触碰推理会话，
# 注入空模块绕开顶层依赖，真实导入被测 engine。
sys.modules.setdefault("onnxruntime", types.ModuleType("onnxruntime"))
sys.modules.setdefault("sentencepiece", types.ModuleType("sentencepiece"))

from core.server.engines.sensevoice_onnx.inference.engine import SenseVoiceInference
from core.server.engines.sensevoice_onnx.inference.schema import (
    RecognitionResult,
    Timings,
    TranscriptionResult,
)

# chunk_size=6s -> 100 LFR 帧/片；overlap=3s -> 50 帧；stride=50 帧（3.0s）
CHUNK_SIZE, OVERLAP = 6, 3


class _FakeFrontend:
    """返回固定帧数的假特征：frames 控制分片数量。"""

    def __init__(self, frames):
        self.frames = frames

    def extract(self, audio_data):
        return np.zeros((self.frames, 80), dtype=np.float32)


def _two_chunk_recognize(chunk_lfr, lid, itn, offset_sec, top_k):
    """假声学模型输出：两片在重叠区同一时刻（全局 3.0s）都识别出「确认」。"""
    if offset_sec < 3.0:
        tokens = [("开始", 0.0), ("确认", 3.0), ("结束", 5.0)]
    else:
        tokens = [("确认", 3.0), ("后续", 6.0)]
    results = [RecognitionResult(text=text, start=start) for text, start in tokens]
    return TranscriptionResult(
        text="".join(r.text for r in results),
        results=results,
        hotwords=[],
        timings=Timings(),
    )


def _engine(frames):
    """绕过 ONNX/分词器加载，仅装配 recognize 所需的最小依赖。"""
    engine = SenseVoiceInference.__new__(SenseVoiceInference)
    engine.config = SimpleNamespace(top_k=10)
    engine.frontend = _FakeFrontend(frames)
    engine._recognize_lfr = _two_chunk_recognize
    return engine


def test_overlap_token_survives_exactly_once_with_time():
    # 101 帧 > stride 50 -> 两片，第二片 offset = 50 * 0.06 = 3.0s
    engine = _engine(101)
    result = engine.recognize(
        np.zeros(16000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    hits = [r for r in result.results if r.text == "确认"]
    assert len(hits) == 1  # 两侧各自识别一次，合并后恰保留一份
    assert hits[0].start == 3.0
    assert result.text == "开始确认后续"


def test_single_chunk_result_passes_through_unchanged():
    # 100 帧 == chunk_frames -> 只有一片，合并路径原样返回
    engine = _engine(100)
    result = engine.recognize(
        np.zeros(16000, dtype=np.float32), chunk_size=CHUNK_SIZE, overlap=OVERLAP,
    )
    assert result.text == "开始确认结束"
    assert [r.start for r in result.results] == [0.0, 3.0, 5.0]
