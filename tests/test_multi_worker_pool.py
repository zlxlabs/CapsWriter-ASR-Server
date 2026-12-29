# coding: utf-8
"""卡4：多 Worker 进程池（CW_NUM_WORKERS）+ 父进程 mic 优先调度 + /health 池状态。

覆盖面：
1. CW_NUM_WORKERS / CW_MAX_INFLIGHT_SEGMENTS 配置解析与非法值 fail-fast
   （隔离 exec 加载，严禁 reload(config_server)）；
2. TaskDispatcher：mic 优先插队、跨任务公平轮转、失活/终态任务段
   派发前丢弃、close() 下游满时有界返回不死锁；
3. 真实 3-Worker 进程池端到端：并行加速 + ReorderMerger 有序合并 + 文件契约、
   满载 file 期间 mic 插队、启动期死亡 fail-fast、运行期 SIGKILL 触发
   /health 503 与 monitor 全局 fail-fast、stop() 回收全池无孤儿进程。
"""
from __future__ import annotations

import asyncio
import functools
import importlib.util
import inspect
import json
import multiprocessing
import os
import queue
import signal
import struct
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import pytest

import config_server
from config_server import ServerConfig
from core.server.dispatcher import TaskDispatcher
from core.server.schema import Task
from core.server.state import ServerState, make_task_key
from core.server.worker import start_worker
from core.server.worker.process_manager import ProcessManager
from core.server.worker.task_handler import TaskHandler
from core.server.worker.worker import RecognizerWorker
from tests.harness.fake_engine import ProgrammableFakeEngine
from tests.harness.worker import IpcRecords

ORIGINAL_SERVER_CONFIG = config_server.ServerConfig

# --------------------------------------------------------- 配置解析（隔离加载）


def _load_config_isolated():
    """把 config_server 源码 exec 到独立临时 module（不触碰 sys.modules）。

    环境变量在 exec（类体求值）时读取；调用方先用 monkeypatch.setenv/
    delenv 固定环境，再调用本函数。严禁对 config_server 做模块级 reload。
    """
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated_multi_worker", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_num_workers_defaults_to_one_and_reads_env(monkeypatch):
    monkeypatch.delenv("CW_NUM_WORKERS", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.num_workers == 1
    # 零破坏：默认单 Worker 时在途段上限仍为 4
    assert cfg.ServerConfig.max_inflight_segments == 4

    monkeypatch.setenv("CW_NUM_WORKERS", "4")
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.num_workers == 4


@pytest.mark.parametrize("bad", ["0", "-2", "abc", "1.5"])
def test_num_workers_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("CW_NUM_WORKERS", bad)
    with pytest.raises(ValueError):
        _load_config_isolated()


@pytest.mark.parametrize("workers,inflight", [(1, 4), (4, 8), (10, 20), (20, 32)])
def test_max_inflight_scales_with_workers(monkeypatch, workers, inflight):
    monkeypatch.setenv("CW_NUM_WORKERS", str(workers))
    monkeypatch.delenv("CW_MAX_INFLIGHT_SEGMENTS", raising=False)
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.max_inflight_segments == inflight


def test_max_inflight_explicit_override_wins(monkeypatch):
    monkeypatch.setenv("CW_NUM_WORKERS", "10")
    monkeypatch.setenv("CW_MAX_INFLIGHT_SEGMENTS", "6")
    cfg = _load_config_isolated()
    assert cfg.ServerConfig.max_inflight_segments == 6


@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_max_inflight_rejects_invalid(monkeypatch, bad):
    monkeypatch.delenv("CW_NUM_WORKERS", raising=False)
    monkeypatch.setenv("CW_MAX_INFLIGHT_SEGMENTS", bad)
    with pytest.raises(ValueError):
        _load_config_isolated()


# ------------------------------------------------------------- TaskDispatcher


class GatedQueue:
    """Expose a failed dispatch attempt before the test opens the queue."""

    def __init__(self):
        self.gate = threading.Event()
        self.attempted = threading.Event()
        self._items = []
        self._lock = threading.Lock()

    def put(self, item, block=True, timeout=None):
        if not self.gate.is_set():
            self.attempted.set()
            if not block or not self.gate.wait(timeout):
                raise queue.Full()
        with self._lock:
            self._items.append(item)

    def snapshot(self):
        with self._lock:
            return list(self._items)

    def drain(self):
        with self._lock:
            items, self._items = self._items, []
            return items


def make_pool_task(label: str, source: str = "file", *, socket_id: str | None = None,
                   owner_kind: str = "ws") -> Task:
    return Task(
        type=source,
        data=label.encode(),
        offset=0.0,
        overlap=0.0,
        task_id=label,
        socket_id=f"socket-{label}" if socket_id is None else socket_id,
        is_final=False,
        time_start=0.0,
        time_submit=0.0,
        owner_kind=owner_kind,
    )


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_dispatcher_mic_jumps_queued_file_segments():
    downstream = GatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        dispatcher.put(make_pool_task("mic-a", "mic"))
        assert downstream.attempted.wait(1)
        dispatcher.put(make_pool_task("file-b1"))
        dispatcher.put(make_pool_task("file-b2"))
        dispatcher.put(make_pool_task("mic-c", "mic"))
        downstream.gate.set()
        assert _wait_until(lambda: len(downstream.snapshot()) == 4)
        order = [t.data.decode() for t in downstream.drain()]
        # mic-c 是后到的 mic 段，仍严格抢先排队中的 file 段
        assert order == ["mic-a", "mic-c", "file-b1", "file-b2"]
    finally:
        dispatcher.close()


def test_dispatcher_file_tasks_round_robin():
    downstream = GatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        dispatcher.put(make_pool_task("ta1"))
        assert downstream.attempted.wait(1)
        for label in ("tb1", "tc1", "ta2", "tb2", "tc2"):
            dispatcher.put(make_pool_task(label))
        downstream.gate.set()
        assert _wait_until(lambda: len(downstream.snapshot()) == 6)
        order = [t.data.decode() for t in downstream.drain()]
        assert order == ["ta1", "tb1", "tc1", "ta2", "tb2", "tc2"]
    finally:
        dispatcher.close()


def test_dispatcher_drops_terminal_and_deactivated_segments():
    state = SimpleNamespace(tasks={
        make_task_key('ws', 'task-done', 'socket-task-done'):
            SimpleNamespace(status='DONE'),
        make_task_key('ws', 'task-live', 'socket-task-live'):
            SimpleNamespace(status='RECEIVING'),
        make_task_key('ws', 'task-gone', 'socket-gone'):
            SimpleNamespace(status='RECEIVING'),
        make_task_key('http', 'job-gone'):
            SimpleNamespace(status='RECEIVING'),
    })
    downstream = GatedQueue()
    dispatcher = TaskDispatcher(
        downstream,
        state=state,
        sockets_id=["socket-task-live", "socket-task-done"],
        active_http_jobs=["job-live"],
    )
    try:
        dispatcher.put(make_pool_task("task-done", socket_id="socket-task-done"))
        dispatcher.put(make_pool_task("task-gone", socket_id="socket-gone"))
        dispatcher.put(make_pool_task(
            "job-gone", owner_kind="http", socket_id=""))
        dispatcher.put(make_pool_task("task-live", socket_id="socket-task-live"))
        assert downstream.attempted.wait(1)
        downstream.gate.set()
        assert _wait_until(lambda: len(downstream.snapshot()) == 1)
        drained = [t.data.decode() for t in downstream.drain()]
        assert drained == ["task-live"]
    finally:
        dispatcher.close()


def test_dispatcher_close_bounded_when_downstream_full():
    downstream = multiprocessing.Queue(maxsize=1)
    downstream.put("占位")  # 填满下游，制造派发线程永远投不进去的现场
    dispatcher = TaskDispatcher(
        downstream,
        sockets_id=["socket-ta1", "socket-ta2"],
        active_http_jobs=[],
    )
    try:
        dispatcher.put(make_pool_task("ta1"))
        dispatcher.put(make_pool_task("ta2"))
        started = time.monotonic()
        dispatcher.close(num_sentinels=2)
        elapsed = time.monotonic() - started
    finally:
        pass
    assert elapsed < 4.0, f"close() 耗时 {elapsed:.2f}s，未在哨兵预算内有界返回"
    assert not dispatcher._thread.is_alive()
    # 下游仍只有占位项：缓冲段与哨兵都被丢弃，未污染下游
    assert downstream.get(timeout=1) == "占位"


def test_dispatcher_close_delivers_sentinels_and_is_idempotent():
    downstream = multiprocessing.Queue(maxsize=4)
    dispatcher = TaskDispatcher(downstream)
    dispatcher.close(num_sentinels=2)
    dispatcher.close()  # 幂等：重复 close 不抛错、不阻塞
    assert downstream.get(timeout=1) is None
    assert downstream.get(timeout=1) is None


def test_dispatcher_put_none_stops_dispatch_thread():
    downstream = GatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        dispatcher.put(make_pool_task("ta1"))
        dispatcher.put(None)
        assert _wait_until(lambda: not dispatcher._thread.is_alive())
        dispatcher.close(num_sentinels=1)  # 线程已停，close 仍要有界返回
    finally:
        downstream.gate.set()


# --------------------------------------------- Worker drain_batch 兼容与覆盖


class ListQueue:
    def __init__(self, items):
        self._items = list(items)

    def get(self, timeout=None):
        if not self._items:
            raise queue.Empty()
        return self._items.pop(0)

    def get_nowait(self):
        return self.get()


def test_task_handler_drain_batch_override_and_default(monkeypatch):
    tasks = [
        make_pool_task(f"ta{i}", socket_id="socket-ta1") for i in range(1, 4)
    ]
    handler = TaskHandler(
        ListQueue(tasks), SimpleNamespace(), drain_batch=1,
    )
    assert handler.drain_queue() is True
    assert len(handler.buffer) == 1

    monkeypatch.setattr(ServerConfig, "drain_batch", 2)
    handler_default = TaskHandler(ListQueue(tasks), SimpleNamespace())
    assert handler_default.drain_batch == 2  # None 沿用 Config.drain_batch
    assert handler_default.drain_queue() is True
    assert len(handler_default.buffer) == 2


def test_drain_batch_is_backward_compatible_trailing_optional():
    for func in (start_worker, RecognizerWorker.__init__, TaskHandler.__init__):
        param = list(inspect.signature(func).parameters.values())[-1]
        assert param.name == "drain_batch"
        assert param.default is None
        assert param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


def test_worker_start_payload_contains_only_queues_stdin_and_optional_drain(monkeypatch):
    """Stub and real start_worker consume the same queue-only spawn payload."""
    import sys

    from core.server.worker import process_manager as pm_module

    recorded = []

    class RecordingProcess:
        def __init__(self, *, target, args, kwargs=None, daemon=None):
            recorded.append((target, args, dict(kwargs or {})))
            self.pid = 4321
            self.daemon = daemon

        def start(self):
            return None

        def is_alive(self):
            return False

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: 0))
    monkeypatch.setattr(ServerConfig, "num_workers", 1)
    monkeypatch.setattr(pm_module, "Process", RecordingProcess)
    monkeypatch.setattr(ServerConfig, 'model_type', 'qwen_asr_mlx')
    monkeypatch.setattr(ServerConfig, 'drain_batch', 9)
    monkeypatch.setattr(pm_module, "check_model", lambda: None)

    def make_state():
        return ServerState(queue_in=object(), queue_out=object())

    manager = ProcessManager(SimpleNamespace(state=make_state()))
    manager._wait_for_models = lambda: None
    manager.start()

    assert len(recorded) == 1
    target, args, kwargs = recorded[0]
    assert target is start_worker
    assert kwargs == {}, f"单 Worker 不得传 drain_batch: {kwargs}"
    assert args == (manager._worker_queue_in, manager.app.state.queue_out, 0)
    assert isinstance(manager.app.state.queue_in, TaskDispatcher)
    assert args[0]._maxsize == 9
    manager.stop()

    # 多 Worker 路径必须仍显式传 drain_batch=1（单段取用不变式）
    monkeypatch.setattr(ServerConfig, "num_workers", 2)
    recorded.clear()
    pool = ProcessManager(SimpleNamespace(state=make_state()))
    pool._wait_for_models = lambda: None
    try:
        pool.start()
    finally:
        if pool._dispatcher is not None:
            pool._dispatcher.close()
            pool._dispatcher = None
    target, args, kwargs = recorded[0]
    assert target is start_worker
    assert kwargs == {"drain_batch": 1}
    assert args == (pool._worker_queue_in, pool.app.state.queue_out, 0)
    assert isinstance(pool.app.state.queue_in, TaskDispatcher)
    assert args[0]._maxsize == 1
    pool.stop()


# --------------------------------------------- 真实多 Worker 进程池端到端

POOL_NUM_WORKERS = 3
SEGMENT_DELAY_SECONDS = 0.4
GAN = "甲乙丙丁戊己庚辛壬癸"
POOL_ENGINE_OPTIONS = {"delay_seconds": SEGMENT_DELAY_SECONDS}


def make_pool_segment(task_id: str, seq_no: int, *, total: int, source: str = "file",
                      units: int = 1) -> Task:
    """首采样点编码 seq_no/10，供引擎按段序产出可排序的天干 token。

    units 控制段长（1600 采样点/档）：引擎按档位倍增解码延迟。
    """
    data = struct.pack("<f", seq_no / 10.0) + b"\x00" * (4 * (1600 * units - 1))
    return Task(
        type=source,
        data=data,
        offset=float(seq_no),
        overlap=0.0,
        task_id=task_id,
        socket_id=f"socket-{task_id}",
        is_final=seq_no == total - 1,
        time_start=0.0,
        time_submit=0.0,
        seq_no=seq_no,
    )


class PoolDelayEngine(ProgrammableFakeEngine):
    """每次解码固定延迟，跨进程记录时钟窗口并按段序产出天干 token。

    继承 ProgrammableFakeEngine 只为复用 capabilities（TIMESTAMPS，免对齐器）
    与 create_stream；decode_stream 整体重写，避免基类追加第二条调用记录。
    """

    def __init__(self, *, delay_seconds: float = 0.0, calls=None):
        super().__init__(supports_timestamps=True, calls=calls)
        self.delay_seconds = delay_seconds

    def decode_stream(self, stream, context=None, **kwargs):
        samples = stream.samples
        seq = min(int(round(float(samples[0]) * 10)), len(GAN) - 1)
        started = time.time()
        # 与基类同形：先记调用再延迟。t_end 由固定延迟推算（0.4s 窗口下
        # 调度抖动可忽略），保证父进程在解码开始时就能看到调用记录
        units = max(1, round(len(samples) / 1600))
        self.calls.append({
            "task_id": (context or "").rsplit("\x1eT7:", 1)[-1].split(":")[0],
            "start_sample": int(round(float(samples[0]) * stream.sample_rate)),
            "sample_count": int(len(samples)),
            "t_start": started,
            "t_end": started + self.delay_seconds * units,
        })
        if self.delay_seconds:
            time.sleep(self.delay_seconds * units)
        stream.result.text = GAN[seq]
        stream.result.tokens = [GAN[seq]]
        stream.result.timestamps = [0.0]
        return stream.result


def pool_fake_start_worker(
    queue_in, queue_out, stdin_fn,
    drain_batch=None, *, calls, options, startup_crash_index=None, startup_counter=None,
):
    """与生产 start_worker 同签名的 fake 入口（不接管 stdin、不加载真实模型）。"""
    if startup_crash_index is not None:
        with startup_counter.get_lock():
            index = startup_counter.value
            startup_counter.value += 1
        if index == startup_crash_index:
            os._exit(9)
    from core.server import worker as worker_package

    def initialize(worker):
        worker.handler.set_engine(PoolDelayEngine(calls=calls, **options))
        worker.handler.queue_out.put({'loaded': True, 'aligner': 'loaded', 'needs_punc': False})

    worker_package.RecognizerWorker.initialize = initialize
    worker_package.setup_logger = lambda *args, **kwargs: None
    start_worker(queue_in, queue_out, stdin_fn, drain_batch)


class _FakeWebsocket:
    async def close(self, code=None, reason=None):
        return None

    async def wait_closed(self):
        return True


def run_pool_server(info_queue, control_queue, calls, observed, *,
                    num_workers, options, monitor_interval, startup_crash_index,
                    enable_health):
    """独立主进程：真实 ProcessManager 拉起 N 个 fake Worker + TaskDispatcher。"""
    import websockets

    from core.server.connection.health import process_request as health_process_request
    from core.server.connection.ws_send import ws_send
    from core.server.state import (
        ServerState, begin_task, make_task_key, register_segment_submission,
    )
    from core.server.worker import process_manager as pm_module
    from core.server.worker.process_manager import ProcessManager
    from core.tools.asyncio_to_thread import to_thread

    if monitor_interval is not None:
        pm_module.PROCESS_MONITOR_INTERVAL_SECONDS = monitor_interval
    # fork/spawn 继承的配置以本卡参数为准（仅本子进程内，不触碰测试进程）
    from config_server import ServerConfig
    ServerConfig.num_workers = num_workers
    ctx = multiprocessing.get_context('spawn')
    pm_module.Process = ctx.Process
    pm_module.Queue = ctx.Queue
    startup_counter = ctx.Value('i', 0)
    pm_module.start_worker = functools.partial(
        pool_fake_start_worker,
        calls=calls,
        options=dict(options),
        startup_crash_index=startup_crash_index,
        startup_counter=startup_counter,
    )
    pm_module.check_model = lambda: None  # fake 池没有真实模型可查

    state = ServerState(queue_out=ctx.Queue())
    app = SimpleNamespace(state=state)
    process_manager = ProcessManager(app)
    # health_process_request 从 app 读 process_manager（生产 app 同形）
    app.process_manager = process_manager

    try:
        process_manager.start()
    except SystemExit:
        info_queue.put((
            "startup_failed",
            [(p.pid, p.exitcode) for p in state.recognize_processes],
            None,
        ))
        raise

    async def submit_tasks(tasks):
        for task in tasks:
            key = make_task_key("ws", task.task_id, task.socket_id)
            if key not in state.tasks:
                begin_task(state, key, max_inflight_segments=64)
            # Simulate the registration made by ws_recv before segment submission.
            if task.socket_id not in state.sockets_id:
                state.sockets_id.append(task.socket_id)
            register_segment_submission(state, key, time.monotonic(), seq_no=task.seq_no)
            socket_id = task.socket_id
            if socket_id not in state.sockets:
                state.sockets[socket_id] = _FakeWebsocket()
                state.out_queues[socket_id] = asyncio.Queue()
                relays.append(asyncio.create_task(relay_outbound(state.out_queues[socket_id])))
            # 与 ObservedTaskQueue 同一模式：注入身份标记供引擎记录真实归属
            from tests.harness.fake_engine import IDENTITY_MARKER
            task.context = f"{task.context}{IDENTITY_MARKER}{task.task_id}:{task.socket_id}"
            state.queue_in.put(task)

    relays = []

    async def relay_outbound(outq):
        while True:
            item = await outq.get()
            outq.task_done()
            observed.append(json.loads(item))

    async def serve():
        from core.server.connection.server_manager import bounded_io_executor

        loop = asyncio.get_running_loop()
        executor = bounded_io_executor()
        loop.set_default_executor(executor)
        state.sockets = {}
        state.out_queues = {}
        sender = asyncio.create_task(ws_send(app))
        monitor = asyncio.create_task(process_manager.monitor())
        health_server = None
        if enable_health:
            async def _reject_ws(websocket):
                await websocket.close(code=1011)

            health_server = await websockets.serve(
                _reject_ws,
                "127.0.0.1",
                0,
                max_size=None,
                ping_interval=None,
                process_request=functools.partial(health_process_request, app=app),
            )
        info_queue.put((
            "ready",
            [p.pid for p in process_manager._pool_processes()],
            health_server.sockets[0].getsockname()[1] if health_server else None,
        ))

        stopping = False
        while not stopping:
            # 1s 超时轮询（与 ws_send 同一模式）：换有界线程池后线程是常驻可
            # join 的，无限阻塞的 get(True) 会让 asyncio.run 收尾的
            # shutdown_default_executor 永久 join，子进程无法退出。
            try:
                kind, payload = await to_thread(control_queue.get, True, 1)
            except queue.Empty:
                continue
            if kind == "submit":
                await submit_tasks(payload)
            elif kind == 'probe_frame':
                await submit_tasks(payload)
                assert await asyncio.to_thread(process_manager._worker_queue_in._reader.poll, 5)
                info_queue.put(('frame_started', None, None))
            elif kind == "shutdown":
                stopping = True
        for task in [*relays, sender, monitor]:
            task.cancel()
        await asyncio.gather(*relays, sender, monitor, return_exceptions=True)
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        process_manager.stop()
        alive_after = [p.pid for p in process_manager._pool_processes() if p.is_alive()]
        info_queue.put(("stopped", alive_after, None))
        # 主循环的 to_thread(control_queue.get) 已退出，之后不再向默认执行器提交；
        # wait=False + cancel_futures 只清队内未启动任务，收尾不阻塞退出。
        executor.shutdown(wait=False, cancel_futures=True)

    asyncio.run(serve())


def _pool_server_entry(**kwargs):
    """子进程独立成组：异常路径父进程可 killpg 收掉整棵进程树。"""
    os.setsid()
    run_pool_server(**kwargs)


def _pid_alive(pid: int) -> bool:
    if Path('/proc').is_dir():
        try:
            status = Path(f'/proc/{pid}/stat').read_text()
        except FileNotFoundError:
            return False
        return status.rsplit(') ', 1)[1].split()[0] != 'Z'
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _get_health(url: str):
    try:
        with urlopen(url, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as response:
        try:
            return response.code, json.loads(response.read())
        finally:
            response.close()


class PoolHandle:
    """多 Worker 池端到端句柄：父进程经控制队列驱动独立主进程中的真实池。"""

    def __init__(self, *, num_workers=POOL_NUM_WORKERS, options=None,
                 monitor_interval=None, startup_crash_index=None, enable_health=True):
        self.num_workers = num_workers
        self.options = dict(options or {})
        self.monitor_interval = monitor_interval
        self.startup_crash_index = startup_crash_index
        self.enable_health = enable_health
        self.calls = None
        self.observed = None
        self.process = None
        self.worker_pids = []
        self.health_port = None
        self._info = None
        self._control = None
        self._records = None

    async def start(self):
        self._records = TemporaryDirectory()
        self.calls = IpcRecords(Path(self._records.name) / 'calls.jsonl')
        self.observed = IpcRecords(Path(self._records.name) / 'observed.jsonl')
        self._info = multiprocessing.Queue()
        self._control = multiprocessing.Queue()
        self.process = multiprocessing.Process(
            target=_pool_server_entry,
            kwargs=dict(
                info_queue=self._info,
                control_queue=self._control,
                calls=self.calls,
                observed=self.observed,
                num_workers=self.num_workers,
                options=self.options,
                monitor_interval=self.monitor_interval,
                startup_crash_index=self.startup_crash_index,
                enable_health=self.enable_health,
            ),
        )
        self.process.start()

    async def wait_ready(self, timeout: float = 60) -> str:
        kind, payload, extra = await asyncio.to_thread(self._info.get, True, timeout)
        if kind == "startup_failed":
            self.worker_pids = [pid for pid, _ in payload]
            self.startup_exitcodes = payload
            return "startup_failed"
        assert kind == "ready", f"意外的启动消息: {kind} {payload!r}"
        assert len(payload) == self.num_workers, f"Worker 数不符: {payload}"
        self.worker_pids = payload
        self.health_port = extra
        return "ready"

    def submit(self, tasks):
        self._control.put(("submit", tasks))

    def decode_calls(self) -> list:
        return list(self.calls)

    async def wait_for_calls(self, count: int, timeout: float = 10):
        deadline = time.monotonic() + timeout
        while len(self.calls) < count:
            assert self.process.is_alive(), (
                f"池服务主进程提前退出 exitcode={self.process.exitcode}，"
                f"calls={list(self.calls)!r}"
            )
            if time.monotonic() > deadline:
                raise AssertionError(f"等待 {count} 次解码超时: {list(self.calls)!r}")
            await asyncio.sleep(0.02)

    async def wait_observed(self, predicate, timeout: float = 15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = list(self.observed)
            hit = [m for m in snapshot if predicate(m)]
            if hit:
                return hit
            assert self.process.is_alive(), (
                f"池服务主进程提前退出 exitcode={self.process.exitcode}，"
                f"observed={snapshot!r}"
            )
            await asyncio.sleep(0.02)
        raise AssertionError(f"等待观测结果超时: {list(self.observed)!r}")

    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.health_port}/health"

    def kill_worker(self, index: int):
        os.kill(self.worker_pids[index], signal.SIGKILL)

    def assert_no_survivors(self, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        remaining = [p for p in self.worker_pids if _pid_alive(p)]
        while remaining and time.monotonic() < deadline:
            time.sleep(0.05)
            remaining = [p for p in self.worker_pids if _pid_alive(p)]
        assert not remaining, f"残留存活 Worker 进程: {remaining}"

    async def shutdown(self):
        """有序收尾：子进程 process_manager.stop() 后必须零残留、零退出码。"""
        self._control.put(("shutdown", None))
        kind, payload, _ = await asyncio.to_thread(self._info.get, True, 20)
        await asyncio.to_thread(self.process.join, 20)
        assert not self.process.is_alive(), "池服务主进程在 20s 内未退出"
        assert kind == "stopped" and payload == [], (kind, payload)
        assert self.process.exitcode == 0, f"退出码非零: {self.process.exitcode}"
        self.assert_no_survivors()

    async def cleanup(self):
        """兜底回收：正常测试走 shutdown()；异常路径强杀整树防孤儿。"""
        try:
            if self.process is not None and self.process.is_alive():
                pgid = self.process.pid
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    self.process.kill()
                await asyncio.to_thread(self.process.join, 10)
            for pid in self.worker_pids:
                if _pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if self.process is not None:
                self.assert_no_survivors()
        finally:
            for q in (self._info, self._control):
                if q is not None:
                    q.close()
            if self._records is not None:
                self._records.cleanup()


POOL_ENGINE_KWARGS = dict(options=POOL_ENGINE_OPTIONS)


@pytest.mark.asyncio
async def test_three_workers_parallel_speedup_and_ordered_merge():
    handle = PoolHandle(**POOL_ENGINE_KWARGS)
    try:
        await handle.start()
        assert await handle.wait_ready() == "ready"
        tasks = [make_pool_segment("file-par", i, total=6) for i in range(6)]
        started = time.monotonic()
        handle.submit(tasks)
        finals = await handle.wait_observed(
            lambda m: m.get("type") == "result" and m.get("is_final") is True,
        )
        elapsed = time.monotonic() - started

        final = finals[-1]
        assert final["task_id"] == "file-par"
        assert final["text_accu"] == GAN[:6]
        assert final["text"] == GAN[:6]
        # 文件契约等式：tokens 拼接 == text_accu，且与 timestamps 等长
        assert "".join(final["tokens"]) == final["text_accu"]
        assert len(final["tokens"]) == len(final["timestamps"])
        assert final["duration"] == pytest.approx(0.6, abs=0.05)
        # 串行 6×0.4s=2.4s；3 Worker 并行墙钟必须显著小于串行
        assert elapsed < 1.5, f"并行墙钟 {elapsed:.2f}s 未显著优于串行 2.4s"
        # 并行性直接证据：存在跨进程重叠的解码时间窗
        windows = sorted((c["t_start"], c["t_end"]) for c in handle.decode_calls())
        assert len(windows) == 6
        assert any(
            later_start < earlier_end
            for (_, earlier_end), (later_start, _) in zip(windows, windows[1:])
        ), f"未检测到并行解码窗口: {windows!r}"
    finally:
        await handle.cleanup()


@pytest.mark.asyncio
async def test_mic_jumps_queued_file_segments_under_full_pool():
    handle = PoolHandle(**POOL_ENGINE_KWARGS)
    try:
        await handle.start()
        assert await handle.wait_ready() == "ready"
        # 先投 6 个 2 档长 file 段：3 Worker 各拿 1 段、有界队列滞留 1 段、
        # 调度器缓冲 2 段；长段留出 0.4s 余量让完成时序确定
        handle.submit([
            make_pool_segment("task-file", i, total=7, units=2) for i in range(6)
        ])
        await handle.wait_for_calls(3)
        # mic 与末段 file 段都在调度器缓冲排队；file 末段先投、mic 后投，
        # 若 mic 优先失效则缓冲中的 file 段会先于 mic 被派发
        handle.submit([
            make_pool_segment("task-file", 6, total=7, units=2),
            make_pool_segment("task-mic", 0, total=1, source="mic"),
        ])

        deadline = time.monotonic() + 15
        while len(handle.calls) < 8:
            assert handle.process.is_alive()
            assert time.monotonic() < deadline, f"解码调用不足 8 次: {list(handle.calls)!r}"
            await asyncio.sleep(0.02)
        calls = handle.decode_calls()
        assert {c["task_id"] for c in calls[:3]} == {"task-file"}
        # At most one pre-admitted file segment was in IPC when mic arrived.
        # Workers may report calls out of order; the unit test pins actual queue order.
        seqs = [c["start_sample"] // 1600 for c in calls[3:]]
        assert set(seqs[:3]) == {0, 3, 4}, f"mic 或在途段落入缓冲 file 段之后: {seqs}"
        assert set(seqs[3:]) == {5, 6}, f"缓冲 file 段被 mic 提前: {seqs}"
        assert calls[3:][seqs.index(0)]["task_id"] == "task-mic"

        deadline = time.monotonic() + 15
        finals = []
        while time.monotonic() < deadline and len(finals) < 2:
            finals = [
                m for m in handle.observed
                if m.get("type") == "result" and m.get("is_final") is True
                and m["task_id"] in {"task-mic", "task-file"}
            ]
            if len(finals) < 2:
                assert handle.process.is_alive(), (
                    f"池服务主进程提前退出: {list(handle.observed)!r}"
                )
                await asyncio.sleep(0.02)
        # mic 明确先完成并先发布 final（file 末段比 mic 晚 ~1.2s 才解完）
        assert [m["task_id"] for m in finals] == ["task-mic", "task-file"], finals
        assert finals[0]["text"] == GAN[0]
    finally:
        await handle.cleanup()


@pytest.mark.asyncio
async def test_startup_worker_death_fails_fast_and_kills_pool():
    handle = PoolHandle(startup_crash_index=0, enable_health=False)
    try:
        await handle.start()
        assert await handle.wait_ready() == "startup_failed"
        reported = handle.startup_exitcodes
        assert len(reported) == POOL_NUM_WORKERS
        # 崩溃 Worker 非零退出，其余被父进程终止，全部不复活（无自动重启）
        assert all(code != 0 for _, code in reported)
        deadline = time.monotonic() + 10
        while handle.process.is_alive() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not handle.process.is_alive(), "启动期死亡未触发父进程非零退出"
        assert handle.process.exitcode != 0
        handle.assert_no_survivors()
    finally:
        await handle.cleanup()


@pytest.mark.asyncio
async def test_worker_sigkill_triggers_health_503_and_global_fail_fast():
    handle = PoolHandle(**POOL_ENGINE_KWARGS, monitor_interval=1.0)
    try:
        await handle.start()
        assert await handle.wait_ready() == "ready"
        handle.submit([make_pool_segment("file-kill", i, total=6) for i in range(6)])
        await handle.wait_for_calls(3)
        handle.kill_worker(0)

        # 任一 Worker 死亡：/health 全池判活立刻翻 503（键集不变）
        status, payload = None, None
        for _ in range(20):
            try:
                status, payload = await asyncio.to_thread(_get_health, handle.health_url())
                if status == 503:
                    break
            except (URLError, OSError):
                pass
            await asyncio.sleep(0.05)
        assert status == 503
        assert payload["worker_alive"] is False
        assert payload["status"] == "unavailable"

        # monitor 全局 fail-fast：先 fail_active_tasks（internal error）再 SystemExit(1)
        deadline = time.monotonic() + 15
        while handle.process.is_alive() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not handle.process.is_alive(), "monitor 未在 15s 内触发全局 fail-fast"
        assert handle.process.exitcode != 0
        errors = [
            m for m in handle.observed
            if m.get("type") == "error" and m.get("code") == "internal"
        ]
        assert errors and errors[0]["task_id"] == "file-kill"
        handle.assert_no_survivors()
    finally:
        await handle.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('workers,partial_frame', [(1, False), (3, False), (1, True)])
async def test_parent_sigkill_workers_exit_without_a_manager(workers, partial_frame):
    handle = PoolHandle(num_workers=workers, enable_health=False)
    try:
        await handle.start()
        assert await handle.wait_ready() == 'ready'
        server_pid = handle.process.pid
        children = set(map(int, Path(f'/proc/{server_pid}/task/{server_pid}/children').read_text().split()))
        assert set(handle.worker_pids) <= children
        for pid in children - set(handle.worker_pids):
            assert b'import main' in Path(f'/proc/{pid}/cmdline').read_bytes()
            assert b'multiprocessing.resource_tracker' in Path(f'/proc/{pid}/cmdline').read_bytes()
        if partial_frame:
            worker_pid = handle.worker_pids[0]
            os.kill(worker_pid, signal.SIGSTOP)
            assert await asyncio.to_thread(_wait_until, lambda: 'T' == Path(
                f'/proc/{worker_pid}/stat'
            ).read_text().rsplit(') ', 1)[1].split()[0])
            # Wait for bytes from the actual Queue feeder while the reader is stopped.
            # The payload is larger than a pipe buffer, so the frame cannot be complete.
            tasks = [make_pool_segment('partial', 0, total=1, units=1024)]
            handle._control.put(('probe_frame', tasks))
            assert (await asyncio.to_thread(handle._info.get, True, 10))[0] == 'frame_started'
        handle.process.kill()
        await asyncio.to_thread(handle.process.join, 5)
        assert handle.process.exitcode == -signal.SIGKILL
        if partial_frame:
            os.kill(worker_pid, signal.SIGCONT)
        assert await asyncio.to_thread(_wait_until, lambda: not any(map(_pid_alive, children)), 5)
        assert not handle.decode_calls()
    finally:
        await handle.cleanup()


@pytest.mark.asyncio
async def test_pool_stop_reclaims_all_workers_gracefully():
    handle = PoolHandle(**POOL_ENGINE_KWARGS)
    try:
        await handle.start()
        assert await handle.wait_ready() == "ready"
        handle.submit([make_pool_segment("file-stop", i, total=3) for i in range(3)])
        await handle.wait_observed(
            lambda m: m.get("type") == "result" and m.get("is_final") is True
        )
        await handle.shutdown()
    finally:
        await handle.cleanup()
