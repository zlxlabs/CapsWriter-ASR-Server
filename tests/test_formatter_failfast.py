# coding: utf-8
"""标点 / ITN 失败必须上抛，任务以 inference_failed 结束，不以成功结果交付。

卡 3 之后职责拆分：worker 只做无状态单段推理（回传 SegmentResult，不做任何
最终格式化）；标点、ITN、token 回写与文件契约校验全部在父进程 ReorderMerger
的有界执行器（max_workers=1）上收尾。因此：
  * worker 内推理/对齐失败 → 带 error_code 的错误 SegmentResult（真实 spawn
    子进程验证，test_aligner_failfast 复用同一助手）；
  * 标点/ITN/收尾失败 → 父进程 ReorderMerger 封口任务，发布唯一错误 Result。
"""
import multiprocessing
import sys
from queue import Empty, Queue
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from config_server import ServerConfig
from core.server.engines.base import EngineCapabilities
from core.server.reorder_merger import ReorderMerger
from core.server.schema import SegmentResult, Task
from core.server.state import WorkerState
from core.server.worker.task_handler import TaskHandler


def _audio(samples=1600):
    return np.zeros(samples, dtype=np.float32).tobytes()


def _task(task_id="punct-fail", *, samples=1600):
    return Task(
        "file",
        _audio(samples),
        0.0,
        0.0,
        task_id,
        "socket",
        True,
        0.0,
        0.0,
        language="chinese",
        owner_kind="ws",
    )


def _final_segment(task_id="punct-fail", *, text="明天见", task_type="file", **kwargs):
    return SegmentResult(
        task_id=task_id,
        socket_id="socket",
        type=task_type,
        seq_no=kwargs.pop("seq_no", 0),
        offset=0.0,
        duration_delta=1.0,
        raw_text=text,
        tokens=list(kwargs.pop("tokens", text)),
        timestamps=list(kwargs.pop("timestamps", [0.1 + i * 0.1 for i in range(len(text))])),
        is_final=True,
        owner_kind="ws",
        **kwargs,
    )


class _Recognizer:
    def __init__(self, text, tokens, timestamps):
        self.text = text
        self.tokens = list(tokens)
        self.timestamps = list(timestamps)
        self.capabilities = [EngineCapabilities.ASR, EngineCapabilities.TIMESTAMPS]

    def create_stream(self):
        return _Stream(self)

    def decode_stream(self, stream, **kwargs):
        return None


class _Stream:
    def __init__(self, recognizer):
        self.result = SimpleNamespace(
            text=recognizer.text,
            tokens=list(recognizer.tokens),
            timestamps=list(recognizer.timestamps),
        )

    def accept_waveform(self, sample_rate, samples):
        self.sample_rate = sample_rate
        self.samples = samples


def _emit_final(queue_out, task, setup, args):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ServerConfig, "format_num", False)
        patch.setattr(ServerConfig, "format_spell", False)
        patch.setattr(ServerConfig, "gpu_boost_enabled", False)
        calls = []
        handler = TaskHandler(Queue(), queue_out, [task.socket_id], WorkerState())
        handler.set_engine(*setup(patch, calls, *args))
        handler.handle_audio_task(task)
        queue_out.put(calls)


def _run_final_in_worker(task, setup, *args):
    """真实 spawn 子进程执行 handle_audio_task，验证跨队列 SegmentResult 与调用序。"""
    ctx = multiprocessing.get_context("spawn")
    outgoing = ctx.Queue()
    worker = ctx.Process(target=_emit_final, args=(outgoing, task, setup, args))
    worker.start()
    try:
        segment = outgoing.get(timeout=15)
        calls = outgoing.get(timeout=15)
        worker.join(timeout=15)
        assert worker.exitcode == 0
        with pytest.raises(Empty):
            outgoing.get_nowait()
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join()
        outgoing.close()
    assert isinstance(segment, SegmentResult)
    assert (segment.task_id, segment.owner_kind, segment.socket_id, segment.type) == (
        task.task_id, task.owner_kind, task.socket_id, task.type,
    )
    return segment, calls


def _punc_setup(patch, calls, mode):
    from core.server.engines.ct_transformer.punc_engine import CTTransformerPuncEngine

    def fail(text):
        calls.append(text)
        raise RuntimeError("sherpa 标点推理失败")

    sherpa = ModuleType("sherpa_onnx")
    sherpa.OfflinePunctuationConfig = SimpleNamespace
    sherpa.OfflinePunctuationModelConfig = SimpleNamespace
    sherpa.OfflinePunctuation = lambda config: SimpleNamespace(add_punctuation=fail)
    patch.setitem(sys.modules, "sherpa_onnx", sherpa)
    punc = None if mode == "absent" else CTTransformerPuncEngine("test.onnx")
    if mode == "empty":
        assert punc.punctuate("") == ""
        recognizer = _Recognizer("", [], [])
    else:
        if mode == "unloaded":
            punc.cleanup()
        recognizer = _Recognizer("明天见", ["明", "天", "见"], [0.1, 0.2, 0.3])
    return recognizer, punc


def test_worker_publishes_unformatted_segment_without_punctuation():
    """worker 只回传单段增量：final 段也是未格式化的 raw_text + 本段 token。"""
    segment, calls = _run_final_in_worker(_task(), _punc_setup, "absent")
    assert calls == []
    assert segment.is_final is True
    assert not segment.error_code
    # worker 不做最终格式化：正文保留引擎原文，token 是本段自身的
    assert segment.raw_text == "明天见"
    assert segment.tokens == ["明", "天", "见"]
    assert segment.timestamps == [0.1, 0.2, 0.3]
    assert segment.duration_delta > 0


async def _ingest_one(segment, *, punc=None):
    merger = ReorderMerger(punc)
    try:
        return await merger.ingest(segment)
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_punctuation_failure_fails_task_with_inference_failed(monkeypatch):
    calls = []
    with pytest.MonkeyPatch.context() as patch:
        sherpa = ModuleType("sherpa_onnx")
        sherpa.OfflinePunctuationConfig = SimpleNamespace
        sherpa.OfflinePunctuationModelConfig = SimpleNamespace

        def fail(text):
            calls.append(text)
            raise RuntimeError("sherpa 标点推理失败")

        sherpa.OfflinePunctuation = lambda config: SimpleNamespace(add_punctuation=fail)
        patch.setitem(sys.modules, "sherpa_onnx", sherpa)
        from core.server.engines.ct_transformer.punc_engine import CTTransformerPuncEngine

        punc = CTTransformerPuncEngine("test.onnx")
        results = await _ingest_one(punc=punc, segment=_final_segment())

    assert calls == ["明天见"]
    assert len(results) == 1
    error = results[0]
    assert error.error_code == "inference_failed"
    assert "sherpa 标点推理失败" in error.error_message
    assert error.is_final is False
    assert error.text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, text", [("empty", ""), ("absent", "明天见"), ("unloaded", "明天见")])
async def test_punctuation_not_applicable_preserves_text(mode, text, monkeypatch):
    calls = []
    monkeypatch.setattr(ServerConfig, "format_num", False)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    with pytest.MonkeyPatch.context() as patch:
        punc = _punc_setup(patch, calls, mode)[1]
    results = await _ingest_one(
        punc=punc,
        segment=_final_segment(
            text=text,
            tokens=list(text),
            timestamps=[0.1 + i * 0.1 for i in range(len(text))],
        ),
    )
    assert calls == []
    assert len(results) == 1
    final = results[0]
    assert not final.error_code
    assert final.is_final is True
    assert final.text == final.text_accu == text


@pytest.mark.asyncio
async def test_itn_failure_fails_task_with_inference_failed(monkeypatch):
    def boom(text):
        raise RuntimeError("synthetic ITN failure")

    monkeypatch.setattr(ServerConfig, "format_num", True)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    monkeypatch.setattr(
        "core.server.formatter.text_formatter.chinese_to_num", boom
    )
    results = await _ingest_one(punc=None, segment=_final_segment())
    assert len(results) == 1
    error = results[0]
    assert error.error_code == "inference_failed"
    assert "synthetic ITN failure" in error.error_message
    assert error.is_final is False
    assert error.text == ""


@pytest.mark.asyncio
async def test_final_sync_mismatch_fails_file_task_without_successful_final(monkeypatch):
    """文件契约失败（token 拼接 != text_accu）封口任务，绝不发布成功 final。"""
    monkeypatch.setattr(ServerConfig, "format_num", False)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    from core.server import reorder_merger as reorder_merger_module

    monkeypatch.setattr(
        reorder_merger_module,
        "sync_tokens_from_text",
        lambda tokens, timestamps, text: (["错"], [0.1]),
    )
    merger = ReorderMerger(None)
    try:
        results = await merger.ingest(_final_segment())
        assert len(results) == 1
        error = results[0]
        assert error.error_code == "inference_failed"
        assert "text_accu" in error.error_message
        assert error.is_final is False
        # 封口后迟到段全部丢弃
        assert await merger.ingest(_final_segment(seq_no=1)) == []
    finally:
        merger.close()
