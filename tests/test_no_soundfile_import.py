"""生产不变量：导入服务端引擎不得加载 soundfile / pydub / srt。

四个引擎的 Worker 只经 ffmpeg 子进程解码获得内存 ndarray 音频；离线文件解码
入口（audio.py / transcribe(audio_file)）已删除。本测试在全新子进程中真实导入
各引擎 inference 包及两个 GGUF 适配器，并用 sys.meta_path 阻断器把任何禁用库
导入尝试直接炸红，防止离线解码面和未声明字幕依赖回流。
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

INFERENCE_PACKAGES = (
    "core.server.engines.qwen_asr_gguf.inference",
    "core.server.engines.force_aligner_gguf.inference",
    "core.server.engines.sensevoice_onnx.inference",
    "core.server.engines.fun_asr_gguf.inference",
)
ENGINE_MODULES = (
    "core.server.engines.qwen_asr_gguf.asr_engine",
    "core.server.engines.force_aligner_gguf.align_engine",
)

# 导入链必需但与音频解码无关的重依赖；验证/CI 环境不安装它们，缺失时以最小
# stub 兜住导入期的属性读取（stub 集与 tests/test_llama_binding.py 已验证的一致）。
# soundfile / pydub / srt 绝不允许进此清单——它们由阻断器拦截。
_PROBE = """
import ctypes
import importlib
import sys
import types
from pathlib import Path

sys.path.insert(0, {root!r})

# llama.py 模块级 init() 会校验并加载 llama.cpp 动态库；导入不变量测试不加载
# 任何原生库，按 tests/test_llama_binding.py 已验证的方式拦截目录/文件检查与 CDLL。
_BUILD_DIR = Path({root!r}) / "core/server/engines/llama/bin"
_LIB_DIR = _BUILD_DIR / "b10621"
if sys.platform == "win32":
    _REQUIRED = ("ggml.dll", "ggml-base.dll", "llama.dll")
elif sys.platform == "darwin":
    _REQUIRED = ("libggml.dylib", "libggml-base.dylib", "libllama.dylib")
else:
    _REQUIRED = ("libggml.so", "libggml-base.so", "libllama.so")

_orig_is_dir, _orig_is_file = Path.is_dir, Path.is_file


def _is_dir(path):
    if path == _LIB_DIR:
        return True
    return _orig_is_dir(path)


def _is_file(path):
    if path.parent == _LIB_DIR and path.name in _REQUIRED:
        return True
    return _orig_is_file(path)


Path.is_dir = _is_dir
Path.is_file = _is_file


class _FakeFunction:
    argtypes = None
    restype = None

    def __call__(self, *args):
        return None


class _FakeLibrary:
    def __init__(self, path):
        self.__file__ = path
        self._functions = {{}}

    def __getattr__(self, name):
        if name not in self._functions:
            self._functions[name] = _FakeFunction()
        return self._functions[name]


ctypes.CDLL = _FakeLibrary
_orig_chdir = None


def _chdir(path):
    return None  # 假库目录不存在，跳过 init() 的临时目录切换


import os
os.chdir = _chdir

_STUB_SPECS = {{
    "gguf": {{
        "GGML_QUANT_SIZES": {{}},
        "GGMLQuantizationType": None,
    }},
    "gguf.constants": {{
        "GGML_QUANT_SIZES": {{}},
        "GGMLQuantizationType": None,
    }},
    "onnxruntime": {{
        "InferenceSession": None,
        "get_available_providers": lambda: [],
    }},
    "sentencepiece": {{
        "SentencePieceProcessor": None,
    }},
    "pypinyin": {{
        "pinyin": None,
        "Style": None,
    }},
}}

for name, attrs in _STUB_SPECS.items():
    try:
        importlib.import_module(name)
    except ImportError:
        module = types.ModuleType(name)
        for attr, value in attrs.items():
            setattr(module, attr, value if value is not None else type(attr, (), {{}}))
        sys.modules[name] = module

class _ForbiddenAudioImportBlocker:
    \"\"\"任何对 soundfile / pydub 的导入尝试直接失败，令生产导入链当场炸红。\"\"\"

    _FORBIDDEN = ("soundfile", "pydub", "srt")

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self._FORBIDDEN:
            raise ImportError(f"生产引擎导入链出现被禁用的音频解码库: {{fullname}}")
        return None


sys.meta_path.insert(0, _ForbiddenAudioImportBlocker())

importlib.import_module({package!r})

assert "soundfile" not in sys.modules, "生产引擎加载了 soundfile"
assert "pydub" not in sys.modules, "生产引擎加载了 pydub"
assert "srt" not in sys.modules, "生产引擎加载了未声明依赖 srt"
print("import-ok")
"""


@pytest.mark.parametrize("package", (*INFERENCE_PACKAGES, *ENGINE_MODULES))
def test_engine_import_does_not_load_forbidden_audio_or_subtitle_dependencies(package):
    result = subprocess.run(
        [sys.executable, "-c", _PROBE.format(root=str(REPO_ROOT), package=package)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"导入 {package} 时 soundfile/pydub 不变量被破坏:\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
