# coding: utf-8
"""Consume dispatched audio segments and return independent recognition results."""

from collections import OrderedDict, deque
from multiprocessing import Queue, parent_process
import queue
import time

from config_server import ServerConfig as Config
from core.logger import get_logger
from ..state import TaskKey, task_key_from_task
from .pipeline import TaskPipeline, make_failed_segment

logger = get_logger('server')

# 有界失败任务抑制表：防止已失败的非末段任务后续已入队的尾段/EOF 被发成正常终态
_MAX_FAILED_TASKS = 1024


def _parent_exited() -> bool:
    parent = parent_process()
    return parent is not None and not parent.is_alive()


class TaskHandler:
    def __init__(self, queue_in: Queue, queue_out: Queue, drain_batch: int | None = None):
        self.queue_in = queue_in
        self.queue_out = queue_out
        self._explicit_drain_batch = drain_batch
        self.drain_batch = Config.drain_batch if drain_batch is None else drain_batch
        self.recognizer = None
        self.pipeline = None
        self.buffer = deque()
        self._failed_tasks: OrderedDict[TaskKey, None] = OrderedDict()

    def set_engine(self, recognizer, punc_model=None, aligner=None):
        self.recognizer = recognizer
        self.pipeline = TaskPipeline(recognizer, punc_model, aligner)
        if self._explicit_drain_batch is None:
            self.drain_batch = max(Config.drain_batch, getattr(recognizer, 'max_batch_size', 1))

    def drain_queue(self, limit: int | None = None) -> bool:
        """Fill the local FIFO without blocking once it has work; False means stop."""
        limit = self.drain_batch if limit is None else limit
        while len(self.buffer) < limit:
            try:
                task = self.queue_in.get_nowait() if self.buffer else self.queue_in.get(timeout=1)
            except queue.Empty:
                if self.buffer:
                    break
                if _parent_exited():
                    self.queue_out.cancel_join_thread()
                    logger.warning('TaskHandler 检测到父进程已退出，Worker 停止工作循环')
                    return False
                if self.pipeline and self.pipeline.aligner:
                    self.pipeline.aligner.check_idle()
                continue
            if task is None:
                return False
            self.buffer.append(task)
        return True

    def _coalesce_for_batch(self, target_batch: int, wait_ms: int) -> bool:
        """Wait briefly only for an incomplete batch of non-final file segments."""
        if wait_ms <= 0 or any(t.type != 'file' or t.is_final for t in self.buffer):
            return True
        deadline = time.monotonic() + wait_ms / 1000.0
        while len(self.buffer) < target_batch:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                task = self.queue_in.get(timeout=remaining)
            except queue.Empty:
                break
            if task is None:
                return False
            self.buffer.append(task)
            if task.type != 'file' or task.is_final:
                break
        return True

    def _take_batch(self, limit: int) -> list:
        if not self.buffer:
            return []
        tasks = [self.buffer.popleft()]
        if tasks[0].type == 'file':
            while len(tasks) < limit and self.buffer and self.buffer[0].type == 'file':
                tasks.append(self.buffer.popleft())
        return tasks

    def _should_skip_failed(self, task) -> bool:
        """若该任务此前已有非末段失败，跳过已入队的迟到片段；收到 is_final 后释放记录。"""
        key = task_key_from_task(task)
        if key not in self._failed_tasks:
            return False
        logger.debug(f'跳过已失败任务迟到片段: {task.task_id[:8]}')
        if task.is_final:
            self._failed_tasks.pop(key, None)
        return True

    def _remember_failed(self, task) -> None:
        """仅记录非末段失败任务，按 LRU 上限淘汰避免单进程内存无限增长。"""
        key = task_key_from_task(task)
        if task.is_final:
            self._failed_tasks.pop(key, None)
            return
        self._failed_tasks[key] = None
        self._failed_tasks.move_to_end(key)
        while len(self._failed_tasks) > _MAX_FAILED_TASKS:
            self._failed_tasks.popitem(last=False)

    def handle_audio_task(self, task):
        if self._should_skip_failed(task):
            return
        try:
            segment = self.pipeline.process_segment(task)
        except Exception as exc:
            self._remember_failed(task)
            segment = make_failed_segment(task, exc)
        self.queue_out.put(segment)

    def handle_audio_batch(self, tasks: list):
        active_tasks = [task for task in tasks if not self._should_skip_failed(task)]
        if not active_tasks:
            return
        try:
            segments = self.pipeline.process_segments_batch(active_tasks)
        except Exception as exc:
            logger.error(
                f'批量推理失败，本批 {len(active_tasks)} 段全部标记 inference_failed: {exc}',
                exc_info=True,
            )
            for task in active_tasks:
                self._remember_failed(task)
                self.queue_out.put(make_failed_segment(task, exc))
            return
        for task, segment in zip(active_tasks, segments):
            if segment.error_code:
                self._remember_failed(task)
            self.queue_out.put(segment)

    def loop(self):
        logger.info('TaskHandler 开始工作循环')
        batch_cap = (
            getattr(self.recognizer, 'max_batch_size', 1)
            if hasattr(self.recognizer, 'decode_streams') else 1
        )
        while True:
            try:
                if not self.drain_queue(self.drain_batch if batch_cap > 1 else 1):
                    break
                if batch_cap > 1 and not self._coalesce_for_batch(
                    batch_cap, getattr(self.recognizer, 'batch_wait_ms', 0)
                ):
                    break
            except InterruptedError:
                continue
            except (EOFError, OSError) as exc:
                # A parent killed partway through a frame may yield OSError instead of EOF.
                if not isinstance(exc, EOFError) and not _parent_exited():
                    raise
                self.queue_out.cancel_join_thread()
                break

            tasks = self._take_batch(batch_cap)
            if len(tasks) > 1:
                self.handle_audio_batch(tasks)
            elif tasks:
                self.handle_audio_task(tasks[0])

        logger.info('TaskHandler 工作循环结束')
