# coding: utf-8
"""
识别任务处理器

负责监听任务队列、执行识别流水线并将结果返回主进程。

公平调度：按任务轮转取段，防止文件转录饿死旧任务；麦克风段优先处理。
同一任务内保持 FIFO 顺序。
"""

from collections import OrderedDict, deque
from multiprocessing import Queue, parent_process
from multiprocessing.managers import ListProxy
import queue
import time
from .pipeline import TaskPipeline, make_failed_segment
from ..schema import SegmentResult
from ..state import TaskKey, WorkerState, task_key_from_task
from .gpu_boost import GpuBoostManager
from . import logger
from config_server import ServerConfig as Config

# 零等待抢占的类型：mic 实时语音与 cmd 命令永不为凑批而等待
PRIORITY_TYPES = ('mic', 'cmd')


class TaskBuffer:
    """按 task_id 分组缓冲，支持跨任务轮转出队（无状态：不预创建跨段会话）。"""
    def __init__(self, state: WorkerState):
        self.state = state
        self._buffers: OrderedDict[tuple[str, str], deque] = OrderedDict()

    def enqueue(self, task):
        """将任务放入对应 task_id 的缓冲尾部（同任务内 FIFO）。"""
        key = task_key_from_task(task)
        if key not in self._buffers:
            self._buffers[key] = deque()
        self._buffers[key].append(task)

    def pop(self):
        """优先轮转麦克风任务，否则轮转文件任务。"""
        if not self._buffers:
            return None

        key = next(
            (key for key, buf in self._buffers.items() if buf[0].type == 'mic'),
            next(iter(self._buffers)),
        )
        buf = self._buffers[key]
        task = buf.popleft()

        if not buf:
            del self._buffers[key]
        else:
            self._buffers.move_to_end(key)

        return task

    def pop_batch(self, max_size: int) -> list:
        """批量出队：mic / cmd 零等待抢占；否则按跨任务轮转取最多 max_size 条 file。

        队首出现 mic / cmd 时只弹这 1 条，保证实时语音与命令不被凑批拖住；
        全是 file 时沿用 pop() 的跨任务轮转规则（每弹 1 条 move_to_end，
        空 deque 删除），一旦某缓冲的新队首变成 mic / cmd 就停止本批。
        """
        if not self._buffers:
            return []

        priority_key = next(
            (key for key, buf in self._buffers.items()
             if buf[0].type in PRIORITY_TYPES),
            None,
        )
        if priority_key is not None:
            buf = self._buffers[priority_key]
            task = buf.popleft()
            if not buf:
                del self._buffers[priority_key]
            else:
                self._buffers.move_to_end(priority_key)
            return [task]

        tasks = []
        while len(tasks) < max_size:
            key = next(
                (key for key, buf in self._buffers.items() if buf[0].type == 'file'),
                None,
            )
            if key is None:
                break
            buf = self._buffers[key]
            task = buf.popleft()
            if not buf:
                del self._buffers[key]
            else:
                self._buffers.move_to_end(key)
            tasks.append(task)
        return tasks

    def has_priority_task(self) -> bool:
        """缓冲中是否存在 mic / cmd 队首（存在则不得为凑批而等待）。"""
        return any(buf[0].type in PRIORITY_TYPES for buf in self._buffers.values())

    def has_final_task(self) -> bool:
        """缓冲中是否已有 is_final 段（有则不得为凑批而等待，避免拖住任务收尾）。"""
        return any(task.is_final for buf in self._buffers.values() for task in buf)

    def pending_count(self) -> int:
        """缓冲中待处理的总段数。"""
        return sum(len(buf) for buf in self._buffers.values())

    def cleanup_tasks(self, active_checker) -> None:
        """按活跃 owner 清理缓冲任务（worker 无状态后不再有 session 可查）。"""
        for key in list(self._buffers):
            if not active_checker(key):
                logger.debug(f"清理非活跃 owner 的缓冲任务: {key[1][:8]}")
                del self._buffers[key]

    def discard(self, key):
        """丢弃一个已失败任务仍留在轮转缓冲中的段。"""
        self._buffers.pop(key, None)

    @property
    def is_empty(self) -> bool:
        return len(self._buffers) == 0


class TaskHandler:
    """
    任务处理器

    协调输入输出队列与识别引擎之间的任务流。
    支持跨 socket 公平轮转调度。
    """
    def __init__(
        self,
        queue_in: Queue,
        queue_out: Queue,
        sockets_id: ListProxy,
        state: WorkerState,
        active_http_jobs: ListProxy | None = None,
        drain_batch: int | None = None,
    ):
        self.queue_in = queue_in
        self.queue_out = queue_out
        self.sockets_id = sockets_id
        self.active_http_jobs = active_http_jobs
        self.state = state
        # None 沿用全局配置；多 Worker 池由 ProcessManager 传 1，
        # 保证每个 Worker 一次只取 1 段，不囤积共享队列。
        # 显式传入值是硬约束：set_engine 不得因引擎批能力把它放大。
        self._explicit_drain_batch = drain_batch
        self.drain_batch = Config.drain_batch if drain_batch is None else drain_batch

        self.recognizer = None
        self.punc_model = None
        self.aligner = None
        self.pipeline = None

        self.buffer = TaskBuffer(state)
        self.gpu_boost = GpuBoostManager(state)
        self.failed_tasks: set[TaskKey] = set()

    def set_engine(self, recognizer, punc_model=None, aligner=None):
        """注入识别引擎实例并初始化管线"""
        self.recognizer = recognizer
        self.punc_model = punc_model
        self.aligner = aligner
        self.pipeline = TaskPipeline(recognizer, punc_model, aligner, self.state)
        # 批解码引擎需要一次取够一批段才不白等 GPU；显式 drain_batch（多 Worker
        # 池的 1）不动，其余引擎没有 max_batch_size，max() 后仍是原值。
        if self._explicit_drain_batch is None:
            self.drain_batch = max(Config.drain_batch, getattr(recognizer, 'max_batch_size', 1))

    def drain_queue(self) -> bool:
        """单轮最多取入配置数量的任务。Returns: False = 退出信号。"""
        drained = 0
        while True:
            # 获取任务
            try:
                if self.buffer.is_empty:
                    task = self.queue_in.get(timeout=1)
                else:
                    # 缓冲已有待处理任务时无需阻塞等新任务，立即返回继续轮转
                    task = self.queue_in.get_nowait()
            except queue.Empty:
                if self.buffer.is_empty:
                    pp = parent_process()
                    if pp is not None and not pp.is_alive():
                        logger.warning(
                            "TaskHandler 检测到父进程已退出，Worker 停止工作循环"
                        )
                        return False
                    self.cleanup_engines()
                    continue
                else:
                    return True
            except InterruptedError:
                continue
            
            # 判断退出信号
            if task is None:
                return False
            drained += 1

            key = task_key_from_task(task)
            if not self._owner_is_active(key):
                logger.debug(
                    f"跳过非活动 {key[0]} 任务: {task.task_id[:8]}"
                )
                continue

            if key in self.failed_tasks:
                logger.debug(f"跳过已失败任务迟到片段: {task.task_id[:8]}")
                if task.is_final:
                    self.failed_tasks.discard(key)
                continue

            # 任务进入缓冲区
            self.buffer.enqueue(task)
            if drained >= self.drain_batch:
                return True

    def cleanup(self):
        """清理失活 owner 的缓冲任务和 session。"""
        self.state.cleanup_sessions(self.sockets_id, self.active_http_jobs)
        self.buffer.cleanup_tasks(self._owner_is_active)
        self.failed_tasks = {
            key for key in self.failed_tasks if self._owner_is_active(key)
        }

    def _owner_is_active(self, key: TaskKey) -> bool:
        if key[0] == 'ws':
            if self.sockets_id is None:
                raise RuntimeError('WS socket 活跃集合不可用')
            return key[1] in self.sockets_id
        if key[0] == 'http':
            if self.active_http_jobs is None:
                raise RuntimeError('HTTP 活跃任务集合不可用')
            return key[2] in self.active_http_jobs
        raise ValueError(f'未知任务归属类型: {key[0]!r}')

    def cleanup_engines(self):
        """闲置资源清理：对齐器卸载 + GPU 加速取消。"""
        if self.pipeline and self.pipeline.aligner:
            self.pipeline.aligner.check_idle()
        self.gpu_boost.check_idle()

    def handle_command_task(self, task):
        """处理命令任务。"""
        self.gpu_boost.handle_command(task)

    def handle_audio_task(self, task):
        """处理音频识别任务：无状态单段推理，回传单段增量 SegmentResult。"""
        key = task_key_from_task(task)
        if key in self.failed_tasks:
            return
        try:
            segment = self.pipeline.process_segment(task)
        except Exception as e:
            self.failed_tasks.add(key)
            self.buffer.discard(key)
            segment = SegmentResult(
                task_id=task.task_id,
                socket_id=task.socket_id,
                type=task.type,
                seq_no=task.seq_no,
                owner_kind=task.owner_kind,
                error_code='inference_failed',
                error_message=(
                    f"推理片段 offset={task.offset:.3f}s，"
                    f"{type(e).__name__}: {e}"
                ),
            )
        # process_segment 每次新建 SegmentResult（tokens/timestamps 为独立拷贝），
        # multiprocessing 队列由 feeder 线程异步序列化，交付前无需再快照。
        self.queue_out.put(segment)

    def _coalesce_for_batch(self, target_batch: int, wait_ms: int) -> bool:
        """在有界窗口内为凑批补段。Returns: False = 收到退出信号。

        仅在「全是 file、无 is_final、还没凑满」时才等；一旦等到 mic / cmd /
        is_final 或凑满就立即返回，实时麦克风与任务收尾不会被拖住。
        """
        if target_batch <= 1 or wait_ms <= 0:
            return True
        if self.buffer.has_priority_task() or self.buffer.has_final_task():
            return True
        if self.buffer.pending_count() >= target_batch:
            return True

        deadline = time.monotonic() + wait_ms / 1000.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            try:
                task = self.queue_in.get(timeout=remaining)
            except queue.Empty:
                return True
            if task is None:
                return False

            key = task_key_from_task(task)
            if not self._owner_is_active(key):
                logger.debug(f"跳过非活动 {key[0]} 任务: {task.task_id[:8]}")
                continue
            if key in self.failed_tasks:
                logger.debug(f"跳过已失败任务迟到片段: {task.task_id[:8]}")
                if task.is_final:
                    self.failed_tasks.discard(key)
                continue

            self.buffer.enqueue(task)
            if (self.buffer.pending_count() >= target_batch
                    or self.buffer.has_priority_task()
                    or self.buffer.has_final_task()):
                return True

    def handle_audio_batch(self, tasks: list):
        """批量文件段：一次 GPU 批解码 + 逐段隔离失败，按顺序回传 SegmentResult。

        decode_streams 整批抛异常时本批全部标失败并各回一条错误段；
        单段对齐/校验失败只标该段，同批其余段照常交付。
        """
        try:
            segments = self.pipeline.process_segments_batch(tasks)
        except Exception as e:
            # 整批失败影响本批全部段，必须留一条可见日志（单条路径靠父进程
            # ReorderMerger 的 error_code 上报；整批失败容易被误读成「没输出」）
            logger.error(
                f"批量推理失败，本批 {len(tasks)} 段全部标记 inference_failed: {e}",
                exc_info=True,
            )
            for task in tasks:
                key = task_key_from_task(task)
                self.failed_tasks.add(key)
                self.buffer.discard(key)
                self.queue_out.put(make_failed_segment(task, e))
            return

        for task, segment in zip(tasks, segments):
            if segment.error_code:
                key = task_key_from_task(task)
                self.failed_tasks.add(key)
                self.buffer.discard(key)
            self.queue_out.put(segment)

    def loop(self):
        """核心任务循环：drain 队列 → 清理断连 → 轮转执行一个（或一批）。"""
        logger.info("TaskHandler 开始工作循环 (公平调度)")

        while True:
            try:
                if not self.drain_queue():
                    break

                # 仅当引擎真正提供批解码能力时才走批路径；其余引擎行为不变
                if hasattr(self.recognizer, 'decode_streams'):
                    batch_cap = getattr(self.recognizer, 'max_batch_size', 1)
                else:
                    batch_cap = 1

                if batch_cap > 1:
                    if not self._coalesce_for_batch(
                        batch_cap, getattr(self.recognizer, 'batch_wait_ms', 0)
                    ):
                        break
                    tasks = self.buffer.pop_batch(batch_cap)
                else:
                    task = self.buffer.pop()
                    tasks = [] if task is None else [task]

                if not tasks:
                    continue

                if len(tasks) > 1:
                    self.handle_audio_batch(tasks)
                elif tasks[0].type == 'cmd':
                    self.handle_command_task(tasks[0])
                else:
                    self.handle_audio_task(tasks[0])

                self.cleanup()
            except InterruptedError:
                continue
            except Exception:
                logger.error("TaskHandler 出现未预期异常，识别进程退出", exc_info=True)
                raise

        logger.info("TaskHandler 工作循环结束")
