# coding: utf-8
"""
识别子进程管理器 (ProcessManager)

负责维护单机识别进程的生命周期，包括启动、模型加载监控、异常退出捕获。
"""
from __future__ import annotations
import asyncio
import sys
import os
import queue
import time
from multiprocessing import Process, Manager, Queue
from typing import TYPE_CHECKING
from ..state import console
from ..state import PHASE_LABELS, PROGRESS_LABELS
from ..engines.factory import EngineFactory
from config_server import ServerConfig as Config
from . import start_worker
from ..dispatcher import TaskDispatcher
from .check_model import check_model
from . import logger
if TYPE_CHECKING:
    from ..app import CapsWriterServer

PROCESS_MONITOR_INTERVAL_SECONDS = 1


def _earliest_submission(submitted) -> float:
    """在途段集合的最早提交时间：dict 取最小 seq 提交时刻，deque 夹具取队首。"""
    return min(submitted.values()) if isinstance(submitted, dict) else submitted[0]

# 停滞看门狗的消息：同时写出「最后一次进展在哪个阶段」和「任务当前在哪个阶段」。
# 只报其中一个都会在另一种停滞上误导：只报最后阶段，末帧后卡在 finish() 的解码
# 会被说成「上传阶段」（而客户端确实已经发完了）；只报当前阶段，客户端主动停发
# 又会被说成「解码阶段」。
_IDLE_STALL_MESSAGE = (
    "上行停滞 {idle:.1f}s（最后进展：{progress}阶段；当前：{phase}阶段）；"
    "任务无在途识别片段，服务端已回收该连接的接收协程与解码子进程并关闭连接"
)


async def _cancel_ws_handler(state, key) -> None:
    """看门狗到点后真正回收接收协程（只关 socket 解不开解码阶段的互等）。

    cancel 之后必须等它跑完 finally：那里才会 kill ffmpeg 子进程并摘除任务记录。
    """
    handler = state.handler_tasks.get(key[1])
    if handler is None or handler.done():
        return
    handler.cancel()
    await asyncio.wait({handler})
    logger.warning(f"进展看门狗到点，已回收接收协程 task={key[2]} owner={key[1]}")


async def _fail_stalled_ws_uploads(state, now: float) -> None:
    """无在途片段的 WS 任务：最近一次进展超过上限即判定停滞。

    I-owner：每个非终态 WS 任务在任意时刻恰好有一个看门狗负责——
    ``pending_segments`` 非空时归 CW_SEGMENT_TIMEOUT，否则归这里。两者互斥且
    无缝交接（提交片段与确认结果两处打点都刷新 last_progress_at），因此不存在
    「两边都不管」的时间窗，也不存在用状态推迟超时的空间。
    """
    limit = float(Config.upload_idle_seconds)
    stalled = [
        (record.last_progress_at, key)
        for key, record in state.tasks.items()
        if key[0] == 'ws'
        and record.status not in {'DONE', 'FAILED'}
        and not state.pending_segments.get(key)
        and now - record.last_progress_at > limit
    ]
    for idle_at, key in sorted(stalled):
        websocket = state.sockets.get(key[1])
        if websocket is None:
            # 无连接的 ws 任务由 ws_recv 的 finally 收尾（那里也会置终态并
            # kill ffmpeg），看门狗无从发帧，不在这里重复释放。
            continue
        from ..connection.ws_send import schedule_error_close
        record = state.tasks[key]
        await schedule_error_close(
            state,
            websocket,
            key[1],
            key[2],
            'decode_stalled',
            _IDLE_STALL_MESSAGE.format(
                idle=now - idle_at,
                progress=PROGRESS_LABELS.get(
                    record.progress_stage, record.progress_stage
                ),
                phase=PHASE_LABELS.get(record.phase, record.phase),
            ),
            True,
        )
        await _cancel_ws_handler(state, key)


class ProcessManager:
    """
    识别子进程管理器

    由 CapsWriterServer 调用，专注于进程层级的控制。
    """
    def __init__(self, app: CapsWriterServer):
        self._process = None
        self._processes: list = []
        self._worker_queue_in = None
        self._dispatcher = None
        self._manager = None
        self.app = app
        self.is_alive = False
        self.models_ready = False
        self.aligner_status = "not_required"

    def start(self):
        """
        启动识别子进程池并等待全部模型加载完成

        num_workers == 1 保持既有单进程直连行为；num_workers > 1 时装配
        TaskDispatcher 为 state.queue_in（mic 优先 + 轮转 + 派发前过滤），
        Worker 经共享的 maxsize=1 有界队列以 drain_batch=1 逐段取任务。

        Returns:
            Process: 首个识别子进程对象（兼容既有调用方）
        """
        # 防连续触发
        if self.is_alive: return
        self.is_alive = True
        self.models_ready = False
        self.aligner_status = "not_required"

        # 1. 前置检查
        check_model()

        # 2. 初始化共享资源
        # 使用 Manager 管理共享列表，用于追踪活动连接
        state = self.app.state
        num_workers = int(Config.num_workers)
        if num_workers < 1:
            raise ValueError(
                f"CW_NUM_WORKERS 必须是正整数，当前值: {Config.num_workers}"
            )

        self._manager = Manager()
        state.sockets_id = self._manager.list()
        state.active_http_jobs = self._manager.list()

        # 获取标准输入文件描述符，用于 Windows 下的信号传递补丁
        stdin_fn = sys.stdin.fileno()

        # 3. 创建并启动进程池；多 Worker 时父进程统一调度
        drain_batch = None
        worker_queue_in = state.queue_in
        if num_workers > 1:
            worker_queue_in = Queue(maxsize=1)
            self._dispatcher = TaskDispatcher(
                worker_queue_in,
                state=state,
                sockets_id=state.sockets_id,
                active_http_jobs=state.active_http_jobs,
            )
            # 调用方（ws_recv / http_file_runner）零改动：duck-type .put(task)
            state.queue_in = self._dispatcher
            drain_batch = 1

        self._worker_queue_in = worker_queue_in
        self._processes = [
            Process(
                target=start_worker,
                args=(worker_queue_in,
                      state.queue_out,
                      state.sockets_id,
                      stdin_fn,
                      state.active_http_jobs),
                # 单 Worker 保持原 5 参数调用签名（既有探针 stub 不收 drain_batch）；
                # 仅多 Worker 池才传 kwargs，drain_batch=1 单段取用
                **({'kwargs': {'drain_batch': drain_batch}} if drain_batch is not None else {}),
                daemon=True
            )
            for _ in range(num_workers)
        ]
        for process in self._processes:
            process.start()

        # 存入状态以便其他模块引用（recognize_process 保留兼容单进程消费者）
        state.recognize_processes = self._processes
        state.recognize_process = self._processes[0]
        logger.info(
            f"识别子进程池已拉起 ({num_workers} 个, "
            f"PIDs: {[p.pid for p in self._processes]})"
        )

        # 4. 等待全部 Worker 模型加载完成 (轮询方式)
        self._wait_for_models()

        return self._processes[0]

    def _wait_for_models(self):
        """轮询队列直到全部 Worker 上报模型加载完成，或任一进程提前死亡"""
        total = len(self._processes) or 1
        logger.info(f"正在等待 {total} 个识别子进程加载模型...")

        ready = 0
        needs_punc = False
        while self.is_alive and ready < total:
            try:
                # 阻塞最多 100ms
                status = self.app.state.queue_out.get(timeout=0.1)
                if status["loaded"] is True:
                    self.aligner_status = status["aligner"]
                    # worker 不再各自复制外置标点：父进程按需单份加载后供
                    # ReorderMerger 共享（多 worker 时也只有这一份）
                    needs_punc = needs_punc or bool(status.get("needs_punc", False))
                    ready += 1
            except (queue.Empty, OSError):
                if self._dead_processes():
                    self._handle_unexpected_exit()
                    return
                continue

        if not self.is_alive: return
        if needs_punc:
            logger.info("引擎不自带标点，父进程单份加载外置标点模型...")
            self.app.state.punc_model = EngineFactory.create_punc_engine()
        self.models_ready = True
        logger.info("模型加载完成，ASR 服务就绪")
        console.rule('[green3]开始服务')
        console.line()

    def _pool_processes(self) -> list:
        """全池进程句柄；兼容仅设置 _process 的测试装配。"""
        if self._processes:
            return self._processes
        return [self._process] if self._process is not None else []

    def _dead_processes(self) -> list:
        """全池中已死亡的进程（未启动任何进程时返回空）。"""
        return [p for p in self._pool_processes() if not p.is_alive()]

    def _join_pool_within(self, budget: float) -> None:
        """总预算内轮询回收全池；超预算即返回，由调用方回读存活判定。"""
        deadline = time.monotonic() + budget
        while any(p.is_alive() for p in self._pool_processes()):
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    def _close_worker_queue(self) -> None:
        """消费者终止后放弃未排空入站队列的 feeder，并关闭队列。"""
        queue_in = self._worker_queue_in
        if queue_in is None:
            return
        queue_in.cancel_join_thread()
        queue_in.close()
        self._worker_queue_in = None

    def _handle_unexpected_exit(self):
        """处理启动期 Worker 意外退出：终止其余子进程、清理派发与共享资源。

        全局 fail-fast：绝不自动重启或降级；抛出前回收已启动的子进程、
        派发线程与共享 Manager，避免进程泄漏。
        """
        dead = self._dead_processes()
        exit_code = dead[0].exitcode if dead else None
        if exit_code != 0:
            logger.error(f"识别子进程意外退出! ExitCode: {exit_code}")
            logger.error("这通常是由于模型损坏、底层库冲突或系统资源不足导致的。")

        for process in self._processes:
            if process.is_alive():
                process.terminate()
        self._join_pool_within(2.0)
        if self._dispatcher is not None:
            self._dispatcher.close()
            self._dispatcher = None
        self._close_worker_queue()
        if self._manager is not None:
            self._manager.shutdown()
            self._manager = None

        raise SystemExit(1)

    async def monitor(self):
        """就绪后监控推理进程存活、上行停滞与最老的未完成推理段。"""
        from ..state import ensure_server_runtime
        ensure_server_runtime(self.app.state)
        state = self.app.state
        while self.is_alive:
            await asyncio.sleep(PROCESS_MONITOR_INTERVAL_SECONDS)
            dead = self._dead_processes()
            if dead:
                from ..connection.ws_send import fail_active_tasks
                exitcodes = [(p.pid, p.exitcode) for p in dead]
                message = f"推理进程退出 exitcode={exitcodes}"
                await fail_active_tasks(state, 'internal', message)
                raise SystemExit(1)

            now = time.monotonic()
            await _fail_stalled_ws_uploads(state, now)
            timeout = float(
                (os.environ.get('CW_SEGMENT_TIMEOUT') or '600').strip() or '600'
            )
            expired = [
                (key, _earliest_submission(submitted))
                for key, submitted in state.pending_segments.items()
                if submitted
                and now - _earliest_submission(submitted) > timeout
                and (record := state.tasks.get(key)) is not None
                and record.status not in {'DONE', 'FAILED'}
            ]
            if expired:
                key, submitted_at = min(expired, key=lambda item: item[1])
                websocket = (
                    state.sockets.get(key[1])
                    if key[0] == 'ws'
                    else None
                )
                if websocket is not None:
                    from ..connection.ws_send import schedule_error_close
                    timeout_close = schedule_error_close(
                        state,
                        websocket,
                        key[1],
                        key[2],
                        'inference_timeout',
                        f"推理段超时，最早提交时间距今 {now - submitted_at:.3f}s",
                        True,
                    )
                    await timeout_close
                    # 单个任务超时不得把整个服务拉下：worker 可能只是被一段慢
                    # 推理卡住，其余任务仍可继续。只终结本任务并回收其接收协程。
                    await _cancel_ws_handler(state, key)
                    continue
                if key[0] == 'http':
                    # HTTP 分支：先可靠落库 FAILED，成功后才释放 owner/唤醒
                    # 等待者；落库超时或失败不释放，随后仍 SystemExit(1)
                    # 非零退出，交由重启收敛兜底。
                    from ..http_file_runner import finalize_http_job
                    await finalize_http_job(
                        state, key, 'FAILED', 'inference_timeout',
                        f"推理段超时，最早提交时间距今 {now - submitted_at:.3f}s",
                    )
                    continue
                else:
                    from ..state import transition_terminal
                    transition_terminal(
                        state, key, 'FAILED', code='inference_timeout'
                    )
                from ..connection.ws_send import fail_active_tasks
                await fail_active_tasks(
                    state,
                    'internal',
                    '推理进程卡死，服务端即将退出',
                    skip_key=key,
                )
                raise SystemExit(1)

    def stop(self):
        """停止识别子进程池：停派发线程、投全池哨兵、优雅期后强杀并校验无残留"""

        # 防连续触发
        if not self.is_alive: return
        self.is_alive = False

        # 父进程单份外置标点随服务收尾释放
        punc_model = getattr(self.app.state, 'punc_model', None)
        if punc_model is not None:
            self.app.state.punc_model = None
            if hasattr(punc_model, 'cleanup'):
                punc_model.cleanup()

        processes = self._pool_processes()
        if any(p.is_alive() for p in processes):
            logger.info(f"正在终止识别子进程池 ({len(processes)} 个)...")

        # 停父进程派发线程并向全池投递退出哨兵（优雅退出兑底）
        if self._dispatcher is not None:
            self._dispatcher.close(num_sentinels=len(processes))
            self._dispatcher = None
        elif any(p.is_alive() for p in processes):
            # 发送 None 任务通知优雅退出 (作为兑底)

            self.app.state.queue_in.put(None)

        # 2 秒总预算等待优雅退出，未退的逐一强制终止后再给 2 秒总预算
        self._join_pool_within(2.0)
        for process in processes:
            if process.is_alive():
                logger.debug("子进程未响应优雅退出，执行强制终止")
                process.terminate()
        self._join_pool_within(2.0)
        still_alive = [p.pid for p in processes if p.is_alive()]
        if still_alive:
            raise RuntimeError(
                f"WORKER_STOP_TIMEOUT: 强制终止后仍存活的识别子进程: {still_alive}"
            )
        self._close_worker_queue()
        if self._manager is not None:
            self._manager.shutdown()
            self._manager = None
