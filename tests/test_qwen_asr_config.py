import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from core.server import engines
from core.server.engines.factory import EngineFactory


@pytest.fixture
def qwen_config_consumer(monkeypatch):
    # 仅替换外部依赖，真实工厂加载器、配置、引擎和编码器都按原路径执行。
    llama_package = ModuleType("core.server.engines.llama")
    llama_package.llama = SimpleNamespace(
        LlamaModel=Mock(), LlamaContext=Mock(), get_token_embeddings_gguf=Mock(),
    )
    frontend = Mock()
    frontend.get_inputs.return_value = [SimpleNamespace(type="tensor(float)")]
    frontend.run.return_value = [np.zeros((1, 13, 1), dtype=np.float32)]
    backend = Mock()
    backend.run.side_effect = lambda _, inputs: [inputs["hidden_states"]]
    runtime = SimpleNamespace(
        SessionOptions=Mock(),
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
        get_available_providers=lambda: ["CPUExecutionProvider"],
        InferenceSession=Mock(side_effect=[frontend, backend, frontend, backend]),
    )
    monkeypatch.setitem(sys.modules, llama_package.__name__, llama_package)
    monkeypatch.setitem(sys.modules, "onnxruntime", runtime)
    monkeypatch.setitem(sys.modules, "srt", ModuleType("srt"))

    # 避免测试内导入的模块在其他用例中继续持有替身。
    package = "core.server.engines.qwen_asr_gguf"
    for name in tuple(sys.modules):
        if name == package or name.startswith(package + "."):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(engines, "qwen_asr_gguf", None, raising=False)
    yield runtime
    for name in tuple(sys.modules):
        if name == package or name.startswith(package + "."):
            del sys.modules[name]


@pytest.mark.parametrize(
    ("chunk_size", "pad_kwargs", "align_pad", "expected_asr", "expected_aligner"),
    [
        pytest.param(7, {}, None, 7, 7, id="omitted"),
        pytest.param(5, {}, None, 5, 5, id="omitted-five"),
        pytest.param(7, {"dml_pad_to": None}, None, 7, 7, id="none"),
        pytest.param(12, {"dml_pad_to": None}, None, 12, 12, id="none-twelve"),
        pytest.param(7, {"dml_pad_to": 7}, None, 7, 7, id="explicit-seven"),
        pytest.param(7, {"dml_pad_to": 11}, None, 11, 11, id="inherit-explicit"),
        pytest.param(7, {"dml_pad_to": 11}, 5, 11, 5, id="explicit-aligner"),
    ],
)
def test_qwen_padding_reaches_both_audio_encoders(
    tmp_path, qwen_config_consumer, chunk_size, pad_kwargs, align_pad,
    expected_asr, expected_aligner,
):
    engine_class, config_class, _ = EngineFactory._load_qwen_asr()
    from core.server.engines.qwen_asr_gguf.inference.schema import AlignerConfig

    align_config = None
    if align_pad is not None:
        align_config = AlignerConfig(model_dir=str(tmp_path), dml_pad_to=align_pad, n_ctx=512)
    config = config_class(
        model_dir=str(tmp_path), chunk_size=chunk_size, enable_aligner=True,
        align_config=align_config, verbose=False, **pad_kwargs,
    )
    asr = engine_class(config).engine

    assert config.dml_pad_to == expected_asr
    assert config.align_config.dml_pad_to == expected_aligner
    assert asr.encoder.dml_pad_to == expected_asr
    assert asr.encoder.h_target_len == 13 * expected_asr
    assert asr.aligner.encoder.dml_pad_to == expected_aligner
    assert asr.aligner.encoder.h_target_len == 13 * expected_aligner
    assert qwen_config_consumer.InferenceSession.call_count == 4
    if align_config is not None:
        assert config.align_config is align_config
        assert config.align_config.n_ctx == 512
