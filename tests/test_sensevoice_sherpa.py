# coding: utf-8
"""sensevoice_sherpa 引擎：配置解析、工厂/check_model 同路径、解码契约与端到端联调。

夹具来源：官方原版 sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17
（k2-fsa/sherpa-onnx GitHub release asr-models）在 Linux CPU（sherpa_onnx 2.0.3，
language='auto'、use_itn=True、greedy_search）实测导出的
(text, tokens, timestamps, lang)，与 mac-mini 实测（sherpa_onnx 2.0.1）输出契约一致。
真实边界：en 样本含中间独立空白 token（'with 50' 之间的空格）、ko 样本内部
token 带前导空格（对应文本空格）、1 秒静音被模型幻觉识别为 '그.'（契约仍满足）。
韩语首 token 前导空格样本（' 기념' 形态）来自 mac-mini 实测边界，专测首尾对齐分支。

隔离纪律（PR #161 CI 教训）：严禁 importlib.reload(config_server)，一律经
_load_config_isolated() 把 config_server 源码 exec 到独立临时 module（绝不
写入 sys.modules）；对既有模块/类只经 monkeypatch.setattr 临时打桩。
"""
import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import config_server
from core.constants import AudioFormat
from core.server import engines
from core.server.reorder_merger import ReorderMerger

# 文件导入时刻记录的原始类身份：任何用例都不得替换 config_server 模块属性
ORIGINAL_SERVER_CONFIG = config_server.ServerConfig
ORIGINAL_MODEL_PATHS = config_server.ModelPaths

SHERPA_ENV_KEYS = (
    "CW_SENSEVOICE_SHERPA_MODEL",
    "CW_SENSEVOICE_SHERPA_TOKENS",
    "CW_SENSEVOICE_SHERPA_THREADS",
    "CW_SENSEVOICE_SHERPA_LANGUAGE",
    "CW_SENSEVOICE_SHERPA_USE_ITN",
)

# ---------------------------------------------------------------------------
# 真实 sherpa-onnx SenseVoice 输出夹具（官方 int8 2024-07-17 模型实测导出）
# ---------------------------------------------------------------------------
REAL_FIXTURES = {
    'zh': dict(
        text='开饭时间早上9点至下午5点。',
        lang='<|zh|>',
        tokens=['开', '饭', '时', '间', '早', '上', '9', '点', '至', '下', '午', '5', '点', '。'],
        timestamps=[0.72, 0.96, 1.26, 1.5, 1.92, 2.1, 2.58, 2.88, 3.3, 3.9, 4.26, 4.62, 4.8, 5.52],
    ),
    'en': dict(
        text='The tribal chieftain called for the boy and presented him with 50 pieces of code.',
        lang='<|en|>',
        tokens=['The', ' tri', 'bal', ' chief', 'tain', ' called', ' for', ' the', ' boy',
                ' and', ' presented', ' him', ' with', ' ', '5', '0', ' pieces', ' of', ' code', '.'],
        timestamps=[0.9, 1.32, 1.56, 1.86, 2.22, 2.46, 2.76, 3.0, 3.18, 3.66, 3.96, 4.56,
                    4.8, 4.98, 5.16, 5.34, 5.52, 5.94, 6.24, 7.08],
    ),
    'yue': dict(
        text='呢几个字都表达唔到我想讲嘅意思。',
        lang='<|yue|>',
        tokens=['呢', '几', '个', '字', '都', '表', '达', '唔', '到', '我', '想', '讲', '嘅', '意', '思', '。'],
        timestamps=[0.78, 1.08, 1.32, 1.44, 1.74, 1.98, 2.16, 2.4, 2.52, 2.76, 2.94, 3.12, 3.36, 3.54, 3.72, 5.1],
    ),
    'ja': dict(
        text='うちの中学は弁当制で持っていきない場合は50円の学校販売のパンを買う。',
        lang='<|ja|>',
        tokens=['う', 'ち', 'の', '中', '学', 'は', '弁', '当', '制', 'で', '持', 'っ', 'て', 'い', 'き', 'な',
                'い', '場', '合', 'は', '5', '0', '円', 'の', '学', '校', '販', '売', 'の', 'パ', 'ン', 'を', '買', 'う', '。'],
        timestamps=[0.48, 0.6, 0.72, 0.96, 1.08, 1.32, 1.5, 1.68, 1.86, 2.1, 2.46, 2.52, 2.7, 2.82, 2.88,
                    3.06, 3.12, 3.24, 3.36, 3.48, 3.84, 4.02, 4.2, 4.38, 4.56, 4.68, 4.98, 5.1, 5.34, 5.46,
                    5.58, 5.7, 5.88, 6.06, 7.14],
    ),
    'ko': dict(
        text='조금만 생각을 하면서 살면 훨씬 편할 거야.',
        lang='<|ko|>',
        tokens=['조', '금', '만', ' 생각을', ' 하면서', ' 살', '면', ' 훨씬', ' 편', '할', ' 거', '야', '.'],
        timestamps=[0.84, 0.96, 1.14, 1.38, 2.04, 2.28, 2.46, 2.76, 3.12, 3.3, 3.48, 3.6, 4.56],
    ),
}

# 1 秒全零静音的真实输出：模型幻觉识别为 '그.'，tokens/timestamps 仍满足契约
REAL_SILENCE = dict(
    text='그.',
    lang='<|zh|>',
    tokens=['그', '.'],
    timestamps=[0.17999999225139618, 0.9599999785423279],
)

# 韩语首 token 带前导空格的 mac-mini 实测边界形态：res.text 已被 strip 而
# 首 token 前导空白需对齐（对应卡面 _align_boundary_whitespace 例子）
KO_LEADING_SPACE = dict(
    text='기념념이야.',
    lang='<|ko|>',
    tokens=[' 기념', '념', '이', '야', '.'],
    timestamps=[0.5, 1.2, 1.8, 2.4, 2.9],
)


SENSEVOICE_SHERPA_PACKAGE = "core.server.engines.sensevoice_sherpa"
SENSEVOICE_SHERPA_MODULE = f"{SENSEVOICE_SHERPA_PACKAGE}.asr_engine"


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
    """回归护栏：本文件任何用例结束后 config_server 类身份必须保持原样。"""
    before = dict(vars(config_server))
    yield
    monkeypatch.undo()
    assert config_server.ServerConfig is ORIGINAL_SERVER_CONFIG
    assert config_server.ModelPaths is ORIGINAL_MODEL_PATHS
    assert dict(vars(config_server)) == before


@pytest.fixture(autouse=True)
def ensure_sherpa_onnx_available(monkeypatch):
    """sherpa_onnx 未导入时注入模块桩并登记引擎缓存清理。

    CI（py3.12）只装 requirements-dev.txt，不含 sherpa_onnx；本机装有真依赖。
    桩注入收敛在 monkeypatch 作用域，严禁模块顶层改 sys.modules
    （tests/test_paraformer_tokens.py 记录的 CI 46499250776 教训）：
    - sys.modules 已有非 None 的 sherpa_onnx（同会话先前用例导入的真模块）
      → 原样使用，不替换；
    - 未导入（无论本机是否安装）→ 注入带 OfflineRecognizer 注解属性的桩，
      使有/无依赖两种环境行为一致；并按 test_paraformer_tokens.py 相同方式
      登记 sensevoice_sherpa 包/子模块缓存原值，teardown 自动清除首次导入缓存，
      保证同进程零污染。
    ModelLoader.load() 内的 ``import sherpa_onnx`` 同样由该桩覆盖。
    """
    if sys.modules.get("sherpa_onnx") is not None:
        yield
        return
    sherpa_stub = types.ModuleType("sherpa_onnx")
    # SenseVoiceSherpaStream.__init__ 形参注解在类体求值时需要该属性
    sherpa_stub.OfflineRecognizer = type("OfflineRecognizer", (), {})
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa_stub)
    # 先登记包和子模块的原值，以便首次导入的缓存也能在 teardown 自动清除。
    for name in (SENSEVOICE_SHERPA_PACKAGE, SENSEVOICE_SHERPA_MODULE):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setattr(engines, "sensevoice_sherpa", None, raising=False)
    yield


class _FakeOfflineStream:
    """sherpa_onnx.OfflineStream 桩：result 可写入预置内核输出。"""

    def __init__(self):
        self.result = SimpleNamespace(text='', tokens=[], timestamps=[], lang='')
        self.accepted = []

    def accept_waveform(self, sample_rate, samples):
        self.accepted.append((sample_rate, samples))


class _FakeRecognizer:
    """sherpa_onnx.OfflineRecognizer 桩：按脚本依次回放结果或抛异常。"""

    def __init__(self, script):
        self._script = list(script)
        self.decode_calls = 0
        self.created_streams = 0

    def create_stream(self):
        self.created_streams += 1
        return _FakeOfflineStream()

    def decode_stream(self, stream):
        self.decode_calls += 1
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        stream.result.text = item.get('text', '')
        stream.result.tokens = list(item.get('tokens', []))
        stream.result.timestamps = list(item.get('timestamps', []))
        stream.result.lang = item.get('lang', '')


def _install_sherpa_stub(monkeypatch, script):
    """把记录型 sherpa_onnx 桩注入引擎模块全局名，返回桩识别器。

    引擎 __init__ 通过模块全局 sherpa_onnx.OfflineRecognizer.from_sense_voice
    构造内核，patch 模块属性即可让真实 __init__ 走到桩上。
    """
    import core.server.engines.sensevoice_sherpa.asr_engine as asr_module

    recognizer = _FakeRecognizer(script)
    stub = types.ModuleType('sherpa_onnx')

    class _StubOfflineRecognizer:
        @staticmethod
        def from_sense_voice(**kwargs):
            return recognizer

    stub.OfflineRecognizer = _StubOfflineRecognizer
    monkeypatch.setattr(asr_module, 'sherpa_onnx', stub)
    return recognizer


def _make_engine(monkeypatch, script, **config_overrides):
    """经真实 __init__ 构造 SenseVoiceSherpaEngine（内核为桩）。"""
    from core.server.engines.sensevoice_sherpa.asr_engine import SenseVoiceSherpaConfig, SenseVoiceSherpaEngine

    _install_sherpa_stub(monkeypatch, script)
    config = SenseVoiceSherpaConfig(model='m.onnx', tokens='t.txt', **config_overrides)
    return SenseVoiceSherpaEngine(config)


# ---------------------------------------------------------------------------
# A. 配置解析（隔离加载 config_server）
# ---------------------------------------------------------------------------

def test_sherpa_paths_and_env_read_from_env(monkeypatch):
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_MODEL", "/tmp/cw-sherpa/model.int8.onnx")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_TOKENS", "/tmp/cw-sherpa/tokens.txt")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_THREADS", "3")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_LANGUAGE", "zh")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_USE_ITN", "0")
    cfg = _load_config_isolated()

    assert cfg.SenseVoiceSherpaArgs.model == "/tmp/cw-sherpa/model.int8.onnx"
    assert cfg.SenseVoiceSherpaArgs.tokens == "/tmp/cw-sherpa/tokens.txt"
    assert cfg.SenseVoiceSherpaArgs.num_threads == 3
    assert cfg.SenseVoiceSherpaArgs.language == "zh"
    assert cfg.SenseVoiceSherpaArgs.use_itn is False


def test_sherpa_args_defaults_when_env_unset(monkeypatch):
    """未设置环境变量时保持锁定默认值（provider=cpu/threads=4/lang=auto/itn=True）。"""
    for key in SHERPA_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = _load_config_isolated()

    args = cfg.SenseVoiceSherpaArgs
    assert args.model == cfg.ModelPaths.sensevoice_sherpa_model.as_posix()
    assert args.tokens == cfg.ModelPaths.sensevoice_sherpa_tokens.as_posix()
    assert args.num_threads == 4
    assert args.sample_rate == 16000
    assert args.feature_dim == 80
    assert args.decoding_method == 'greedy_search'
    assert args.provider == 'cpu'
    assert args.language == 'auto'
    assert args.use_itn is True
    assert args.debug is False


@pytest.mark.parametrize("bad", ["abc", "0", "-2", "2.5"])
def test_sherpa_threads_invalid_fails_fast(monkeypatch, bad):
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_THREADS", bad)
    with pytest.raises(ValueError, match="CW_SENSEVOICE_SHERPA_THREADS"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["fr", "korean", "zh_CN", "中", "en-US"])
def test_sherpa_language_invalid_fails_fast(monkeypatch, bad):
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_LANGUAGE", bad)
    with pytest.raises(ValueError, match="CW_SENSEVOICE_SHERPA_LANGUAGE"):
        _load_config_isolated()


@pytest.mark.parametrize(
    "raw,expected",
    [("ZH", "zh"), (" YUE ", "yue"), ("AUTO", "auto"), ("Ko", "ko"), ("", "auto"), ("   ", "auto")],
)
def test_sherpa_language_normalization(monkeypatch, raw, expected):
    """语言值大小写不敏感、规范化小写；未设置或仅空白回落 auto。"""
    if raw.strip():
        monkeypatch.setenv("CW_SENSEVOICE_SHERPA_LANGUAGE", raw)
    else:
        monkeypatch.delenv("CW_SENSEVOICE_SHERPA_LANGUAGE", raising=False)
    cfg = _load_config_isolated()

    assert cfg.SenseVoiceSherpaArgs.language == expected


def test_sherpa_use_itn_disabled(monkeypatch):
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_USE_ITN", "0")
    cfg = _load_config_isolated()

    assert cfg.SenseVoiceSherpaArgs.use_itn is False


def test_model_paths_sherpa_layout():
    """模型路径锁定官方原版 2024-07-17 int8 目录与文件名。"""
    paths = config_server.ModelPaths
    assert paths.sensevoice_sherpa_dir.name == 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17'
    assert paths.sensevoice_sherpa_dir.parent.name == 'SenseVoice-Sherpa'
    assert paths.sensevoice_sherpa_model == paths.sensevoice_sherpa_dir / 'model.int8.onnx'
    assert paths.sensevoice_sherpa_tokens == paths.sensevoice_sherpa_dir / 'tokens.txt'


# ---------------------------------------------------------------------------
# B. 工厂注册与 Args→Config 展开
# ---------------------------------------------------------------------------

def test_sherpa_registered_in_factory():
    from core.server.engines.factory import EngineFactory

    assert 'sensevoice_sherpa' in EngineFactory._ASR_LOADERS


def test_sherpa_loader_triple():
    from core.server.engines.factory import EngineFactory

    loader = EngineFactory._ASR_LOADERS['sensevoice_sherpa']
    EngineClass, ConfigClass, ArgsObj = loader()
    assert EngineClass.__name__ == 'SenseVoiceSherpaEngine'
    assert ConfigClass.__name__ == 'SenseVoiceSherpaConfig'
    assert ArgsObj.__name__ == 'SenseVoiceSherpaArgs'


def test_sherpa_args_fields_match_config():
    """Args 公开类属性集合必须与 SenseVoiceSherpaConfig 字段严格一一对应。"""
    import dataclasses
    from config_server import SenseVoiceSherpaArgs
    from core.server.engines.sensevoice_sherpa.asr_engine import SenseVoiceSherpaConfig

    args_keys = {k for k in vars(SenseVoiceSherpaArgs) if not k.startswith('_')}
    config_fields = {f.name for f in dataclasses.fields(SenseVoiceSherpaConfig)}
    assert args_keys == config_fields, (
        f"Args 与 Config 字段不一致: 多出 {args_keys - config_fields}, 缺少 {config_fields - args_keys}"
    )


def test_factory_expands_args_into_from_sense_voice(monkeypatch):
    """工厂把 SenseVoiceSherpaArgs 原样展开传给 from_sense_voice（含 env 覆盖值）。"""
    from core.server import engines
    from core.server.engines import factory as factory_module

    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_MODEL", "/tmp/cw-sherpa/model.int8.onnx")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_TOKENS", "/tmp/cw-sherpa/tokens.txt")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_THREADS", "2")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_LANGUAGE", "YUE")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_USE_ITN", "0")
    cfg = _load_config_isolated()
    monkeypatch.setattr(factory_module, "SenseVoiceSherpaArgs", cfg.SenseVoiceSherpaArgs)

    recorded_kwargs = []

    class _RecordingRecognizer:
        @staticmethod
        def from_sense_voice(**kwargs):
            recorded_kwargs.append(kwargs)
            return _FakeRecognizer([])

    sherpa_stub = types.ModuleType("sherpa_onnx")
    sherpa_stub.OfflineRecognizer = _RecordingRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa_stub)
    asr_pkg = "core.server.engines.sensevoice_sherpa"
    asr_mod = f"{asr_pkg}.asr_engine"
    for name in (asr_pkg, asr_mod):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setattr(engines, "sensevoice_sherpa", None, raising=False)

    engine = factory_module.EngineFactory.create_asr_engine("sensevoice_sherpa")

    assert len(recorded_kwargs) == 1
    kwargs = recorded_kwargs[0]
    assert kwargs["model"] == "/tmp/cw-sherpa/model.int8.onnx"
    assert kwargs["tokens"] == "/tmp/cw-sherpa/tokens.txt"
    assert kwargs["num_threads"] == 2
    assert kwargs["language"] == "yue"
    assert kwargs["use_itn"] is False
    assert kwargs["provider"] == "cpu"
    assert kwargs["sample_rate"] == 16000
    assert kwargs["feature_dim"] == 80
    assert kwargs["decoding_method"] == "greedy_search"
    assert kwargs["debug"] is False
    assert engine.config.model == cfg.SenseVoiceSherpaArgs.model


# ---------------------------------------------------------------------------
# C. check_model 同路径校验
# ---------------------------------------------------------------------------

def _install_check_model_fakes(monkeypatch, check_model_module, *, collect_errors=False):
    """打桩 check_model 的 logger/console；返回 (warnings, errors) 收集器。"""
    warnings, errors = [], []

    class _FakeLogger:
        @staticmethod
        def warning(msg, *args, **kwargs):
            warnings.append(msg)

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
    return warnings, errors


def test_check_model_sherpa_missing_files_exits_with_env_paths(monkeypatch):
    """缺文件时 SystemExit(1)，warning 收集的正是 env 指定的两个路径。"""
    from core.server.worker import check_model as check_model_module

    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_MODEL", "/tmp/cw-sherpa/model.int8.onnx")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_TOKENS", "/tmp/cw-sherpa/tokens.txt")
    cfg = _load_config_isolated()
    monkeypatch.setattr(config_server, "SenseVoiceSherpaArgs", cfg.SenseVoiceSherpaArgs)
    monkeypatch.setattr(check_model_module.Config, "model_type", "sensevoice_sherpa")
    warnings, _ = _install_check_model_fakes(monkeypatch, check_model_module)

    with pytest.raises(SystemExit) as excinfo:
        check_model_module.check_model()
    assert excinfo.value.code == 1

    missing = sorted(
        path for path in warnings
        if path.startswith("模型文件缺失") and "/tmp/cw-sherpa/" in path
    )
    assert len(missing) == 2
    assert "/tmp/cw-sherpa/model.int8.onnx" in missing[0]
    assert "/tmp/cw-sherpa/tokens.txt" in missing[1]


def test_check_model_sherpa_parent_hint(monkeypatch, tmp_path):
    """文件错放到 env 模型父目录时，提示要基于该父目录。"""
    from core.server.worker import check_model as check_model_module

    monkeypatch.setattr(check_model_module.Config, "model_type", "sensevoice_sherpa")
    model_dir = tmp_path / "sub"
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_MODEL", str(model_dir / "model.int8.onnx"))
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_TOKENS", str(model_dir / "tokens.txt"))
    cfg = _load_config_isolated()
    monkeypatch.setattr(config_server, "SenseVoiceSherpaArgs", cfg.SenseVoiceSherpaArgs)

    (tmp_path / "model.int8.onnx").write_bytes(b"onnx")
    (tmp_path / "tokens.txt").write_text("a b\n")

    _, errors = _install_check_model_fakes(monkeypatch, check_model_module)
    with pytest.raises(SystemExit):
        check_model_module.check_model()

    assert any("上级目录" in msg for msg in errors)


def test_check_model_sherpa_passes_when_files_exist(monkeypatch, tmp_path):
    """两文件齐全时放行（不 SystemExit）。"""
    from core.server.worker import check_model as check_model_module

    monkeypatch.setattr(check_model_module.Config, "model_type", "sensevoice_sherpa")
    model_dir = tmp_path / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
    model_dir.mkdir()
    (model_dir / "model.int8.onnx").write_bytes(b"onnx")
    (model_dir / "tokens.txt").write_text("a b\n")
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_MODEL", str(model_dir / "model.int8.onnx"))
    monkeypatch.setenv("CW_SENSEVOICE_SHERPA_TOKENS", str(model_dir / "tokens.txt"))
    cfg = _load_config_isolated()
    monkeypatch.setattr(config_server, "SenseVoiceSherpaArgs", cfg.SenseVoiceSherpaArgs)
    _install_check_model_fakes(monkeypatch, check_model_module)

    check_model_module.check_model()  # 不应抛 SystemExit


# ---------------------------------------------------------------------------
# D. 引擎解码契约（真实 SenseVoiceSherpaEngine + 桩内核）
# ---------------------------------------------------------------------------

def test_capabilities_declared(monkeypatch):
    from core.server.engines.base import EngineCapabilities
    from core.server.engines.sensevoice_sherpa.asr_engine import SenseVoiceSherpaEngine

    engine = _make_engine(monkeypatch, [])
    assert engine.capabilities == [
        EngineCapabilities.ASR,
        EngineCapabilities.PUNC,
        EngineCapabilities.TIMESTAMPS,
    ]
    assert EngineCapabilities.HOTWORDS not in engine.capabilities


@pytest.mark.parametrize("lang_key", ["zh", "en", "yue", "ja", "ko"])
def test_decode_real_language_fixtures(monkeypatch, lang_key):
    """真实 5 语种夹具解码后契约全满足：等长、join==text、lang 剥离尖括号。"""
    fixture = REAL_FIXTURES[lang_key]
    engine = _make_engine(monkeypatch, [fixture])
    stream = engine.create_stream()
    stream.accept_waveform(16000, np.zeros(1600, dtype=np.float32))
    engine.decode_stream(stream)

    assert stream.result.text == fixture['text']
    assert stream.result.tokens == fixture['tokens']
    assert stream.result.timestamps == fixture['timestamps']
    assert stream.result.language == lang_key
    assert len(stream.result.tokens) == len(stream.result.timestamps)
    assert "".join(stream.result.tokens) == stream.result.text


def test_decode_korean_leading_space_first_token(monkeypatch):
    """韩语首 token 前导空格对齐：裁剪首 token 左空白、保留其 timestamp。"""
    engine = _make_engine(monkeypatch, [KO_LEADING_SPACE])
    stream = engine.create_stream()
    engine.decode_stream(stream)

    assert stream.result.tokens == ['기념', '념', '이', '야', '.']
    assert stream.result.timestamps == [0.5, 1.2, 1.8, 2.4, 2.9]
    assert "".join(stream.result.tokens) == stream.result.text
    assert len(stream.result.tokens) == len(stream.result.timestamps)


def test_decode_trims_independent_boundary_whitespace_tokens(monkeypatch):
    """首尾独立空白 token 裁空后连同 timestamp 一并移除。"""
    boundary = dict(
        text='你好', lang='<|zh|>',
        tokens=[' ', '你', '好', ' '],
        timestamps=[0.1, 0.2, 0.3, 0.4],
    )
    engine = _make_engine(monkeypatch, [boundary])
    stream = engine.create_stream()
    engine.decode_stream(stream)

    assert stream.result.tokens == ['你', '好']
    assert stream.result.timestamps == [0.2, 0.3]
    assert "".join(stream.result.tokens) == '你好'


def test_decode_real_silence_and_empty_audio_keep_contract(monkeypatch):
    """真实静音夹具（幻觉输出'그.'）与空输出均不报错且契约满足。"""
    engine = _make_engine(monkeypatch, [REAL_SILENCE, dict(text='', lang='', tokens=[], timestamps=[])])
    stream = engine.create_stream()
    engine.decode_stream(stream)
    assert stream.result.text == '그.'
    assert len(stream.result.tokens) == len(stream.result.timestamps)
    assert "".join(stream.result.tokens) == stream.result.text

    empty_stream = engine.create_stream()
    engine.decode_stream(empty_stream)
    assert empty_stream.result.text == ''
    assert empty_stream.result.tokens == []
    assert empty_stream.result.timestamps == []


def test_timestamp_mismatch_fails_fast(monkeypatch):
    engine = _make_engine(monkeypatch, [dict(
        text='你好', lang='<|zh|>', tokens=['你', '好'], timestamps=[0.1],
    )])
    stream = engine.create_stream()

    with pytest.raises(RuntimeError, match="SENSEVOICE_SHERPA_TIMESTAMP_MISMATCH"):
        engine.decode_stream(stream)


def test_empty_tokens_fails_fast(monkeypatch):
    engine = _make_engine(monkeypatch, [dict(
        text='你好', lang='<|zh|>', tokens=[], timestamps=[],
    )])
    stream = engine.create_stream()

    with pytest.raises(RuntimeError, match="SENSEVOICE_SHERPA_EMPTY_TOKENS"):
        engine.decode_stream(stream)


def test_token_text_mismatch_fails_fast(monkeypatch):
    """裁剪后 join 仍不等于 text 时显式报错（不静默写入破坏下游契约）。"""
    engine = _make_engine(monkeypatch, [dict(
        text='你坏', lang='<|zh|>', tokens=['你', '好'], timestamps=[0.1, 0.2],
    )])
    stream = engine.create_stream()

    with pytest.raises(RuntimeError, match="SENSEVOICE_SHERPA_TOKEN_TEXT_MISMATCH"):
        engine.decode_stream(stream)


def test_underlying_inference_error_propagates(monkeypatch):
    """底层内核抛异常（模拟 Ort::Exception）时原样上抛、绝不吞错返回空静音。"""
    engine = _make_engine(monkeypatch, [RuntimeError("Ort::Exception: onnxruntime crash")])
    stream = engine.create_stream()

    with pytest.raises(RuntimeError, match="Ort::Exception"):
        engine.decode_stream(stream)


def test_create_stream_ignores_hotwords_and_converts_float32(monkeypatch):
    from core.server.engines.sensevoice_sherpa.asr_engine import SenseVoiceSherpaStream

    engine = _make_engine(monkeypatch, [])
    stream = engine.create_stream(hotwords='热词 测试')
    assert isinstance(stream, SenseVoiceSherpaStream)

    int_audio = np.zeros(16, dtype=np.int16)
    stream.accept_waveform(16000, int_audio)
    fed_rate, fed_audio = stream.internal_stream.accepted[0]
    assert fed_rate == 16000
    assert fed_audio.dtype == np.float32


def test_decode_task_language_hint_is_ignored_without_error(monkeypatch):
    """任务级 language 与构造期语言不同时仅提示忽略，不影响结果。"""
    engine = _make_engine(monkeypatch, [REAL_FIXTURES['zh']], language='auto')
    stream = engine.create_stream()

    engine.decode_stream(stream, context='上下文', language='chinese')
    assert stream.result.text == REAL_FIXTURES['zh']['text']
    assert stream.result.language == 'zh'


def test_cleanup_releases_recognizer(monkeypatch):
    engine = _make_engine(monkeypatch, [])
    engine.cleanup()
    assert engine.recognizer is None


# ---------------------------------------------------------------------------
# E. TaskPipeline 端到端文件契约（真实引擎 + 桩内核）
# ---------------------------------------------------------------------------

def _audio(seconds: float) -> bytes:
    return np.zeros(int(seconds * AudioFormat.SAMPLE_RATE), dtype=np.float32).tobytes()


class _IdentityFormatter:
    def format(self, text):
        return text


def test_pipeline_two_segment_file_contract(monkeypatch):
    """真实引擎 + 真实 TaskPipeline：文件双段拼接到 is_final=True 契约成立。"""
    from config_server import ServerConfig
    from core.server.schema import Task
    from core.server.state import WorkerState
    from core.server.worker.pipeline import TaskPipeline

    zh = REAL_FIXTURES['zh']
    first_half = dict(text=''.join(zh['tokens'][:4]), lang=zh['lang'],
                      tokens=zh['tokens'][:4], timestamps=zh['timestamps'][:4])
    second_half = dict(text=''.join(zh['tokens'][4:]), lang=zh['lang'],
                       tokens=zh['tokens'][4:], timestamps=zh['timestamps'][4:])
    engine = _make_engine(monkeypatch, [first_half, second_half])
    monkeypatch.setattr(ServerConfig, 'format_num', False)
    monkeypatch.setattr(ServerConfig, 'format_spell', False)

    pipeline = TaskPipeline(engine, state=WorkerState())
    merger = ReorderMerger()
    merger._formatter = _IdentityFormatter()

    asyncio.run(merger.ingest(pipeline.process_segment(Task(
        'file', _audio(5.0), 0.0, 0.0, 'sherpa-e2e', 'socket', False, 0.0, 0.0,
        language='chinese', seq_no=0,
    ))))
    result = asyncio.run(merger.ingest(pipeline.process_segment(Task(
        'file', _audio(5.0), 5.0, 0.0, 'sherpa-e2e', 'socket', True, 0.0, 0.0,
        language='chinese', seq_no=1,
    ))))[-1]

    assert result.is_final is True
    assert result.text_accu == zh['text']
    assert len(result.tokens) == len(result.timestamps)
    assert "".join(result.tokens) == result.text_accu


def test_pipeline_empty_file_skips_inference(monkeypatch):
    """空音频（0 样本）不进解码直接返回空终态结果。"""
    from config_server import ServerConfig
    from core.server.schema import Task
    from core.server.state import WorkerState
    from core.server.worker.pipeline import TaskPipeline

    engine = _make_engine(monkeypatch, [])
    monkeypatch.setattr(ServerConfig, 'format_num', False)
    monkeypatch.setattr(ServerConfig, 'format_spell', False)
    pipeline = TaskPipeline(engine, state=WorkerState())
    merger = ReorderMerger()
    merger._formatter = _IdentityFormatter()

    result = asyncio.run(merger.ingest(pipeline.process_segment(Task(
        'file', b'', 0.0, 0.0, 'sherpa-empty', 'socket', True, 0.0, 0.0,
        seq_no=0,
    ))))[-1]

    assert result.is_final is True
    assert result.text_accu == ''
    assert result.tokens == []
    assert result.timestamps == []


# ---------------------------------------------------------------------------
# F. ModelLoader 能力判定：不加载外置标点与对齐器
# ---------------------------------------------------------------------------

def test_model_loader_skips_external_punc_and_aligner(monkeypatch):
    from config_server import ServerConfig
    from core.server.engines.sensevoice_sherpa.asr_engine import SenseVoiceSherpaEngine
    from core.server.worker.model_loader import ModelLoader

    _install_sherpa_stub(monkeypatch, [])
    monkeypatch.setattr(ServerConfig, 'model_type', 'sensevoice_sherpa')

    loader = ModelLoader()
    loader.load()
    try:
        assert isinstance(loader.recognizer, SenseVoiceSherpaEngine)
        assert loader.punc_model is None
        assert loader.aligner is None
        assert loader.aligner_status == 'native'
    finally:
        loader.cleanup()
