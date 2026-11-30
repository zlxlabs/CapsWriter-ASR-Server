# coding: utf-8
"""标点 / ITN 失败必须上抛，任务以 inference_failed 结束，不以成功结果交付。"""
import multiprocessing
import sys
from queue import Empty, Queue
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from config_server import ServerConfig
from core.server.engines.base import EngineCapabilities
from core.server.schema import Result, Task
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
    ctx = multiprocessing.get_context("spawn")
    outgoing = ctx.Queue()
    worker = ctx.Process(target=_emit_final, args=(outgoing, task, setup, args))
    worker.start()
    try:
        result = outgoing.get(timeout=15)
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
    assert isinstance(result, Result)
    assert (result.task_id, result.owner_kind, result.socket_id, result.type) == (
        task.task_id, task.owner_kind, task.socket_id, task.type,
    )
    return result, calls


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


def test_punctuation_failure_fails_task_with_inference_failed():
    result, calls = _run_final_in_worker(_task(), _punc_setup, "failure")
    assert calls == ["明天见"]
    assert result.error_code == "inference_failed"
    assert "sherpa 标点推理失败" in result.error_message
    assert result.is_final is False
    assert result.text == ""


@pytest.mark.parametrize("mode, text", [("empty", ""), ("absent", "明天见"), ("unloaded", "明天见")])
def test_punctuation_not_applicable_preserves_text(mode, text):
    result, calls = _run_final_in_worker(_task(f"punc-{mode}"), _punc_setup, mode)
    assert calls == []
    assert not result.error_code
    assert result.is_final is True
    assert result.text == result.text_accu == text


def test_itn_failure_fails_task_with_inference_failed(monkeypatch):
    def boom(text):
        raise RuntimeError("synthetic ITN failure")

    monkeypatch.setattr(ServerConfig, "format_num", True)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    monkeypatch.setattr(ServerConfig, "gpu_boost_enabled", False)
    monkeypatch.setattr(
        "core.server.formatter.text_formatter.chinese_to_num", boom
    )
    handler = TaskHandler(Queue(), Queue(), ["socket"], WorkerState())
    handler.set_engine(
        _Recognizer("明天见", ["明", "天", "见"], [0.1, 0.2, 0.3]),
        punc_model=None,
    )
    handler.handle_audio_task(_task("itn-fail"))
    result = handler.queue_out.get_nowait()
    assert result.error_code == "inference_failed"
    assert result.is_final is False
    assert result.text == ""
