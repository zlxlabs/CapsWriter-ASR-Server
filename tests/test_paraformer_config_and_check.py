# coding: utf-8
"""Paraformer 路径/线程环境变量与 check_model 同路径校验、CW_PUNC_THREADS 透传。

部署侧需要把 CW_PARAFORMER_MODEL 直指 model.int8.onnx 并调整线程数；
check_model 与加载器必须检查同一个真实路径，否则会出现「启动检查通过、
加载时才失败」的错位。

隔离纪律（PR #161 CI 教训）：严禁对 config_server 做模块级重载（reload）——重载
会重建 ServerConfig/ParaformerArgs 类对象，使测试收集阶段
``from config_server import ...`` 绑定的旧类与本模块分裂，同进程后续用例
（test_verify_mlx_asr_script / test_ws_progress_watchdog）成批失败。
本文件一律经 _load_config_isolated() 把 config_server 源码 exec 到独立临时
module（绝不写入 sys.modules）；对既有模块/类只经 monkeypatch.setattr 在
现有属性上临时打桩，teardown 自动还原。
"""
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import config_server

# 文件导入时刻记录的原始类身份：任何用例都不得替换 config_server 模块属性
ORIGINAL_SERVER_CONFIG = config_server.ServerConfig
ORIGINAL_PARAFORMER_ARGS = config_server.ParaformerArgs
ORIGINAL_MODEL_PATHS = config_server.ModelPaths

ENV_KEYS = (
    "CW_PARAFORMER_MODEL",
    "CW_PARAFORMER_TOKENS",
    "CW_PARAFORMER_THREADS",
    "CW_PUNC_THREADS",
)


def _load_config_isolated():
    """把 config_server 源码 exec 到独立临时 module，不触碰 sys.modules。

    环境变量在 exec（类体求值）时读取；调用方先用 monkeypatch.setenv/
    delenv 固定环境，再调用本函数。
    """
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def config_module_identity_unchanged(monkeypatch):
    """回归护栏：本文件任何用例结束后 config_server 类身份必须保持原样。

    teardown 先 monkeypatch.undo() 撤销用例内对模块/类的临时打桩，再做
    全属性身份比对：模块重载或覆盖 sys.modules["config_server"] 都会在此变红。
    """
    before = dict(vars(config_server))
    yield
    monkeypatch.undo()
    assert config_server.ServerConfig is ORIGINAL_SERVER_CONFIG
    assert config_server.ParaformerArgs is ORIGINAL_PARAFORMER_ARGS
    assert config_server.ModelPaths is ORIGINAL_MODEL_PATHS
    assert dict(vars(config_server)) == before


def test_paraformer_paths_and_threads_read_from_env(monkeypatch):
    monkeypatch.setenv("CW_PARAFORMER_MODEL", "/tmp/cw-models/model.int8.onnx")
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", "/tmp/cw-models/tokens.txt")
    monkeypatch.setenv("CW_PARAFORMER_THREADS", "3")
    cfg = _load_config_isolated()

    assert cfg.ParaformerArgs.paraformer == "/tmp/cw-models/model.int8.onnx"
    assert cfg.ParaformerArgs.tokens == "/tmp/cw-models/tokens.txt"
    assert cfg.ParaformerArgs.num_threads == 3


def test_paraformer_args_keep_defaults_when_env_unset(monkeypatch):
    """未设置环境变量时沿用既有默认路径与线程行为（锁定决策）。"""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = _load_config_isolated()

    assert cfg.ParaformerArgs.paraformer == config_server.ModelPaths.paraformer_model.as_posix()
    assert cfg.ParaformerArgs.tokens == config_server.ModelPaths.paraformer_tokens.as_posix()
    assert cfg.ParaformerArgs.num_threads == 4
    assert cfg.ServerConfig.punc_num_threads == 4


@pytest.mark.parametrize("bad", ["abc", "0", "-2", "2.5"])
def test_paraformer_threads_invalid_fails_fast(monkeypatch, bad):
    monkeypatch.setenv("CW_PARAFORMER_THREADS", bad)
    with pytest.raises(ValueError, match="CW_PARAFORMER_THREADS"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["abc", "0", "-1"])
def test_punc_threads_invalid_fails_fast(monkeypatch, bad):
    monkeypatch.setenv("CW_PUNC_THREADS", bad)
    with pytest.raises(ValueError, match="CW_PUNC_THREADS"):
        _load_config_isolated()


def test_punc_threads_read_from_env(monkeypatch):
    monkeypatch.setenv("CW_PUNC_THREADS", "2")
    cfg = _load_config_isolated()

    assert cfg.ServerConfig.punc_num_threads == 2


def test_env_paths_consistent_across_args_factory_and_check(monkeypatch):
    """ParaformerArgs、EngineFactory 展开、check_model 三者校验同一真实路径。"""
    from core.server import engines
    from core.server.engines import factory as factory_module
    from core.server.worker import check_model as check_model_module

    monkeypatch.setenv("CW_PARAFORMER_MODEL", "/tmp/cw-models/model.int8.onnx")
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", "/tmp/cw-models/tokens.txt")
    monkeypatch.setenv("CW_PARAFORMER_THREADS", "2")
    cfg = _load_config_isolated()
    # 对现有模块属性临时打桩（teardown 自动还原），不替换类身份：
    # factory 顶层 from-import 持有导入时的 ParaformerArgs；check_model
    # 函数体内的 from config_server import ParaformerArgs 运行时取当前属性
    monkeypatch.setattr(factory_module, "ParaformerArgs", cfg.ParaformerArgs)
    monkeypatch.setattr(config_server, "ParaformerArgs", cfg.ParaformerArgs)
    # check_model 顶层 from-import 的 ServerConfig 指到 paraformer 分支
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


def test_check_model_parent_hint_uses_env_model_parent(monkeypatch, tmp_path):
    """模型文件错放到 env 模型的父目录时，check_model 的提示要基于该父目录。"""
    from core.server.worker import check_model as check_model_module

    monkeypatch.setattr(check_model_module.Config, "model_type", "paraformer")
    model_dir = tmp_path / "sub"
    monkeypatch.setenv("CW_PARAFORMER_MODEL", str(model_dir / "model.int8.onnx"))
    monkeypatch.setenv("CW_PARAFORMER_TOKENS", str(model_dir / "tokens.txt"))
    cfg = _load_config_isolated()
    monkeypatch.setattr(config_server, "ParaformerArgs", cfg.ParaformerArgs)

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

    # factory 实际读取的是它导入时的 Config 类对象，直接在该类上打桩
    monkeypatch.setattr(factory_module.Config, "punc_num_threads", 5)

    factory_module.EngineFactory.create_punc_engine()

    assert recorded["num_threads"] == 5


def test_config_module_keeps_original_class_identity():
    """显式回归：本文件全部用例运行后 config_server 类身份保持原样。

    身份护栏（恒真性质）：隔离加载与 monkeypatch 打桩本就不污染模块，
    该断言锁死「任何人重新引入模块重载或替换」时同进程后续用例必红。
    """
    assert config_server.ServerConfig is ORIGINAL_SERVER_CONFIG
    assert config_server.ParaformerArgs is ORIGINAL_PARAFORMER_ARGS
    assert config_server.ModelPaths is ORIGINAL_MODEL_PATHS
