
import numpy as np


def test_gguf_aligner_clamps_relative_timestamps_before_offset(monkeypatch):
    import sys
    import types

    gguf = types.ModuleType("gguf")
    constants = types.ModuleType("gguf.constants")
    constants.GGML_QUANT_SIZES = {}
    constants.GGMLQuantizationType = types.SimpleNamespace()
    gguf.constants = constants
    monkeypatch.setitem(sys.modules, "gguf", gguf)
    monkeypatch.setitem(sys.modules, "gguf.constants", constants)
    monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))
    monkeypatch.setitem(sys.modules, "srt", types.ModuleType("srt"))

    from tests import test_llama_binding as binding_fixture
    import ctypes
    binding_fixture._mock_gguf_import(monkeypatch)
    binding_fixture._mock_library_directory(
        monkeypatch, exists=True,
        present_files=set(binding_fixture._required_library_names()),
    )
    monkeypatch.setattr(ctypes, "CDLL", binding_fixture._FakeLibrary)
    monkeypatch.setattr("os.chdir", lambda path: None)

    from core.server.engines.aligner_reconcile import ForcedAlignItem, ForcedAlignResult
    from core.server.engines.force_aligner_gguf.align_engine import QwenForceAligner

    aligner = QwenForceAligner.__new__(QwenForceAligner)
    aligner.engine = type("FakeInternalAligner", (), {
        "align": lambda self, **kwargs: ForcedAlignResult(items=[
            ForcedAlignItem("甲", 0.2, 0.4),
            ForcedAlignItem("乙", 50.0, 51.0),
        ])
    })()

    result = aligner.align(
        np.zeros(16000, dtype=np.float32), "甲乙", language="Chinese", offset_sec=3.0
    )

    assert [(item.start_time, item.end_time) for item in result.items] == [
        (3.2, 3.4), (4.0, 4.0)
    ]
