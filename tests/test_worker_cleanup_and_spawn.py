# coding: utf-8
"""
Worker 启动/退出次级隐患修复回归测试。

覆盖四处修复：
1. ModelLoader.load() 不再无条件 import sherpa_onnx（模拟模块缺失环境）；
2. DisplayReporter(verbose=False) 不创建后台线程，print/stop 安全空操作；
3. qwen_asr_gguf.shutdown() / force_aligner_gguf.cleanup() 显式释放
   encoder (ONNX session) 与 embedding_table (memmap)；
4. start_server.py __main__ 入口在 freeze_support 之后设置 spawn 启动方式
   （先以 get_start_method(allow_none=True) 检查，未设置才设置）。
"""
import ast
import ctypes
import multiprocessing
import os
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from core.server.engines.base import EngineCapabilities
from tests import test_llama_binding as binding_fixture

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_parent_probe_worker(queue_in, parent_alive):
    from core.server.worker import task_handler as task_handler_module
    from core.server.worker.task_handler import TaskHandler
    from core.server.state import WorkerState

    task_handler_module.parent_process = lambda: SimpleNamespace(
        is_alive=lambda: parent_alive
    )
    TaskHandler(queue_in, SimpleNamespace(), [], WorkerState()).loop()


def test_idle_worker_stays_alive_while_parent_is_alive_and_exits_when_dead():
    ctx = multiprocessing.get_context("spawn")

    alive_queue = ctx.Queue()
    alive_worker = ctx.Process(
        target=_run_parent_probe_worker, args=(alive_queue, True)
    )
    alive_worker.start()
    time.sleep(0.3)
    assert alive_worker.is_alive()
    alive_queue.put(None)
    alive_worker.join(3)
    assert alive_worker.exitcode == 0
    alive_queue.close()

    dead_queue = ctx.Queue()
    dead_worker = ctx.Process(
        target=_run_parent_probe_worker, args=(dead_queue, False)
    )
    dead_worker.start()
    dead_worker.join(3)
    assert dead_worker.exitcode == 0
    dead_queue.close()


def test_process_manager_stop_closes_backlogged_real_input_queue():
    ctx = multiprocessing.get_context("spawn")
    queue_in = ctx.Queue()
    exited_worker = ctx.Process(target=os._exit, args=(0,))
    exited_worker.start()
    exited_worker.join(3)
    assert exited_worker.exitcode == 0

    queue_in.put(b"pcm" * (16 * 1024 * 1024))
    from core.server.worker.process_manager import ProcessManager

    manager = ProcessManager(SimpleNamespace(
        state=SimpleNamespace(queue_in=queue_in, punc_model=None)
    ))
    manager._processes = [exited_worker]
    manager._worker_queue_in = queue_in
    manager.is_alive = True

    started = time.monotonic()
    manager.stop()
    assert time.monotonic() - started < 2
    assert queue_in._joincancelled
    assert queue_in._closed


@pytest.fixture
def llama_backed_engines(monkeypatch):
    """假 gguf/onnxruntime/srt/pypinyin 与假原生库下导入引擎包的真实类"""
    binding_fixture._mock_gguf_import(monkeypatch)
    monkeypatch.setitem(sys.modules, "srt", types.ModuleType("srt"))
    pypinyin = types.ModuleType("pypinyin")
    pypinyin.pinyin, pypinyin.Style = None, None
    monkeypatch.setitem(sys.modules, "pypinyin", pypinyin)
    binding_fixture._mock_library_directory(
        monkeypatch, exists=True, present_files=set(binding_fixture._required_library_names()),
    )
    with monkeypatch.context() as loader:
        loader.setattr(ctypes, "CDLL", binding_fixture._FakeLibrary)
        loader.setattr("os.chdir", lambda path: None)
        from core.server.engines.qwen_asr_gguf.inference.asr import QwenASREngine
        from core.server.engines.force_aligner_gguf.align_engine import QwenForceAligner
        from core.server.engines.fun_asr_gguf.inference.display import DisplayReporter
        return QwenASREngine, QwenForceAligner, DisplayReporter


class _FakeRecognizer:
    """自带标点与时间戳能力的假引擎：load() 无需再挂载插件模型"""

    capabilities = [EngineCapabilities.ASR, EngineCapabilities.PUNC, EngineCapabilities.TIMESTAMPS]


def test_model_loader_load_without_sherpa_onnx(monkeypatch):
    """无 sherpa_onnx 环境下选择非 sherpa 引擎不应因模块级 import 失败"""
    from core.server.worker import model_loader as model_loader_module

    created = []
    monkeypatch.setattr(
        model_loader_module.Config,
        "model_type",
        "test-engine",
    )
    monkeypatch.setattr(
        model_loader_module.EngineFactory,
        "create_asr_engine",
        lambda model_type: created.append(model_type) or _FakeRecognizer(),
    )
    # sys.modules 中置 None 模拟「环境里根本没有 sherpa_onnx」：import 直接 ImportError
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    loader = model_loader_module.ModelLoader()

    loader.load()  # 修复前此处抛 ImportError

    assert created == ["test-engine"]
    assert isinstance(loader.recognizer, _FakeRecognizer)


def test_display_reporter_silent_mode_has_no_thread(llama_backed_engines, capsys):
    """verbose=False 不创建后台线程；print/stream/set_segment/stop 均安全空操作"""
    (_, _, DisplayReporter) = llama_backed_engines

    silent = DisplayReporter(verbose=False)
    assert silent.thread is None

    silent.print("hello")
    silent.print("hello", force=True)
    silent.stream("world")
    silent.set_segment(1, 2)
    silent.stop()
    silent.stop()

    assert silent.thread is None
    captured = capsys.readouterr()
    assert captured.out == ""

    # verbose=True 行为不回退：仍创建并启动后台线程，stop 后退出
    verbose = DisplayReporter(verbose=True)
    assert verbose.thread is not None
    verbose.stop()
    assert not verbose.thread.is_alive()


def _make_memmap_table(tmp_path):
    """构造带真实 memmap 底层的 embedding 表，返回 (表, mmap 句柄)"""
    path = tmp_path / "fake_llm.gguf"
    path.write_bytes(bytes(128))
    raw = np.memmap(path, mode="r", dtype=np.float32, shape=(4, 4))
    return SimpleNamespace(raw_data=raw), raw._mmap


def test_qwen_asr_engine_shutdown_releases_encoder_and_memmap(llama_backed_engines, tmp_path):
    """shutdown 显式释放 ctx/model/encoder 与 embedding 表 memmap"""
    (QwenASREngine, _, _) = llama_backed_engines

    engine = QwenASREngine.__new__(QwenASREngine)  # 绕过真实模型初始化
    engine.verbose = False
    engine.ctx = SimpleNamespace()
    engine.model = SimpleNamespace(n_embd=4)
    engine.aligner = None
    engine.encoder = SimpleNamespace(sess_fe=SimpleNamespace(), sess_be=SimpleNamespace())
    engine.embedding_table, mmap_obj = _make_memmap_table(tmp_path)

    encoder_ref = engine.encoder
    engine.shutdown()

    assert engine.ctx is None
    assert engine.model is None
    assert engine.encoder is None
    assert encoder_ref.sess_fe is None
    assert encoder_ref.sess_be is None
    assert engine.embedding_table is None
    assert mmap_obj.closed


def test_force_aligner_cleanup_releases_encoder_and_memmap(llama_backed_engines, tmp_path):
    """cleanup 除 ctx/model 外还释放 encoder (ONNX session) 与 embedding 表 memmap"""
    (_, QwenForceAligner, _) = llama_backed_engines

    aligner = QwenForceAligner.__new__(QwenForceAligner)
    embedding_table, mmap_obj = _make_memmap_table(tmp_path)
    engine_snapshot = SimpleNamespace(
        ctx=SimpleNamespace(),
        model=SimpleNamespace(),
        encoder=SimpleNamespace(sess_fe=SimpleNamespace(), sess_be=SimpleNamespace()),
        embedding_table=embedding_table,
    )
    aligner.engine = engine_snapshot

    aligner.cleanup()

    assert aligner.engine is None
    assert not hasattr(engine_snapshot, "ctx")
    assert not hasattr(engine_snapshot, "model")
    assert not hasattr(engine_snapshot, "encoder")
    assert not hasattr(engine_snapshot, "embedding_table")
    assert mmap_obj.closed


def _main_block_statements(source):
    """提取 start_server.py 的 if __name__ == '__main__' 顶层语句列表"""
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and any(
                isinstance(c, ast.Constant) and c.value == "__main__"
                for c in test.comparators
            )
        ):
            return node.body
    return None


def _collect_calls(stmts):
    """收集块内全部调用为 (函数名, Call 节点, 顶层语句序号)"""
    found = []
    for index, stmt in enumerate(stmts):
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                found.append((name, node, index))
    return found


def test_start_server_main_sets_spawn_after_freeze_support():
    """__main__ 入口在 freeze_support 之后以 get_start_method(allow_none=True) 守卫设置 spawn"""
    source = (REPO_ROOT / "start_server.py").read_text("utf-8")
    stmts = _main_block_statements(source)
    assert stmts is not None, "start_server.py 缺少 __main__ 入口块"

    calls = _collect_calls(stmts)
    freeze_indexes = [i for name, _, i in calls if name == "freeze_support"]
    set_calls = [(node, i) for name, node, i in calls if name == "set_start_method"]
    get_calls = [(node, i) for name, node, i in calls if name == "get_start_method"]

    assert freeze_indexes, "缺少 freeze_support() 调用"
    assert set_calls, "__main__ 入口未设置 multiprocessing 启动方式"
    assert get_calls, "设置前未检查 get_start_method(allow_none=True)"
    assert all(i > max(freeze_indexes) for _, i in set_calls), \
        "set_start_method 必须在 freeze_support() 之后"

    set_node = set_calls[0][0]
    assert [arg.value for arg in set_node.args if isinstance(arg, ast.Constant)] == ["spawn"]

    get_node = get_calls[0][0]
    keywords = {kw.arg: kw.value for kw in get_node.keywords}
    allow_none = keywords.get("allow_none")
    assert isinstance(allow_none, ast.Constant) and allow_none.value is True
