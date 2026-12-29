"""实测 GGUF 已知失败跨 worker 进程边界的发布结果，不需要模型文件。"""

import asyncio
import ctypes
import multiprocessing as mp
import queue
from collections import deque
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from config_server import ServerConfig
from core.server.reorder_merger import ReorderMerger
from core.server.schema import SegmentResult, Task
from tests import test_llama_binding as binding_fixture


EOS = 0
TEXT = 1
FAIL_TOKEN = 2
TRANSCRIPT = "你好"


class _NativeContext:
    ptr = None

    def __init__(self, attempts):
        self.attempts = deque(attempts)

    def clear_kv_cache(self):
        pass

    def decode(self, batch):
        attempt = self.attempts.popleft()
        self.tokens = iter({
            "exhaust": [TEXT] * 40 + [EOS],
            "limit": [1, *range(4, 516)],
            "token": [TEXT] * 7 + [FAIL_TOKEN, EOS],
            "prefill": [TEXT, EOS],
            "normal": [TEXT, EOS],
            "silence": [EOS],
        }[attempt])
        return 2 if attempt == "prefill" else 0

    def decode_token(self, token):
        return -3 if token == FAIL_TOKEN else 0


class _NativeBatch:
    def __init__(self, *args):
        self.struct = SimpleNamespace()

    def set_embd(self, embd, **kwargs):
        pass


def _make_engine(patch, native, audio_seen):
    # Load the real Qwen adapter and decoder with a fake native library.
    binding_fixture._mock_gguf_import(patch)
    binding_fixture._mock_library_directory(
        patch, exists=True, present_files=set(binding_fixture._required_library_names()),
    )
    with patch.context() as loader:
        loader.setattr(ctypes, "CDLL", binding_fixture._FakeLibrary)
        loader.setattr("os.chdir", lambda path: None)
        from core.server.engines.llama import llama

    sampling = SimpleNamespace(sample=lambda *args: next(native.tokens))
    embd = np.zeros((1, 2), dtype=np.float32)

    def encode(audio):
        audio_seen.append(audio.copy())
        return embd, 0.0

    def token_bytes(token):
        assert token > 0
        return TRANSCRIPT.encode()

    patch.setattr(llama, "LlamaBatch", _NativeBatch)


    from core.server.engines.qwen_asr_gguf import asr_engine as qwen
    from core.server.engines.qwen_asr_gguf.inference import asr

    model = SimpleNamespace(
        n_embd=2, eos_token=EOS, token_to_id=lambda text: 3,
        tokenize=lambda text: [0], token_to_bytes=token_bytes,
    )
    patch.setattr(asr, "QwenAudioEncoder", lambda **kwargs: SimpleNamespace(encode=encode))
    patch.setattr(llama, "LlamaModel", lambda *a, **k: model)
    patch.setattr(llama, "get_token_embeddings_gguf", lambda *a: np.zeros((4, 2), dtype=np.float32))
    patch.setattr(llama, "LlamaContext", lambda *a, **k: native)
    patch.setattr(llama, "LlamaSampler", lambda **kwargs: sampling)
    return qwen.QwenASREngine(qwen.ASREngineConfig("models", chunk_size=1.0, verbose=False))


def _worker(queue_in, queue_out, attempts):
    from config_server import ServerConfig
    from core.server.engines.interpolate_aligner import InterpolateAligner
    from core.server.state import WorkerState
    from core.server.worker.task_handler import TaskHandler

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ServerConfig, "format_spell", False)
        native = _NativeContext(attempts)
        engine = _make_engine(patch, native, [])
        handler = TaskHandler(queue_in, queue_out, ["socket"], WorkerState())
        handler.set_engine(engine, aligner=InterpolateAligner())
        handler.loop()
        assert not native.attempts, f"未执行的原生解码轮次：{native.attempts}"


def _offline(queue_in, queue_out, wav_path):
    with pytest.MonkeyPatch.context() as patch:
        audio_seen = []
        native = _NativeContext(["normal"])
        engine = _make_engine(patch, native, audio_seen).engine
        audio, _ = sf.read(wav_path, dtype="float32")
        full = engine.asr(audio=audio, context="", language=None, chunk_size_sec=1.0)
        zero = engine.asr(audio=np.zeros(0, dtype=np.float32), context="", language=None, chunk_size_sec=1.0)
        queue_out.put((full.text, zero.text, audio_seen))


def _offline_exhaustion(queue_in, queue_out, count, wav_path):
    with pytest.MonkeyPatch.context() as patch:
        native = _NativeContext(["exhaust"] * count)
        engine = _make_engine(patch, native, []).engine
        audio, _ = sf.read(wav_path, dtype="float32")
        try:
            result = engine.asr(audio=audio, context="", language=None, chunk_size_sec=1.0)
        except RuntimeError as exc:
            queue_out.put(("error", str(exc)))
        else:
            queue_out.put(("text", result.text))
        assert not native.attempts


@contextmanager
def _child(target, *args):
    ctx = mp.get_context("spawn")
    queue_in, queue_out = ctx.Queue(), ctx.Queue()
    child = ctx.Process(target=target, args=(queue_in, queue_out, *args))
    child.start()
    try:
        yield queue_in, queue_out
        queue_in.put(None)
        child.join(timeout=10)
        assert child.exitcode == 0
        # 子进程正常退出后，单一生产者的 feeder 已刷完；不是靠 sleep 猜队列为空。
        with pytest.raises(queue.Empty):
            queue_out.get_nowait()
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        queue_in.close()
        queue_out.close()
        child.close()


def _task(task_id, kind, *, final=True, samples=16000, offset=0.0):
    return Task(
        kind, np.zeros(samples, dtype=np.float32).tobytes(), offset, 0.0,
        task_id, "socket", final, 0.0, 0.0,
    )


def _merge_final(segment):
    """经真实父进程 ReorderMerger 合并单段 final，验证既有最终 Result 契约。"""
    merger = ReorderMerger()
    try:
        (final,) = asyncio.run(merger.ingest(segment))
    finally:
        merger.close()
    return final


@pytest.mark.parametrize(
    "kind,attempt,count,message",
    [
        ("mic", "prefill", 1, "Qwen3 GGUF 预填充失败：返回码 2"),
        ("mic", "token", 1, "Qwen3 GGUF 逐词元解码失败：返回码 -3"),
        ("mic", "exhaust", 4, "Qwen3 GGUF 熔断：4 轮解码均失败"),
        ("mic", "limit", 4, "Qwen3 GGUF 熔断：4 轮解码均失败（生成达到 512 token 上限"),
        ("file", "exhaust", 4, "Qwen3 GGUF 熔断：4 轮解码均失败"),
    ],
    ids=["qwen-prefill", "qwen-token", "qwen-exhaust", "qwen-limit", "qwen-file-late-eof"],
)
def test_known_failure_is_not_published_as_final(kind, attempt, count, message, monkeypatch):
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    late_eof = kind == "file"
    attempts = [attempt] * count
    if attempt == "exhaust":
        attempts.append("exhaust")  # 第二个任务单次熔断后成功
    attempts += ["normal", "silence"]

    with _child(_worker, attempts) as (queue_in, queue_out):
        queue_in.put(_task("bad", kind, final=not late_eof, offset=1.0 if late_eof else 0.0))
        error = queue_out.get(timeout=10)
        # 卡 3：worker 回传无状态单段 SegmentResult，不再产出全量正文
        assert isinstance(error, SegmentResult)
        assert (error.task_id, error.socket_id, error.type, error.owner_kind) == (
            "bad", "socket", kind, "ws",
        )
        assert error.error_code == "inference_failed", error
        assert error.is_final is False
        assert f"RuntimeError: {message}" in error.error_message
        assert (error.raw_text, error.tokens, error.timestamps) == ("", [], [])

        if late_eof:
            # 在父端实际收到失败后才入队 EOF；后续正常任务的结果标记 EOF 已被消费。
            assert "offset=1.000s" in error.error_message
            queue_in.put(_task("bad", kind, samples=0, offset=2.0))
        queue_in.put(_task("good", kind))
        good_segment = queue_out.get(timeout=10)
        assert isinstance(good_segment, SegmentResult)
        assert good_segment.task_id == "good", good_segment
        assert good_segment.is_final is True and not good_segment.error_code
        # good/silent 经真实 ReorderMerger 合并验证最终 Result 既有契约不回退
        good = _merge_final(good_segment)
        assert good.is_final is True and not good.error_code
        assert good.text == good.text_accu == "".join(good.tokens) == TRANSCRIPT
        assert len(good.timestamps) == len(good.tokens) > 0

        queue_in.put(_task("silent", kind))
        silent_segment = queue_out.get(timeout=10)
        assert silent_segment.task_id == "silent"
        assert silent_segment.is_final is True and not silent_segment.error_code
        silent = _merge_final(silent_segment)
        assert silent.is_final is True and not silent.error_code
        assert (silent.text, silent.text_accu, silent.tokens, silent.timestamps) == ("", "", [], [])


@pytest.fixture
def non_silent_wav(tmp_path):
    # 每个样本均非零，以区分真实读取和末尾补零。
    pcm = np.arange(1, 16001, dtype=np.int16)
    path = tmp_path / "second.wav"
    sf.write(path, pcm, 16000, subtype="PCM_16")
    return path, pcm


def test_qwen_asr_consumes_full_ndarray(non_silent_wav):
    path, pcm = non_silent_wav
    with _child(_offline, str(path)) as (_, queue_out):
        full_text, zero_text, received = queue_out.get(timeout=10)
        assert full_text == TRANSCRIPT
        assert zero_text == ""
        assert len(received) == 1
        (samples,) = received
        assert samples.shape == (16000,)
        np.testing.assert_array_equal(samples, pcm.astype(np.float32) / 32768)


def test_offline_transcribe_cannot_return_aborted_text(non_silent_wav):
    path, _ = non_silent_wav
    count = 4
    with _child(_offline_exhaustion, count, str(path)) as (_, queue_out):
        status, payload = queue_out.get(timeout=10)
        assert status == "error", payload
        assert f"{count} 轮解码均失败" in payload
