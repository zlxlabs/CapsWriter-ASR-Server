# coding: utf-8
"""Paraformer 路径/线程环境变量与 check_model 同路径校验、CW_PUNC_THREADS 透传。

部署侧需要把 CW_PARAFORMER_MODEL 直指 model.int8.onnx 并调整线程数；
check_model 与加载器必须检查同一个真实路径，否则会出现「启动检查通过、
加载时才失败」的错位。所有 reload config_server 的用例共用
restore_default_config fixture，在 teardown 撤销本卡全部环境变量后
再 reload 一次，避免污染同会话其他用例。
"""
import importlib
import os
import sys
import types
from types import SimpleNamespace

import pytest

import config_server


ENV_KEYS = (
    "CW_PARAFORMER_MODEL",
    "CW_PARAFORMER_TOKENS",
    "CW_PARAFORMER_THREADS",
    "CW_PUNC_THREADS",
)


@pytest.fixture()
def restore_default_config():
    """把用例对 config_server 的 reload 污染还原为默认配置。

    teardown 里必须用 os.environ.pop（不能用 monkeypatch.delenv：其 undo
    会把 setenv 的值放回来，再 reload 就白还原了）。
    """
    yield
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    importlib.reload(config_server)


def test_paraformer_paths_and_threads_read_from_env(restore_default_config, monkeypatch):
    monkeypatch.setenv("CW_PARAFORMER_MODEL", "/tmp/cw-models/model.int8.onnx")
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", "/tmp/cw-models/tokens.txt")
    monkeypatch.setenv("CW_PARAFORMER_THREADS", "3")
    cfg = importlib.reload(config_server)

    assert cfg.ParaformerArgs.paraformer == "/tmp/cw-models/model.int8.onnx"
    assert cfg.ParaformerArgs.tokens == "/tmp/cw-models/tokens.txt"
    assert cfg.ParaformerArgs.num_threads == 3


def test_paraformer_args_keep_defaults_when_env_unset():
    """未设置环境变量时沿用既有默认路径与线程行为（锁定决策）。"""
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    cfg = importlib.reload(config_server)

    from config_server import ModelPaths

    assert cfg.ParaformerArgs.paraformer == ModelPaths.paraformer_model.as_posix()
    assert cfg.ParaformerArgs.tokens == ModelPaths.paraformer_tokens.as_posix()
    assert cfg.ParaformerArgs.num_threads == 4
    assert cfg.ServerConfig.punc_num_threads == 4


@pytest.mark.parametrize("bad", ["abc", "0", "-2", "2.5"])
def test_paraformer_threads_invalid_fails_fast(restore_default_config, monkeypatch, bad):
    monkeypatch.setenv("CW_PARAFORMER_THREADS", bad)
    with pytest.raises(ValueError, match="CW_PARAFORMER_THREADS"):
        importlib.reload(config_server)


@pytest.mark.parametrize("bad", ["abc", "0", "-1"])
def test_punc_threads_invalid_fails_fast(restore_default_config, monkeypatch, bad):
    monkeypatch.setenv("CW_PUNC_THREADS", bad)
    with pytest.raises(ValueError, match="CW_PUNC_THREADS"):
        importlib.reload(config_server)


def test_punc_threads_read_from_env(restore_default_config, monkeypatch):
    monkeypatch.setenv("CW_PUNC_THREADS", "2")
    cfg = importlib.reload(config_server)

    assert cfg.ServerConfig.punc_num_threads == 2


def test_env_paths_consistent_across_args_factory_and_check(
    restore_default_config, monkeypatch,
):
    """ParaformerArgs、EngineFactory 展开、check_model 三者检查同一真实路径。"""
    from core.server import engines
    from core.server.engines import factory as factory_module
    from core.server.worker import check_model as check_model_module

    monkeypatch.setenv("CW_PARAFORMER_MODEL", "/tmp/cw-models/model.int8.onnx")
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", "/tmp/cw-models/tokens.txt")
    monkeypatch.setenv("CW_PARAFORMER_THREADS", "2")
    cfg = importlib.reload(config_server)
    # factory 顶层 from-import 持有旧类引用，替换为 reload 后的新类
    monkeypatch.setattr(factory_module, "ParaformerArgs", cfg.ParaformerArgs)
    # check_model 同样持模块级 Config 旧引用，把 model_type 指到 paraformer 分支
    monkeypatch.setattr(check_model_module.Config, "model_type", "paraformer")

    # stub sherpa_onnx 并强制重新导入引擎适配器，记录 from_paraformer 实参
    recorded_kwargs = []

    class _RecordingRecognizer:
        @staticmethod
        def from_paraformer(**kwargs):
            recorded_kwargs.append(kwargs)
            return object()

    sherpa_stub = types.ModuleType("sherpa_onnx")
    sherpa_stub.OfflineRecognizer = _RecordingRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa_stub)
    asr_pkg = "core.server.engines.paraformer_onnx"
    asr_mod = f"{asr_pkg}.asr_engine"
    for name in (asr_pkg, asr_mod):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setattr(engines, "paraformer_onnx", None, raising=False)

    engine = factory_module.EngineFactory.create_asr_engine("paraformer")

    assert len(recorded_kwargs) == 1
    assert recorded_kwargs[0]["paraformer"] == "/tmp/cw-models/model.int8.onnx"
    assert recorded_kwargs[0]["tokens"] == "/tmp/cw-models/tokens.txt"
    assert recorded_kwargs[0]["num_threads"] == 2
    assert engine.config.paraformer == cfg.ParaformerArgs.paraformer

    # check_model 必须校验同一对路径：路径不存在 → SystemExit，warning 里
    # 收集到的缺失文件正是环境变量指定的两个路径
    warnings = []

    class _FakeLogger:
        @staticmethod
        def warning(msg, *args, **kwargs):
            warnings.append(msg)

        @staticmethod
        def info(msg, *args, **kwargs):
            pass

        @staticmethod
        def error(msg, *args, **kwargs):
            pass

        @staticmethod
        def debug(msg, *args, **kwargs):
            pass

    monkeypatch.setattr(check_model_module, "logger", _FakeLogger)
    monkeypatch.setattr(
        check_model_module, "console", SimpleNamespace(print=lambda *a, **k: None)
    )
    with pytest.raises(SystemExit) as excinfo:
        check_model_module.check_model()
    assert excinfo.value.code == 1
    missing = sorted(
        path for path in warnings
        if path.startswith("模型文件缺失") and "/tmp/cw-models/" in path
    )
    assert len(missing) == 2
    assert "/tmp/cw-models/model.int8.onnx" in missing[0]
    assert "/tmp/cw-models/tokens.txt" in missing[1]


def test_check_model_parent_hint_uses_env_model_parent(
    restore_default_config, monkeypatch, tmp_path,
):
    """模型文件错放到 env 模型的父目录时，check_model 的提示要基于该父目录。"""
    from core.server.worker import check_model as check_model_module

    monkeypatch.setattr(check_model_module.Config, "model_type", "paraformer")
    model_dir = tmp_path / "sub"
    monkeypatch.setenv("CW_PARAFORMER_MODEL", str(model_dir / "model.int8.onnx"))
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", str(model_dir / "tokens.txt"))
    importlib.reload(config_server)

    # 文件被错放到父目录（tmp_path 根）而不是 sub/ 里
    (tmp_path / "model.int8.onnx").write_bytes(b"onnx")
    (tmp_path / "tokens.txt").write_text("a b\n")

    errors = []

    class _FakeLogger:
        @staticmethod
        def warning(msg, *args, **kwargs):
            pass

        @staticmethod
        def info(msg, *args, **kwargs):
            pass

        @staticmethod
        def error(msg, *args, **kwargs):
            errors.append(msg)

        @staticmethod
        def debug(msg, *args, **kwargs):
            pass

    monkeypatch.setattr(check_model_module, "logger", _FakeLogger)
    monkeypatch.setattr(
        check_model_module, "console", SimpleNamespace(print=lambda *a, **k: None)
    )
    with pytest.raises(SystemExit):
        check_model_module.check_model()

    assert any("上级目录" in msg for msg in errors)


def _install_punc_sherpa_stub(monkeypatch, recorded):
    """注入记录型 sherpa_onnx 桩：OfflinePunctuationModelConfig 收敛 kwargs。"""

    class _RecordingModelConfig:
        def __init__(self, **kwargs):
            recorded.update(kwargs)

    class _RecordingPunctuation:
        def __init__(self, config):
            recorded["engine_config"] = config

    def _recording_punc_config(**kwargs):
        return SimpleNamespace(**kwargs)

    stub = types.ModuleType("sherpa_onnx")
    stub.OfflinePunctuationModelConfig = _RecordingModelConfig
    stub.OfflinePunctuationConfig = _recording_punc_config
    stub.OfflinePunctuation = _RecordingPunctuation
    monkeypatch.setitem(sys.modules, "sherpa_onnx", stub)


def test_punc_engine_passes_num_threads_to_sherpa(monkeypatch):
    recorded = {}
    _install_punc_sherpa_stub(monkeypatch, recorded)
    from core.server.engines.ct_transformer.punc_engine import CTTransformerPuncEngine

    CTTransformerPuncEngine("test.onnx", num_threads=2)

    assert recorded["ct_transformer"] == "test.onnx"
    assert recorded["num_threads"] == 2


def test_punc_engine_default_threads_stays_backward_compatible(monkeypatch):
    """CTTransformerPuncEngine(model_path) 单参调用保持默认 4 线程。"""
    recorded = {}
    _install_punc_sherpa_stub(monkeypatch, recorded)
    from core.server.engines.ct_transformer.punc_engine import CTTransformerPuncEngine

    CTTransformerPuncEngine("test.onnx")

    assert recorded["num_threads"] == 4


def test_factory_punc_engine_uses_server_config_threads(monkeypatch):
    recorded = {}
    _install_punc_sherpa_stub(monkeypatch, recorded)
    from core.server.engines import factory as factory_module

    # factory 实际读取的是它导入时的 Config 类对象（可能非 reload 后的新类），
    # 直接在该类上改线程数才能命中工厂路径
    monkeypatch.setattr(factory_module.Config, "punc_num_threads", 5)

    factory_module.EngineFactory.create_punc_engine()

    assert recorded["num_threads"] == 5
