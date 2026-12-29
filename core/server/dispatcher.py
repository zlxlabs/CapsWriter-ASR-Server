# coding: utf-8
"""Parent-side input queue for the recognition workers."""
from __future__ import annotations

import queue
import threading
from collections import OrderedDict, deque

from .state import TERMINAL_STATUSES, TaskKey, task_key_from_task
from . import logger

_FULL_QUEUE_POLL_SECONDS = 0.002
_CLOSE_JOIN_TIMEOUT = 2.0
_SENTINEL_PUT_TIMEOUT = 0.1


class TaskDispatcher:
    """duck-type 任务队列：``put(task)`` / ``close(num_sentinels)`` / ``join_thread()``。"""

    def __init__(self, worker_queue_in, *, state=None, sockets_id=None, active_http_jobs=None):
        self.worker_queue_in = worker_queue_in
        self.state = state
        self.sockets_id = state.sockets_id if state is not None and sockets_id is None else sockets_id
        self.active_http_jobs = (
            state.active_http_jobs if state is not None and active_http_jobs is None
            else active_http_jobs
        )
        self._cond = threading.Condition()
        self._buffers: OrderedDict[TaskKey, deque] = OrderedDict()
        self._stopped = False
        self._thread = threading.Thread(
            target=self._dispatch_loop, name='cw-dispatch', daemon=True
        )
        self._thread.start()

    # ------------------------------------------------ 对外接口（duck-type 队列）

    def put(self, task) -> None:
        """调用方唯一入口；``task is None`` 触发停止（不向下游转发）。"""
        if task is None:
            with self._cond:
                self._stopped = True
                self._cond.notify_all()
            return
        with self._cond:
            if self._stopped:
                return
            key = task_key_from_task(task)
            if key not in self._buffers:
                self._buffers[key] = deque()
            self._buffers[key].append(task)
            self._cond.notify()

    def close(self, num_sentinels: int = 0) -> None:
        """幂等停止派发线程，清缓冲后按需向下游投递全池退出哨兵。

        派发线程 join 有 2s 上界；哨兵逐条 0.1s 超时投递，下游满或已关闭
        即止步，绝不阻塞 ``ProcessManager.stop()`` 的确定性回收。
        """
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        self._thread.join(timeout=_CLOSE_JOIN_TIMEOUT)
        with self._cond:
            self._buffers.clear()
        for _ in range(num_sentinels):
            try:
                self.worker_queue_in.put(None, timeout=_SENTINEL_PUT_TIMEOUT)
            except (queue.Full, OSError, ValueError):
                break

    def join_thread(self, timeout: float | None = None) -> None:
        """兼容 multiprocessing.Queue 收尾路径的线程回收接口。"""
        if timeout is None:
            self._thread.join()
        else:
            self._thread.join(timeout)

    # ------------------------------------------------------------------ 内部

    def _dispatch_loop(self) -> None:
        with self._cond:
            while not self._stopped:
                key = self._pick_next()
                if key is None:
                    self._cond.wait()
                    continue
                buf = self._buffers[key]
                try:
                    self.worker_queue_in.put(buf[0], block=False)
                except queue.Full:
                    # Recheck priority and liveness on the next attempt. A full
                    # queue must not reserve a segment or advance the rotation.
                    self._cond.wait(_FULL_QUEUE_POLL_SECONDS)
                    continue
                buf.popleft()
                if buf:
                    self._buffers.move_to_end(key)
                else:
                    del self._buffers[key]

    def _pick_next(self) -> TaskKey | None:
        """_cond 持有下：剔除失活任务，选择本轮候选但不移除。"""
        for key in list(self._buffers):
            if not self._owner_active(key):
                logger.debug(f"调度器丢弃失活/终态任务段: {key[2][:8]}")
                del self._buffers[key]
        return next(
            (k for k, buf in self._buffers.items() if buf[0].type == 'mic'),
            next(iter(self._buffers), None),
        )

    def _owner_active(self, key: TaskKey) -> bool:
        """派发前过滤：任务已终态或 owner 已失活即丢弃。"""
        if self.state is not None:
            record = self.state.tasks.get(key)
            if record is None or record.status in TERMINAL_STATUSES:
                return False
        if key[0] == 'ws':
            return self.sockets_id is None or key[1] in self.sockets_id
        if key[0] == 'http':
            return self.active_http_jobs is None or key[2] in self.active_http_jobs
        return True
