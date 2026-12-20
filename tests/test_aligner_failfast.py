# coding: utf-8
"""对齐器、标点加载与文件时间戳的 fail-fast 契约测试。"""
import asyncio
import sys
import types
from types import SimpleNamespace

import numpy as np
import pytest

from core.server.engines.base import EngineCapabilities
from core.server.engines.factory import EngineFactory
from core.server.reorder_merger import ReorderMerger
from core.server.schema import Task
from core.server.state import WorkerState
from core.server.worker.model_loader import ModelLoader
from core.server.worker import model_loader as model_loader_module
from core.server.worker import pipeline as pipeline_module
from tests.test_formatter_failfast import _run_final_in_worker, _task

def _fake_module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module

def _set_aligner_paths(monkeypatch, tmp_path):
    from core.server.engines.factory import ModelPaths

    aligner_dir = tmp_path / "aligner"
    frontend = aligner_dir / "encoder_frontend.onnx"
    backend = aligner_dir / "encoder_backend.onnx"
    decode = aligner_dir / "llm_decode.gguf"
    monkeypatch.setattr(ModelPaths, "force_aligner_gguf_dir", aligner_dir)
    monkeypatch.setattr(ModelPaths, "force_aligner_gguf_encoder_frontend", frontend)
    monkeypatch.setattr(ModelPaths, "force_aligner_gguf_encoder_backend", backend)
    monkeypatch.setattr(ModelPaths, "force_aligner_gguf_llm_decode", decode)
    return aligner_dir, frontend

def test_create_align_engine_raises_and_keeps_misplaced_model_diagnosis(monkeypatch, tmp_path):
    aligner_dir, frontend = _set_aligner_paths(monkeypatch, tmp_path)
    (tmp_path / frontend.name).write_bytes(b" misplaced ")

    class AlignerConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class QwenForceAligner:
        def __init__(self, config):
            raise FileNotFoundError("对齐模型路径不存在")

    module_name = "core.server.engines.force_aligner_gguf.align_engine"
    monkeypatch.setitem(sys.modules, module_name, _fake_module(
        module_name, AlignerConfig=AlignerConfig, QwenForceAligner=QwenForceAligner
    ))

    with pytest.raises(RuntimeError, match="对齐模型路径不存在") as exc:
        EngineFactory.create_align_engine()
    assert "模型文件似乎错放到了上级目录" in str(exc.value)
    assert str(aligner_dir) in str(exc.value)

def test_create_punc_engine_propagates_constructor_failure(monkeypatch):
    class CTTransformerPuncEngine:
        # 与真实引擎签名对齐：create_punc_engine 会传 num_threads 关键字
        def __init__(self, model_path, num_threads=4):
            raise RuntimeError("标点模型损坏")

    module_name = "core.server.engines.ct_transformer.punc_engine"
    monkeypatch.setitem(sys.modules, module_name, _fake_module(
        module_name, CTTransformerPuncEngine=CTTransformerPuncEngine
    ))

    with pytest.raises(RuntimeError, match="标点模型损坏"):
        EngineFactory.create_punc_engine()
    loader = _model_loader(monkeypatch, [EngineCapabilities.ASR, EngineCapabilities.TIMESTAMPS])
    with pytest.raises(RuntimeError, match="标点模型损坏"):
        loader.load()

class _Recognizer:
    def __init__(self, capabilities):
        self.capabilities = capabilities

def _model_loader(monkeypatch, capabilities):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", _fake_module("sherpa_onnx"))
    monkeypatch.setattr(model_loader_module.Config, "model_type", "test-engine")
    monkeypatch.setattr(model_loader_module.Config, "aligner_idle_timeout", 10)
    recognizer = _Recognizer(capabilities)
    monkeypatch.setattr(
        model_loader_module.EngineFactory,
        "create_asr_engine",
        lambda model_type: recognizer,
    )
    return ModelLoader()

def test_model_loader_preloads_required_aligner_once(monkeypatch):
    loader = _model_loader(monkeypatch, [EngineCapabilities.ASR, EngineCapabilities.PUNC])
    calls = []
    monkeypatch.setattr(
        EngineFactory,
        "create_align_engine",
        lambda: calls.append("load") or SimpleNamespace(
            align=lambda **kwargs: None, cleanup=lambda: None
        ),
    )
    loader.load()

    assert calls == ["load"]
    assert loader.aligner_status == "loaded"

def test_model_loader_propagates_aligner_startup_failure(monkeypatch):
    loader = _model_loader(monkeypatch, [EngineCapabilities.ASR, EngineCapabilities.PUNC])

    def fail():
        raise RuntimeError("对齐器构造失败")

    monkeypatch.setattr(EngineFactory, "create_align_engine", fail)
    with pytest.raises(RuntimeError, match="对齐器构造失败"):
        loader.load()

def test_model_loader_native_timestamps_skip_aligner(monkeypatch):
    loader = _model_loader(
        monkeypatch,
        [EngineCapabilities.ASR, EngineCapabilities.PUNC, EngineCapabilities.TIMESTAMPS],
    )
    assert loader.aligner_status == "not_required"

    def fail():
        raise AssertionError("原生时间戳引擎不应加载外挂对齐器")

    monkeypatch.setattr(EngineFactory, "create_align_engine", fail)
    loader.load()

    assert loader.aligner is None
    assert loader.aligner_status == "native"

class _FakeStream:
    def __init__(self, text):
        self.result = SimpleNamespace(text=text, tokens=[], timestamps=[])

    def accept_waveform(self, sample_rate, samples):
        pass

class _FakeRecognizer:
    def __init__(self, capabilities=None, *, text="测试"):
        self.capabilities = capabilities or [EngineCapabilities.ASR]
        self.text = text

    def create_stream(self):
        self.stream = _FakeStream(self.text)
        return self.stream

    def decode_stream(self, stream, **kwargs):
        pass

def _run_pipeline(monkeypatch, task_type, aligner, capabilities=None):
    monkeypatch.setattr(pipeline_module.Config, "gpu_boost_enabled", False)
    monkeypatch.setattr(pipeline_module.Config, "format_num", False)
    monkeypatch.setattr(pipeline_module.Config, "format_spell", False)

    def decode_audio(task):
        return np.ones(32000, dtype=np.float32), 2.0

    monkeypatch.setattr(pipeline_module, "decode_segment_samples", decode_audio)
    task = Task(
        task_type, b"audio", 0.0, 0.0, f"{task_type}-task", "socket", True, 0.0, 0.0,
        language="chinese",
    )
    pipeline = pipeline_module.TaskPipeline(
        recognizer=_FakeRecognizer(capabilities), aligner=aligner, state=WorkerState()
    )
    segment = pipeline.process_segment(task)
    merger = ReorderMerger()
    return asyncio.run(merger.ingest(segment))[-1]

def test_file_pipeline_rejects_empty_alignment(monkeypatch):
    class Aligner:
        def align(self, **kwargs):
            return SimpleNamespace(items=[])

    with pytest.raises(RuntimeError, match="对齐器未返回时间戳"):
        _run_pipeline(monkeypatch, "file", Aligner())

def test_file_pipeline_never_generates_uniform_timestamps(monkeypatch):
    caps = [EngineCapabilities.ASR, EngineCapabilities.TIMESTAMPS]
    result = _run_pipeline(monkeypatch, "file", None, capabilities=caps)
    assert result.error_code == "inference_failed"
    assert "文件任务没有真实时间戳" in result.error_message

def test_microphone_pipeline_keeps_character_time_fallback(monkeypatch):
    result = _run_pipeline(monkeypatch, "mic", None)

    assert result.tokens == ["测", "试"]
    assert result.timestamps == [0.0, 1.0]

def test_file_pipeline_uses_aligner_timestamps(monkeypatch):
    class Aligner:
        def align(self, **kwargs):
            return SimpleNamespace(items=[
                SimpleNamespace(text="测", start_time=0.37),
                SimpleNamespace(text="试", start_time=1.23),
            ])

    result = _run_pipeline(monkeypatch, "file", Aligner())

    assert result.tokens == ["测", "试"]
    assert result.timestamps == [0.37, 1.23]


def _aligner_setup(patch, calls, n_total, decode_code, empty=False):
    from config_server import ForceAlignerGGUFArgs

    # 真实对齐器之外的运行时依赖不在 CI 安装。
    patch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))
    llama_pkg = types.ModuleType("core.server.engines.llama")
    llama_pkg.llama = types.ModuleType(f"{llama_pkg.__name__}.llama")
    patch.setitem(sys.modules, llama_pkg.__name__, llama_pkg)
    native = llama_pkg.llama
    from core.server.engines.force_aligner_gguf.align_engine import QwenForceAligner
    from core.server.engines.force_aligner_gguf.inference import aligner
    from core.server.engines.force_aligner_gguf.inference.schema import AlignerConfig

    # “测试”逐字各占 1 个词元和 2 个时间戳，音频边界再占 2 个。
    frames = n_total - 8
    patch.setattr(aligner, "QwenAudioEncoder", lambda **kw: SimpleNamespace(
        encode=lambda audio: (np.zeros((frames, 1024), dtype=np.float32), 0.0),
    ))
    native.LlamaModel = lambda *args, **kw: SimpleNamespace(
        n_embd=1024,
        token_to_id={"<|audio_start|>": 0, "<|audio_end|>": 1, "<timestamp>": 2}.__getitem__,
        tokenize=lambda word: [{"测": 3, "试": 4}[word]],
    )
    native.get_token_embeddings_gguf = lambda path: np.zeros((5, 1024))

    class Batch:
        def __init__(self, capacity, embd_dim):
            self.logits = np.zeros(capacity, dtype=np.int8)

        def set_embd(self, embeddings, *, pos):
            self.n_tokens = len(embeddings)

    def decode(batch):
        calls.append(("decode", batch.n_tokens, np.flatnonzero(batch.logits).tolist()))
        return decode_code

    def get_logits(index):
        calls.append(("logits", index))
        logits = np.zeros(152064, dtype=np.float32)
        logits[dict(zip(positions, (4, 7, 12, 16)))[index]] = 1.0
        return logits

    positions = [n_total - 5, n_total - 4, n_total - 2, n_total - 1]
    native.LlamaBatch = Batch
    native.LlamaContext = lambda *args, **kw: SimpleNamespace(
        clear_kv_cache=lambda: None, decode=decode, get_logits_ith=get_logits,
    )
    adapter = QwenForceAligner(AlignerConfig(model_dir="test", n_ctx=ForceAlignerGGUFArgs.n_ctx))
    if empty:
        empty_result = adapter.align(audio=np.empty(0), text="")
        calls.append(("empty_alignment", empty_result is not None and empty_result.items == []))
    return _FakeRecognizer(text="" if empty else "测试"), None, adapter


def _run_aligner(n_total, code=0):
    task = _task(f"align-{n_total}-{code}", samples=32000)
    return _run_final_in_worker(task, _aligner_setup, n_total, code)


def test_aligner_budget_overflow_never_decodes_or_publishes_final():
    result, calls = _run_aligner(4097)
    assert calls == []
    assert result.error_code == "inference_failed"
    assert "n_total=4097 > n_ctx=4096" in result.error_message
    assert not result.is_final and not result.timestamps


@pytest.mark.parametrize("code", [-2, 1])
def test_aligner_nonzero_decode_never_reads_logits_or_publishes_final(code):
    result, calls = _run_aligner(4096, code)
    assert result.error_code == "inference_failed"
    assert f"decode 返回 {code}" in result.error_message
    assert not result.is_final and not result.timestamps
    assert calls == [("decode", 4096, [4091, 4092, 4094, 4095])]


def test_aligner_at_budget_publishes_model_timestamps():
    result, calls = _run_aligner(4096)
    assert calls == [
        ("decode", 4096, [4091, 4092, 4094, 4095]),
        ("logits", 4091), ("logits", 4092), ("logits", 4094), ("logits", 4095),
    ]
    assert not result.error_code and result.is_final
    assert result.tokens == ["测", "试"]
    assert result.timestamps == pytest.approx([0.32, 0.96])


def test_empty_alignment_preserves_empty_file_final():
    result, calls = _run_final_in_worker(_task("align-empty"), _aligner_setup, 4097, 0, True)
    assert calls == [("empty_alignment", True)]
    assert not result.error_code and result.is_final
    assert not result.tokens and not result.timestamps
