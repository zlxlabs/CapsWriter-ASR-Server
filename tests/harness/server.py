# coding: utf-8
"""测试服务端共享状态和有界等待辅助方法。"""
from __future__ import annotations

import asyncio
import functools
import multiprocessing
import os
import queue
import signal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import websockets

from core.server.connection.ws_recv import ws_recv
from core.server.connection.ws_send import ws_send
from core.server.connection.health import process_request as health_process_request
from core.server.dispatcher import TaskDispatcher
from core.server.state import ServerState
from core.server.worker.process_manager import ProcessManager

from tests.harness.fake_engine import IDENTITY_MARKER
from tests.harness.worker import IpcRecords, run_health_fake_worker


class ObservedTaskQueue:
    """把实际 socket_id 附到任务上下文，同时保留 multiprocessing.Queue 边界。"""

    def __init__(self, queue, observed):
        self.queue = queue
        self.observed = observed

    def put(self, task, *args, **kwargs):
        if task is not None and hasattr(task, "task_id"):
            self.observed.append({"task_id": task.task_id, "socket_id": task.socket_id})
            task.context = f"{task.context}{IDENTITY_MARKER}{task.task_id}:{task.socket_id}"
        return self.queue.put(task, *args, **kwargs)

    def get(self, *args, **kwargs):
        return self.queue.get(*args, **kwargs)


class FakeServerHarness:
    def __init__(self, server, process, calls, observed):
        self.server = server
        self.process = process
        self.calls = calls
        self.observed = observed
        self.port = server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}"

    async def wait_for_calls(self, count: int, timeout: float = 5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.calls) < count:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(
                    f"等待假引擎调用 {count} 次超时 ({timeout}s)，当前记录: {list(self.calls)!r}"
                )
            if not self.process.is_alive():
                raise AssertionError(
                    f"识别子进程提前退出，exitcode={self.process.exitcode}，调用记录: {list(self.calls)!r}"
                )
            await asyncio.sleep(0.01)


def run_managed_fake_server(
    info_queue, options, calls, observed, queue_in, queue_out, stall_first_send,
    monitor_interval, server_config, close_timeout=None,
):
    """在独立主进程中运行真 websocket、真 worker 和真实存活监控。"""
    from config_server import ServerConfig
    if monitor_interval is not None:
        from core.server.worker import process_manager as process_manager_module
        process_manager_module.PROCESS_MONITOR_INTERVAL_SECONDS = monitor_interval

    # fork 会继承父进程已导入的 config_server，改 env 对子进程无效：
    # 需要改配置值的测试必须在这里显式传。
    for name, value in dict(server_config or {}).items():
        setattr(ServerConfig, name, value)
    ServerConfig.seg_cut_snap = False
    state = ServerState(queue_out=queue_out)
    if stall_first_send:
        from websockets.asyncio.server import ServerConnection
        original_send = ServerConnection.send
        stalled = set()

        async def stall_first(websocket, message, *args, **kwargs):
            if not stalled:
                stalled.add(websocket.id)
                await asyncio.wait_for(asyncio.Future(), timeout=15)
            await original_send(websocket, message, *args, **kwargs)

        ServerConnection.send = stall_first
    app = SimpleNamespace(state=state)
    worker = multiprocessing.Process(
        target=run_health_fake_worker,
        args=(queue_in, queue_out, options, calls),
        daemon=True,
    )
    worker.start()
    state.recognize_process = worker
    process_manager = ProcessManager(app)
    process_manager._process = worker
    process_manager.is_alive = True
    app.process_manager = process_manager
    dispatcher = TaskDispatcher(queue_in, state=state)
    process_manager._dispatcher = dispatcher
    process_manager._worker_queue_in = queue_in
    state.queue_in = ObservedTaskQueue(dispatcher, observed)
    process_manager._wait_for_models()

    async def serve():
        from core.server.connection.server_manager import bounded_io_executor

        executor = bounded_io_executor()
        asyncio.get_running_loop().set_default_executor(executor)
        server = await websockets.serve(
            functools.partial(ws_recv, app=app),
            "127.0.0.1",
            0,
            max_size=None,
            ping_interval=None,
            process_request=functools.partial(health_process_request, app=app),
            **({"close_timeout": close_timeout} if close_timeout is not None else {}),
        )
        info_queue.put((server.sockets[0].getsockname()[1], worker.pid))
        sender = asyncio.create_task(ws_send(app))
        monitor = asyncio.create_task(process_manager.monitor())
        tasks = {sender, monitor}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                await task
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)
            server.close()
            await asyncio.wait_for(server.wait_closed(), timeout=5)
            process_manager.stop()
            executor.shutdown(wait=False, cancel_futures=True)

    asyncio.run(serve())


def _raise_before_engine_setup(queue_out):
    raise RuntimeError("fake model load failure before set_engine")


def run_model_load_failure():
    """以 ProcessManager 的模型就绪监控验证主进程非零退出。"""
    state = SimpleNamespace(queue_out=multiprocessing.Queue())
    app = SimpleNamespace(state=state)
    manager = ProcessManager(app)
    manager.is_alive = True
    manager._process = multiprocessing.Process(target=_raise_before_engine_setup, args=(state.queue_out,))
    manager._process.start()
    manager._wait_for_models()


class ManagedFakeServerHarness:
    """跨进程监控验收用服务端句柄。"""
    @classmethod
    async def start(
        cls, options=None, *, stall_first_send=False, monitor_interval=None,
        server_config=None, close_timeout: float | None = None,
    ):
        self = cls()
        self.records = TemporaryDirectory()
        self.calls = IpcRecords(Path(self.records.name) / 'calls.jsonl')
        self.observed = IpcRecords(Path(self.records.name) / 'observed.jsonl')
        self.info_queue = multiprocessing.Queue()
        self.queue_in = multiprocessing.Queue(maxsize=1)
        self.queue_out = multiprocessing.Queue()
        self.process = multiprocessing.Process(
            target=run_managed_fake_server,
            args=(
                self.info_queue,
                options or {},
                self.calls,
                self.observed,
                self.queue_in,
                self.queue_out,
                stall_first_send,
                monitor_interval,
                dict(server_config or {}),
                close_timeout,
            ),
        )
        self.process.start()
        try:
            port, self.worker_pid = await asyncio.to_thread(self.info_queue.get, True, 20)
        except queue.Empty as exc:
            if self.process.is_alive():
                self.process.terminate()
            await asyncio.to_thread(self.process.join, 5)
            assert not self.process.is_alive(), "启动超时后服务主进程在 5 秒内未退出"
            self.close_ipc()
            raise AssertionError("等待测试服务启动信息超时 (20s)") from exc
        self.url = f"ws://127.0.0.1:{port}"
        return self

    async def wait_for_calls(self, count, timeout=5):
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.calls) < count:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(f"等待假引擎 {count} 次调用超时: {list(self.calls)!r}")
            if not self.process.is_alive():
                raise AssertionError(f"服务主进程提前退出，exitcode={self.process.exitcode}")
            await asyncio.sleep(0.01)

    async def stop(self):
        try:
            # 先收回本 owner fork 出来的解码子进程，再让服务主进程走正常收尾。
            await self._reclaim_decoder_children()
        finally:
            # Worker/IPC cleanup must still run if reclaim fails.
            if self.process.is_alive():
                self.queue_out.put(None)
                await asyncio.to_thread(self.process.join, 5)
            graceful_timeout = self.process.is_alive()
            if graceful_timeout:
                self.process.terminate()
            await asyncio.to_thread(self.process.join, 5)
            assert not self.process.is_alive(), "服务主进程在 teardown 的 5 秒 join 后仍存活"
            self.close_ipc()
            assert not graceful_timeout, "服务主进程未在 5 秒内响应 worker 停止信号"

    def close_ipc(self):
        for channel in (self.info_queue, self.queue_in, self.queue_out):
            channel.close()
        self.records.cleanup()

    async def _reclaim_decoder_children(self, timeout: float = 5.0) -> None:
        """stop() 的第一步：把本服务主进程名下的解码子进程收干净。

        被 SIGSTOP 停住的 ffmpeg 读不动 stdin，服务端写侧与读侧就此互等，
        接收协程回不到 ``websocket.recv()``，主进程在 ``wait_closed()`` 上
        永远等不到全部连接关闭 → 正常收尾整条路径失效。实测（探针
        probe/test_counterfactual_owner.py）：两次 5s join 之后只能 SIGTERM
        强杀，随后抛出与服务故障无关的「未在 5 秒内响应 worker 停止信号」，
        把主体真正的断言盖掉。

        所有权判据是 ppid —— 只认本 harness 启动的这一棵进程树里、服务主进程
        的直接 ffmpeg 子进程，不按进程名全局搜，也不碰别的会话的解码器。
        SIGKILL 对 T 态进程同样生效，不需要先 SIGCONT。
        """
        if self.process.pid is None or not self.process.is_alive():
            # 主进程已退出：子进程已被 init 收养，本 owner 再按名字猜就跨界了。
            return
        pids = _decoder_children(self.process.pid)
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # 刚好自己退出了，与「已回收」同义
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            alive = [pid for pid in pids if _still_running(pid)]
            if not alive:
                return
            if loop.time() >= deadline:
                raise AssertionError(
                    f"解码子进程 {alive} 在 SIGKILL 后 {timeout}s 内仍未停止："
                    f"{[_proc_facts(pid) for pid in alive]!r}"
                )
            await asyncio.sleep(0.05)


def _proc_facts(pid: int):
    """返回 (comm, state, ppid)，全部读自 /proc/<pid>/stat。

    只有「路径确实消失/进程确实不存在」才等价于 None（FileNotFoundError）；
    PermissionError、EIO 等未知读失败**上抛**——它们不证明进程已退，
    当成 None 就是把查询错误伪装成「已回收」。
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    try:
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        fields = stat[stat.rindex(") ") + 2:].split()
        return comm, fields[0], int(fields[1])
    except (ValueError, IndexError):
        return None


def _still_running(pid: int) -> bool:
    """进程是否还在占用资源（T 停止态也算）；已被 SIGKILL 还没 reap 的僵尸不算。"""
    facts = _proc_facts(pid)
    return facts is not None and facts[1] != "Z"


def _decoder_children(server_pid: int) -> list[int]:
    """服务主进程名下的 ffmpeg 直接子进程（非 Linux 无 /proc，返回空）。"""
    if not Path("/proc").is_dir():
        return []
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        facts = _proc_facts(int(entry.name))
        if facts is not None and facts[0] == "ffmpeg" and facts[2] == server_pid:
            found.append(int(entry.name))
    return found


class _FaultyPutQueue:
    """第 N 次真实入队就抛错的队列代理（只在注入故障时使用）。"""

    def __init__(self, queue, fail_at: int = 2):
        self._queue = queue
        self._fail_at = fail_at
        self._puts = 0

    def put(self, item, *args, **kwargs):
        if hasattr(item, "task_id"):
            self._puts += 1
            if self._puts >= self._fail_at:
                raise RuntimeError("injected background failure (enqueue)")
        return self._queue.put(item, *args, **kwargs)

    def get(self, *args, **kwargs):
        return self._queue.get(*args, **kwargs)


def _apply_fault(fault):
    """把未知后台异常注入 runner 的真实代码路径（真实数据流，非替身实现）。"""
    if fault == "pcm_chunks":
        from core.server.http_file_runner import FileSourceDecoder

        async def faulty_pcm_chunks(self):
            raise RuntimeError("injected background failure (pcm_chunks)")
            yield b""  # pragma: no cover - 只为保持 async generator 形态

        FileSourceDecoder.pcm_chunks = faulty_pcm_chunks
    elif fault == "enqueue":
        return _FaultyPutQueue
    elif fault is not None:
        raise ValueError(f"未知故障注入类型: {fault!r}")
    return None


def run_managed_http_server(
    info_queue, options, calls, received, data_dir,
    fault=None, ffmpeg_shim=None, env=None, num_workers=1, worker_start_method=None,
):
    """独立主进程：真 HTTP listener + 真文件 runner + 真 ws_send + 真识别子进程。

    SIGTERM/SIGINT 走与生产 app.stop() 同一收尾顺序并以 0 退出；
    runner 的未知后台异常上抛到 listener 监督链，进程非零退出。
    """
    import os
    import signal
    import sys
    import time
    import traceback

    for key, value in dict(env or {}).items():
        os.environ[key] = str(value)

    if ffmpeg_shim is not None:
        os.environ["PATH"] = f"{ffmpeg_shim}{os.pathsep}{os.environ.get('PATH', '')}"
        os.environ["CW_TEST_ENV_MARKER"] = "runner-env-marker"

    from config_server import ServerConfig
    from core.server.http_file_runner import HttpFileRunner
    from core.server.http_server import HttpServer
    from core.server.worker import process_manager as pm_module
    from tests.harness.worker import start_recording_worker

    ServerConfig.seg_cut_snap = False
    ServerConfig.num_workers = num_workers
    ctx = multiprocessing.get_context(worker_start_method)
    pm_module.Process = ctx.Process
    pm_module.Queue = ctx.Queue
    pm_module.check_model = lambda: None
    pm_module.start_worker = functools.partial(
        start_recording_worker, options=options, calls=calls, received=received,
    )
    state = ServerState(queue_out=ctx.Queue())
    faulty_put = _apply_fault(fault)
    app = SimpleNamespace(state=state)
    state.app = app
    process_manager = ProcessManager(app)
    app.process_manager = process_manager
    process_manager.start()
    if faulty_put is not None:
        state.queue_in = faulty_put(state.queue_in)

    http_server = HttpServer(app, "127.0.0.1", 0, data_dir)
    http_server.prepare()
    runner = HttpFileRunner(state, http_server)
    http_server.attach_runner(runner)
    state.http_result_sink = runner.result_sink
    # 与生产 Application 同一形状：进程管理器从这里拿到真实 runner
    app.http_file_runner = runner
    # R4 探针：按环境变量把 FAILED 持久写卡在真实 I/O 入口上，父进程用标记文件
    # 控制卡点与放行（跨进程等价于 in-process 探针的 asyncio.Event）
    block_marker = os.environ.get("CW_TEST_PERSIST_BLOCK_MARKER")
    if block_marker:
        marker = Path(block_marker)
        entered = Path(os.environ["CW_TEST_PERSIST_BLOCK_ENTERED"])
        block_wait = float(os.environ.get("CW_TEST_PERSIST_BLOCK_WAIT", "30"))
        real_fail_job = http_server.fail_job

        async def blocked_fail_job(job_id, error_code):
            entered.write_text("1")
            deadline = time.monotonic() + block_wait
            while not marker.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            return await real_fail_job(job_id, error_code)

        http_server.fail_job = blocked_fail_job

    async def shutdown():
        state.queue_out.put(None)
        process_manager.stop()
        await http_server.stop()

    async def serve():
        from core.server.connection.server_manager import bounded_io_executor

        loop = asyncio.get_running_loop()
        executor = bounded_io_executor()
        loop.set_default_executor(executor)
        stopping = asyncio.Event()
        for name in ("SIGTERM", "SIGINT"):
            signum = getattr(signal, name, None)
            if signum is not None:
                loop.add_signal_handler(signum, stopping.set)

        sender = asyncio.create_task(ws_send(app))
        monitor = asyncio.create_task(process_manager.monitor())
        listener = asyncio.create_task(http_server.serve())
        wait_stop = asyncio.ensure_future(stopping.wait())
        tasks = {sender, monitor, listener, wait_stop}
        while http_server._bound_port is None and not listener.done():
            await asyncio.sleep(0.01)
        if listener.done() and listener.exception() is not None:
            print(
                f"HTTP_LISTENER_FAILED={listener.exception()}",
                file=sys.stderr, flush=True,
            )
            raise listener.exception()
        ws_server = None
        if os.environ.get("CW_TEST_ENABLE_HTTP_WS") == "1":
            ws_server = await websockets.serve(
                functools.partial(ws_recv, app=app),
                "127.0.0.1",
                0,
                max_size=None,
                ping_interval=None,
                process_request=functools.partial(health_process_request, app=app),
            )
        ws_port = ws_server.sockets[0].getsockname()[1] if ws_server is not None else None
        info_queue.put((http_server._bound_port, [p.pid for p in state.recognize_processes], ws_port))

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        error = None
        for task in done:
            if task is wait_stop or task.cancelled():
                continue
            exc = task.exception()
            if exc is not None and error is None:
                error = exc
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=15
        )
        # 全部任务与收尾（http_server.stop 等）都已退出、不再向默认执行器提交后，
        # 才能关池：wait=False + cancel_futures 只清队内未启动任务，不阻塞退出。
        executor.shutdown(wait=False, cancel_futures=True)
        if ws_server is not None:
            ws_server.close()
            await asyncio.wait_for(ws_server.wait_closed(), timeout=5)
        if stopping.is_set():
            await shutdown()
        if error is not None:
            print(f"HTTP_SERVER_FAILURE={error!r}", file=sys.stderr, flush=True)
            traceback.print_exception(type(error), error, error.__traceback__)
            raise error

    try:
        asyncio.run(serve())
    finally:
        # A dead worker cannot drain its pipe. Match app.stop() on the fatal path
        # so the service doesn't join the input feeder at interpreter shutdown.
        process_manager.stop()


def _child_with_stderr(args, stderr_fd, session_pgid):
    """子进程先独立成组并把 fd 2/sys.stderr 指到测试日志文件，再进入真实服务主体。

    两处都要处理：pytest 之类的捕获器可能已经把 sys.stderr 换成指向临时文件的对象，
    只 dup2 不足以让 rich/print/traceback 落到本文件；独立成组则让父进程能用
    killpg 一次收掉它自己 fork 出去的识别与解码进程，避免 SIGKILL 后遗留孤儿。
    """
    import sys as _sys

    os.setsid()
    # 在启动服务及创建后代之前发布组所有权，启动失败时清理仍可识别本组。
    session_pgid.value = os.getpgrp()
    os.dup2(stderr_fd, 2)
    _sys.stderr = open(2, "w", buffering=1, errors="replace", closefd=False)
    run_managed_http_server(*args)


class ManagedHttpServerHarness:
    """跨进程 HTTP 文件任务服务端句柄（信号、崩溃与非零退出验收用）。"""

    def __init__(self):
        self.process = None
        self.stderr_path = None
        self._stderr_handle = None
        self.exitcode = None
        self._owns_group = False

    @classmethod
    async def start(cls, *, data_dir, options=None, fault=None, ffmpeg_shim=None,
                    stderr_path=None, env=None, enable_ws=False, num_workers=1,
                    worker_start_method=None):
        self = cls()
        self.records = TemporaryDirectory()
        self.calls = IpcRecords(Path(self.records.name) / 'calls.jsonl')
        self.received = IpcRecords(Path(self.records.name) / 'received.jsonl')
        self.info_queue = multiprocessing.Queue()
        self.session_pgid = multiprocessing.Value('i', 0, lock=False)
        self.stderr_path = stderr_path or (Path(data_dir).parent / "server-stderr.log")
        self.data_dir = Path(data_dir)
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        self._stderr_handle = open(self.stderr_path, "wb")
        child_env = dict(env or {})
        if enable_ws:
            child_env["CW_TEST_ENABLE_HTTP_WS"] = "1"
        self.process = multiprocessing.Process(
            target=_child_with_stderr,
            args=(
                (
                    self.info_queue, options or {}, self.calls, self.received,
                    Path(data_dir), fault, ffmpeg_shim, child_env, num_workers, worker_start_method,
                ),
                self._stderr_handle.fileno(),
                self.session_pgid,
            ),
        )
        self.process.start()
        try:
            port, self.worker_pids, ws_port = await asyncio.to_thread(self.info_queue.get, True, 30)
        except queue.Empty as exc:
            await self.cleanup()
            raise AssertionError(
                f"等待 HTTP 测试服务启动信息超时 (30s)：{self.stderr_tail()}"
            ) from exc
        self._owns_group = os.getpgid(self.process.pid) == self.process.pid
        assert self._owns_group, "HTTP 测试服务未建立独立进程组"
        assert len(self.worker_pids) == num_workers
        self.worker_pid = self.worker_pids[0]
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.ws_port = None
        self.ws_url = None
        if enable_ws:
            if not isinstance(ws_port, int) or ws_port <= 0:
                await self.cleanup()
                raise AssertionError(
                    f"managed HTTP 未发布真实 ws_port：{self.stderr_tail()}"
                )
            self.ws_port = ws_port
            self.ws_url = f"ws://127.0.0.1:{ws_port}"
        return self

    def read_db(self, sql: str, params: tuple = ()):
        import sqlite3

        conn = sqlite3.connect(f"file:{self.data_dir / 'http.sqlite3'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    async def wait_for_exit(self, timeout: float = 20) -> int:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.process.is_alive():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(
                    f"服务主进程在 {timeout}s 内未退出：{self.stderr_tail()}"
                )
            await asyncio.sleep(0.01)
        self.exitcode = self.process.exitcode
        return self.exitcode

    async def terminate(self, signum, timeout: float = 20) -> int:
        # 只给服务主进程发信号：它自己按生产顺序收尾子进程，
        # 整组广播会抢先杀掉识别子进程而把正常 SIGTERM 变成非零退出。
        os.kill(self.process.pid, signum)
        return await self.wait_for_exit(timeout)

    async def stop(self, timeout: float = 20) -> int:
        if self.process.is_alive():
            return await self.terminate(signal.SIGTERM, timeout)
        return self.process.exitcode

    def stderr_tail(self, limit: int = 4000) -> str:
        if self.stderr_path is None or not self.stderr_path.exists():
            return ""
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")[-limit:]

    async def cleanup(self) -> None:
        if self.process is not None:
            # Reclaim this owned process group even if the service died abruptly.
            pgid = self.process.pid
            self._owns_group = self._owns_group or self.session_pgid.value == pgid
            if self.process.is_alive():
                self.process.kill()
                await self.wait_for_exit(5)
            if self._owns_group:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.exitcode = self.process.exitcode if self.process is not None else None
        if self._stderr_handle is not None:
            self._stderr_handle.close()
            self._stderr_handle = None
        self.info_queue.close()
        self.records.cleanup()
