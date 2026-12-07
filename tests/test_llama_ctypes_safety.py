# coding: utf-8
"""
llama.py ctypes 层内存安全与参数边界测试。

不依赖真实 libllama.so：复用 test_llama_binding.py 的 mock 契约
（假库目录 + _FakeLibrary + mock os.chdir），在此独立实现一份精简版，
避免与卡 3 计划清理的 audio stub 产生并行冲突。

覆盖面：
- decode_token 生命周期：token_arr 强引用须存活至 llama_decode 返回（UAF 回归）；
- get_one_batch / LlamaModel.token_bos 已删除；
- init() 在 bind_llama_lib 抛异常时仍恢复进程 cwd；
- LlamaBatch.set_embd 拒绝错 dtype / 错维度 / pos 越界；
- force_aligner aligner.py 不再出现硬编码 1024 / 152064。
"""
import ctypes
import importlib
import os
import sys
import types
import weakref
from pathlib import Path

import numpy as np
import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
LLAMA_PACKAGE = "core.server.engines.llama"
LLAMA_MODULE = f"{LLAMA_PACKAGE}.llama"
LLAMA_MODULE_PATH = REPO_ROOT / "core/server/engines/llama/llama.py"
# 与 test_llama_binding.py 同一约定：构建版本目录硬编码 b10621
BUILD_DIR = LLAMA_MODULE_PATH.parent / "bin" / "b10621"
FORCE_ALIGNER_SOURCE = (
    REPO_ROOT / "core/server/engines/force_aligner_gguf/inference/aligner.py"
)


def _required_library_names():
    if sys.platform == "win32":
        return ("ggml.dll", "ggml-base.dll", "llama.dll")
    if sys.platform == "darwin":
        return ("libggml.dylib", "libggml-base.dylib", "libllama.dylib")
    return ("libggml.so", "libggml-base.so", "libllama.so")


def _clear_binding_imports():
    prefixes = (
        LLAMA_PACKAGE,
        "core.server.engines.qwen_asr_gguf",
        "core.server.engines.force_aligner_gguf",
        "core.server.engines.fun_asr_gguf",
    )
    for name in tuple(sys.modules):
        if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes):
            del sys.modules[name]


def _mock_gguf_import(monkeypatch):
    gguf = types.ModuleType("gguf")
    constants = types.ModuleType("gguf.constants")
    constants.GGML_QUANT_SIZES = {}
    constants.GGMLQuantizationType = type("GGMLQuantizationType", (), {})
    monkeypatch.setitem(sys.modules, "gguf", gguf)
    monkeypatch.setitem(sys.modules, "gguf.constants", constants)
    monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))


def _mock_library_directory(monkeypatch, *, exists, present_files):
    original_is_dir = Path.is_dir
    original_is_file = Path.is_file

    def is_dir(path):
        if path == BUILD_DIR:
            return exists
        return original_is_dir(path)

    def is_file(path):
        if path.parent == BUILD_DIR and path.name in _required_library_names():
            return path.name in present_files
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(Path, "is_file", is_file)


class _FakeFunction:
    argtypes = None
    restype = None

    def __call__(self, *args):
        return None


class _FakeLibrary:
    def __init__(self, path):
        self.__file__ = path
        self._functions = {}

    def __getattr__(self, name):
        if name not in self._functions:
            self._functions[name] = _FakeFunction()
        return self._functions[name]


def _import_llama_module(monkeypatch):
    """以假库环境导入 core.server.engines.llama.llama（模块级 init() 走 mock 路径）。"""
    _clear_binding_imports()
    _mock_gguf_import(monkeypatch)
    _mock_library_directory(
        monkeypatch, exists=True, present_files=set(_required_library_names()),
    )
    monkeypatch.setattr(ctypes, "CDLL", lambda path: _FakeLibrary(path))
    monkeypatch.setattr(os, "chdir", lambda path: None)
    return importlib.import_module(LLAMA_MODULE)


class _FakeBatchStruct:
    """模拟 llama_batch 的内存布局。

    pos / embd 物理缓冲按 8 倍容量放大：使基线（无参数校验）的越界
    memmove 落在合法内存内，红验表现为断言失败而非进程崩溃。
    """

    def __init__(self, n_tokens_max, embd_dim):
        self.n_tokens = 0
        self.embd = (ctypes.c_float * (n_tokens_max * embd_dim * 8 + 64))()
        self.pos = (ctypes.c_int32 * (n_tokens_max * 8 + 64))()
        self.n_seq_id = [0] * (n_tokens_max * 8 + 64)
        self.seq_id = [[0] for _ in range(n_tokens_max * 8 + 64)]
        self.logits = [0] * (n_tokens_max * 8 + 64)


def _install_fake_batch_init(monkeypatch, mod):
    """替换 llama_batch_init，返回可查看已创建假 struct 的字典。"""
    made = {}

    def fake_init(n_tokens, embd_dim, n_seq_max):
        struct = _FakeBatchStruct(n_tokens, embd_dim)
        made["struct"] = struct
        return struct

    monkeypatch.setattr(mod, "llama_batch_init", fake_init)
    return made


def test_decode_token_keeps_token_array_alive_during_decode(monkeypatch):
    """decode_token 期间 token_arr 必须存活：llama_batch_get_one 只登记裸指针。"""
    mod = _import_llama_module(monkeypatch)

    # 绕过 __init__（依赖真实库调用），仅铺设 decode_token 用到的字段
    ctx = object.__new__(mod.LlamaContext)
    ctx.ptr = ctypes.c_void_p(0x51)
    ctx.model = object()

    captured = {}

    def fake_get_one(arr, n):
        captured["weak"] = weakref.ref(arr)
        captured["value"] = arr[0]
        return "sentinel-batch"

    def fake_decode(ctx_ptr, batch):
        arr = captured["weak"]()
        assert arr is not None, (
            "token_arr 在 llama_decode 执行期间已被回收，构成原生层 Use-After-Free"
        )
        assert arr[0] == captured["value"], "token_arr 在 decode 期间内容被覆写"
        assert batch == "sentinel-batch"
        return 0

    monkeypatch.setattr(mod, "llama_batch_get_one", fake_get_one)
    monkeypatch.setattr(mod, "llama_decode", fake_decode)

    assert ctx.decode_token(42) == 0


def test_get_one_batch_and_token_bos_removed(monkeypatch):
    """get_one_batch 与死方法 token_bos 应已删除（token_bos 引用了从未绑定的 llama_vocab_bos）。"""
    mod = _import_llama_module(monkeypatch)
    assert not hasattr(mod, "get_one_batch")
    assert not hasattr(mod.LlamaModel, "token_bos")
    source = LLAMA_MODULE_PATH.read_text(encoding="utf-8")
    assert "def get_one_batch" not in source
    assert "def token_bos" not in source


def test_init_restores_cwd_when_bind_fails(monkeypatch, tmp_path):
    """bind_llama_lib 抛异常时，init() 仍须把进程 cwd 恢复为进入前的目录。"""
    # 在 _import_llama_module 临时 mock 掉 chdir 之前，先留存真实引用与原 PATH
    real_chdir = os.chdir
    path_before = os.environ["PATH"]
    mod = _import_llama_module(monkeypatch)
    monkeypatch.setattr(os, "chdir", real_chdir)
    monkeypatch.setitem(os.environ, "PATH", path_before)

    fake_lib_dir = tmp_path / "bin" / "b10621"
    fake_lib_dir.mkdir(parents=True)
    monkeypatch.setattr(mod, "_llama_lib_dir", lambda: fake_lib_dir)

    def _boom():
        raise RuntimeError("模拟 bind_llama_lib 失败")

    monkeypatch.setattr(mod, "bind_llama_lib", _boom)

    cwd_before = Path.cwd()
    with pytest.raises(RuntimeError):
        mod.init()
    assert Path.cwd() == cwd_before, "init() 在 bind_llama_lib 异常后未恢复进程 cwd"


def test_set_embd_rejects_non_float32(monkeypatch):
    mod = _import_llama_module(monkeypatch)
    _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.zeros((2, 512), dtype=np.int32)
    with pytest.raises(ValueError):
        batch.set_embd(data)


def test_set_embd_rejects_wrong_embd_dim(monkeypatch):
    mod = _import_llama_module(monkeypatch)
    _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.zeros((2, 256), dtype=np.float32)
    with pytest.raises(ValueError):
        batch.set_embd(data)


def test_set_embd_rejects_non_2d_data(monkeypatch):
    mod = _import_llama_module(monkeypatch)
    _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.zeros(8, dtype=np.float32)
    with pytest.raises(ValueError):
        batch.set_embd(data)


def test_set_embd_rejects_non_int32_pos(monkeypatch):
    mod = _import_llama_module(monkeypatch)
    _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.zeros((2, 512), dtype=np.float32)
    pos = np.zeros(8, dtype=np.float64)
    with pytest.raises(ValueError):
        batch.set_embd(data, pos=pos)


def test_set_embd_rejects_pos_overflow(monkeypatch):
    mod = _import_llama_module(monkeypatch)
    _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.zeros((2, 512), dtype=np.float32)
    pos = np.zeros(16, dtype=np.int32)  # size=16 > n_tokens_max=8
    with pytest.raises(ValueError):
        batch.set_embd(data, pos=pos)


def test_set_embd_accepts_valid_embedding_batch(monkeypatch):
    """正常注入路径回归：float32 [n, dim] + int32 多平面 pos（红验不适用，基线本就支持）。"""
    mod = _import_llama_module(monkeypatch)
    made = _install_fake_batch_init(monkeypatch, mod)
    batch = mod.LlamaBatch(8, embd_dim=512)
    data = np.arange(2 * 512, dtype=np.float32).reshape(2, 512)
    pos_arr = np.array([0, 1, 0, 1, 0, 1, 0, 1], dtype=np.int32)  # Qwen3 风格 4*n 平面
    batch.set_embd(data, pos=pos_arr)
    struct = made["struct"]
    assert batch.n_tokens == 2
    embd_back = np.frombuffer(struct.embd, dtype=np.float32, count=2 * 512).reshape(2, 512)
    assert np.array_equal(embd_back, data)
    pos_back = np.frombuffer(struct.pos, dtype=np.int32, count=8)
    assert np.array_equal(pos_back, pos_arr)
    assert struct.n_seq_id[0] == 1 and struct.seq_id[0][0] == 0
    assert struct.logits[0] == 0 and struct.logits[1] == 1


def test_force_aligner_uses_dynamic_dims():
    """force_aligner aligner.py 不再硬编码 embd 1024 与词表 152064。"""
    source = FORCE_ALIGNER_SOURCE.read_text(encoding="utf-8")
    assert "embd_dim=1024" not in source
    assert "152064" not in source
    assert "embd_dim=self.model.n_embd" in source
    # logits 只按需切片前 4000 项，不依赖词表维度
    assert "np.argmax(logits_ptr[:4000])" in source
