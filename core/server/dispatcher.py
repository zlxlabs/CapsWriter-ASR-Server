# coding: utf-8
"""父进程任务调度器（多 Worker 进程池专用）

单 Worker（num_workers == 1）保持既有直连 ``state.queue_in`` 的行为不变；
多 Worker 池由 ProcessManager 把本调度器装配为 ``state.queue_in``：
ws_recv / http_file_runner 等调用方仍只调 ``.put(task)``，对池零感知。

调度职责：
- 按任务键分组缓冲，``mic`` 段始终优先于 ``file`` 段，同级任务间公平轮转；
- 派发前过滤已失活/终态任务（断连 WS、非活跃 HTTP、DONE/FAILED），
  避免浪费 Worker CPU 与 IPC；
- 经有界 ``worker_queue_in = Queue(maxsize=1)`` 喂给 Worker 池，杜绝单个
  Worker 囤积段导致其他 Worker 空转，或 ``mic`` 被堵在某 Worker 私有队列里。

停机安全性（高风险区 2）：下游队列满且 Worker 全部死亡时，派发线程的投递
用短超时循环并每轮检查 ``_stopped``，``close()`` 因此有界返回，不会死锁。
"""
from __future__ import annotations

import queue
import threading
from collections import OrderedDict, deque

from .state import TERMINAL_STATUSES, TaskKey, task_key_from_task
from . import logger

_DISPATCH_PUT_TIMEOUT = 0.2
_CLOSE_JOIN_TIMEOUT = 2.0
_SENTINEL_PUT_TIMEOUT = 0.1


class TaskDispatcher:
    """duck-type 任务队列：``put(task)`` / ``close(num_sentinels)`` / ``join_thread()``。"""

    def __init__(self, worker_queue_in, *, state=None, sockets_id=None, active_http_jobs=None):
        self.worker_queue_in = worker_queue_in
        self.state = state
        self.sockets_id = sockets_id
        self.active_http_jobs = active_http_jobs
        self._cond = threading.Condition()
        self._buffers: OrderedDict[TaskKey, deque] = OrderedDict()
        self._commands: deque = deque()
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
            if task.type == 'cmd':
                self._commands.append(task)
            else:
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
            self._commands.clear()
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
        while True:
            task = self._next_dispatchable()
            if task is None:
                return
            while not self._stopped:
                try:
                    self.worker_queue_in.put(task, timeout=_DISPATCH_PUT_TIMEOUT)
                    break
                except (queue.Full, OSError, ValueError):
                    # 队列满或已关闭：短超时重试，每轮复查 _stopped 保证可停
                    continue
            # _stopped 后丢弃在途任务：停机路径不再喂 Worker

    def _next_dispatchable(self):
        """取下一个可派发任务；无任务且未停止时在 _cond 上有界等待。"""
        with self._cond:
            while True:
                if self._commands:
                    return self._commands.popleft()
                task = self._pick_next()
                if task is not None:
                    return task
                if self._stopped:
                    return None
                self._cond.wait(0.5)

    def _pick_next(self):
        """_cond 持有下：先过滤失活/终态任务键，再 mic 优先、同级轮转取一段。"""
        for key in list(self._buffers):
            if not self._owner_active(key):
                logger.debug(f"调度器丢弃失活/终态任务段: {key[2][:8]}")
                del self._buffers[key]
        if not self._buffers:
            return None
        key = next(
            (k for k, buf in self._buffers.items() if buf[0].type == 'mic'),
            next(iter(self._buffers)),
        )
        buf = self._buffers[key]
        task = buf.popleft()
        if buf:
            self._buffers.move_to_end(key)
        else:
            del self._buffers[key]
        return task

    def _owner_active(self, key: TaskKey) -> bool:
        """派发前过滤：任务已终态或 owner 已失活即丢弃。"""
        record = self.state.tasks.get(key) if self.state is not None else None
        if record is not None and record.status in TERMINAL_STATUSES:
            return False
        if key[0] == 'ws':
            return self.sockets_id is None or key[1] in self.sockets_id
        if key[0] == 'http':
            return self.active_http_jobs is None or key[2] in self.active_http_jobs
        return True
