# coding: utf-8
"""
服务端状态管理模块

提供 ServerState (主进程) 和 WorkerState (子进程) 类。
"""

from __future__ import annotations
import asyncio
import time
from dataclasses import dataclass, field
from multiprocessing import Queue, Process
from multiprocessing.managers import ListProxy
from typing import TYPE_CHECKING, Dict, Optional

import websockets
from rich.console import Console

from core.server.schema import Result, RecognitionSession
from core.tools.build_info import get_git_sha


OWNER_KINDS = frozenset({'ws', 'http'})
TaskKey = tuple[str, str, str]
TERMINAL_STATUSES = frozenset({'DONE', 'FAILED'})

# R7：共享上限里固定留给 WS 的名额。HTTP 文件任务是可选功能，不得挤掉既有默认的
# 实时语音入口（design.md 保留清单含「mic 优先不变」），因此 max_tasks 中恒定
# 预留 WS_RESERVED_SLOTS 个名额只给 WS；HTTP 准入最多把共享总量用到
# max_tasks - WS_RESERVED_SLOTS。默认 max_tasks=8 → HTTP 最多同时占 6 个名额。
WS_RESERVED_SLOTS = 2

# WS 任务「进展」的四处打点。缺任何一处，看门狗都会在正常推进的任务上误判停滞，
# 或在真正停滞的任务上永不触发。
PROGRESS_UPLOAD = 'upload'      # 读到一帧上行数据
PROGRESS_DECODE = 'decode'      # 解码器吐出一块 PCM
PROGRESS_SUBMIT = 'submit'      # 提交一个片段
PROGRESS_RESULT = 'result'      # 确认一个片段结果

PROGRESS_LABELS = {
    PROGRESS_UPLOAD: '上传',
    PROGRESS_DECODE: '解码',
    PROGRESS_SUBMIT: '片段提交',
    PROGRESS_RESULT: '结果回传',
}

# 任务当前所处的处理阶段（与上面「最后一次进展的阶段」是两个事实）。
# 压缩任务的解码器一旦启动就整个任务都处于解码阶段：此时若看门狗到点，
# 停滞点在服务端解码链路还是客户端没继续发，只看时间戳区分不出来。
PHASE_UPLOAD = 'upload'
PHASE_DECODE = 'decode'
PHASE_LABELS = {PHASE_UPLOAD: '上传', PHASE_DECODE: '解码'}


class CounterUnavailable(RuntimeError):
    """共享预算的 DB 侧计数来源已失效（HTTP listener 正在停机）。

    与「HTTP 从未启用」（``state.http_active_job_counter is None``，压根没有 SQLite
    可数）是两回事。那种情况下退化为纯内存口径是正确的；本异常表示**曾经有** SQLite
    存储、此刻正在拆，因此绝不能按内存口径放行——那会漏掉仍在 ``jobs`` 表里排队的
    Job，把共享上限静默突破。停机窗口内的准入必须显式失败。
    """


def http_job_budget(max_tasks: int) -> int:
    """共享上限里 HTTP 可占的名额：max_tasks - WS_RESERVED_SLOTS。

    单一来源：HttpServer 的准入判定与 HttpStore 事务内的 DB 兜底都调它，
    两处因此不会各自漂移出两个不同的数字（历史上正是 8 与 6 两个数并存）。
    """
    return max_tasks - WS_RESERVED_SLOTS


def derive_owner_id(owner_kind: str, task_id: str, socket_id: str = '') -> str:
    """从真实任务字段推导归属 ID，不在状态中复制保存 owner_id。"""
    if owner_kind not in OWNER_KINDS:
        raise ValueError(f'未知任务归属类型: {owner_kind!r}')
    if not task_id:
        raise ValueError('task_id 不能为空')
    if owner_kind == 'ws':
        if not socket_id:
            raise ValueError('ws 任务必须携带 socket_id')
        return socket_id
    if socket_id:
        raise ValueError('http 任务的 socket_id 必须为空')
    return task_id


def make_task_key(owner_kind: str, task_id: str, socket_id: str = '') -> TaskKey:
    """所有主/子进程消费者共用的稳定任务键。"""
    return (
        owner_kind,
        derive_owner_id(owner_kind, task_id, socket_id),
        task_id,
    )


def task_key_from_task(task) -> TaskKey:
    return make_task_key(task.owner_kind, task.task_id, task.socket_id)


def task_key_from_result(result: Result) -> TaskKey:
    return make_task_key(result.owner_kind, result.task_id, result.socket_id)


async def count_active_tasks(state) -> int:
    """共享活动任务总量：WS 与 HTTP 准入判定的唯一原语。

    总量 = 内存 ``state.tasks`` 中的非终态记录（WS 与已登记的运行中 HTTP）
    **加上** SQLite ``jobs`` 表中 QUEUED+RUNNING 的 HTTP Job。这两处的并集才是
    「服务端此刻真正在忙的任务数」：排队中的 HTTP Job 只存在于 SQLite（运行闸门
    未放行，``begin_task`` 尚未执行），已放行的运行中 HTTP Job 两处都有。

    去重规则（必须显式，不可省）：一个 HTTP Job 在其被 ``mark_running`` 置为
    RUNNING 之后、转入终态之前，**同时**存在于内存 ``state.tasks`` 与 DB 的
    QUEUED+RUNNING 集合中——这不是瞬态，而是整个识别期间的常态。因此以内存记录
    为准，从 DB 集合里扣除已在内存登记的 job_id，只数一次。反向的窗口不存在：
    ``begin_task`` 在 ``mark_running`` 之后同步执行（其间无 await），DB 转 RUNNING
    到内存登记之间不可能被别的协程观测到。

    DB 计数来源是 ``state.http_active_job_counter``（零参协程），由 HttpServer 注入
    并强制走受监督的单 I/O worker 线程——SQLite 连接绑定该线程，跨线程直接用会抛
    ``sqlite3.ProgrammingError``。

    两种「拿不到 DB 计数」必须区分开，不得混为一谈：

    * ``http_active_job_counter is None`` —— **HTTP 从未启用**，根本没有 SQLite 存储，
      此时总量退化为纯内存口径是正确的。
    * 计数来源在停机期间被换成会抛 ``CounterUnavailable`` 的桩 —— **正在停机**，
      此时必须 fail-loud 上抛，绝不退化为内存口径（否则漏数排队 Job、静默放行）。

    exclude_key 已删除：全仓零调用方，按「不新增没有第二消费者的抽象」直接删掉，
    而不是为它补一套排除逻辑。

    调用方必须在 ``state.admission_lock`` 内调用，并把「登记」（WS 的 ``begin_task``、
    HTTP 的 Job 落库）放进**同一个**临界区。只锁计数不锁登记等于没锁：两个协程可以
    都读到未达上限的计数、各自通过判定，再先后登记，静默越过 max_tasks。
    """
    ensure_server_runtime(state)
    memory_keys = [
        key
        for key, record in state.tasks.items()
        if record.status not in TERMINAL_STATUSES
    ]
    counter = state.http_active_job_counter
    # None 只表示「HTTP 从未启用」；停机中的失效会由桩协程抛 CounterUnavailable 上抛，
    # 不在这里捕获——静默退化成内存口径就是漏数排队 Job、静默放行。
    db_job_ids = set(await counter()) if counter is not None else set()
    # 已登记的运行中 HTTP 由内存侧计入，DB 侧不再重复计数
    registered_http = {key[2] for key in memory_keys if key[0] == 'http'}
    return len(memory_keys) + len(db_job_ids - registered_http)


@dataclass
class TaskLifecycle:
    status: str = 'RECEIVING'
    segment_slots: asyncio.Semaphore | None = None
    terminal_event: asyncio.Event = field(default_factory=asyncio.Event)
    started_at: float = field(default_factory=time.monotonic)
    # WS 上行进展看门狗的唯一时钟来源（全仓统一 time.monotonic，不用 loop.time）：
    # last_progress_at 是「最近一次进展」的时刻，progress_stage 是那次进展的
    # 阶段，phase 是任务当前所处的处理阶段。三者只对 WS 路径维护，
    # 巡检判据按 key[0] == 'ws' 限定。
    last_progress_at: float = field(default_factory=time.monotonic)
    progress_stage: str = PROGRESS_UPLOAD
    phase: str = PHASE_UPLOAD
    samples_total: int = 0
    segments: int = 0
    declared_encoding: str | None = None
    encoding: str = 'v1'
    encoding_set: bool = False
    error_code: str | None = None
    # 台账口径（全部在主进程内用 time.monotonic 维护，缺失时台账写 null）：
    # source 是音频来源（mic/file），recv_done_at 是收齐末帧的时刻，
    # infer_s / infer_segments 是各段 worker 纯推理耗时之和与计数。
    source: str | None = None
    recv_done_at: float | None = None
    infer_s: float | None = None
    infer_segments: int = 0


if TYPE_CHECKING:
    from .app import CapsWriterServer

# Rich console 用于控制台输出（服务端统一使用此实例）
console = Console(highlight=False)


@dataclass
class ServerState:
    """
    主进程运行状态
    
    存储服务端主进程运行时的共享状态：
    - sockets: WebSocket 连接字典，以 socket_id 为键
    - sockets_id: 跨进程的 socket ID 列表（由 Manager 创建）
    - queue_in: 任务输入队列（主进程 -> 识别进程）
    - queue_out: 结果输出队列（识别进程 -> 主进程）
    - recognize_process: 识别子进程句柄
    """
    app: Optional[CapsWriterServer] = None

    # WebSocket 连接池
    sockets: Dict[str, websockets.WebSocketServerProtocol] = field(default_factory=dict)
    
    # 跨进程共享的 socket ID 列表（需要用 Manager().list() 初始化）
    sockets_id: Optional[ListProxy] = None
    
    # 消息队列
    queue_in: Queue = field(default_factory=Queue)
    queue_out: Queue = field(default_factory=Queue)

    # 识别子进程（多 Worker 池下为全池列表；recognize_process 保留兼容单进程消费者）
    recognize_processes: list[Process] = field(default_factory=list)
    recognize_process: Optional[Process] = None

    # 服务启动时读取的代码版本，供 /health 报告。
    git_sha: str = field(default_factory=get_git_sha)

    tasks: Dict[TaskKey, TaskLifecycle] = field(default_factory=dict)
    connection_tasks: Dict[str, TaskKey] = field(default_factory=dict)
    out_queues: Dict[str, asyncio.Queue] = field(default_factory=dict)
    sender_tasks: Dict[str, asyncio.Task] = field(default_factory=dict)
    # ws_recv 接收协程本体（按 socket_id 登记）。进展看门狗到点时必须 cancel
    # 它，而不是只关 socket：关 socket 解不开解码阶段的互等，会留下泄漏的
    # 协程与 ffmpeg 子进程。
    handler_tasks: Dict[str, asyncio.Task] = field(default_factory=dict)
    # (TaskKey, seq_no) 在途段：seq_no -> submitted_at（兼容旧单测手造的 deque 夹具）
    pending_segments: Dict[TaskKey, dict] = field(default_factory=dict)
    # 父进程单份外置标点模型（ProcessManager 按就绪负载 needs_punc 按需加载）
    punc_model: object = None
    # 父进程有序重排合并器（ws_send 启动时按需创建；测试骨架可预置）
    reorder_merger: object = None
    # HTTP runner 注册的稳定 job_id；由 Manager().list() 跨进程共享。
    active_http_jobs: Optional[ListProxy] = None
    # E3 注入持久结果消费者；E1 不实现其存储语义。
    http_result_sink: object = None
    # R7：共享预算的 DB 侧计数来源（零参协程，返回 QUEUED+RUNNING 的 job_id 集合）。
    # 由 HttpServer 注入，内部走受监督的单 I/O worker 线程；未启用 HTTP 时为 None。
    http_active_job_counter: object = None
    # R7：共享准入锁。WS 首帧与 HTTP commit 两条准入路径共用它，把「计数 → 判定 →
    # 登记」变成互斥的临界区。由 ensure_server_runtime 初始化。
    admission_lock: Optional[asyncio.Lock] = None



@dataclass
class WorkerState:
    """
    识别子进程运行状态
    
    存储识别 Worker 进程运行时的状态：
    - sessions: 活跃识别会话，以 task_id 为键
    """
    # 识别会话集
    sessions: Dict[TaskKey, RecognitionSession] = field(init=False)

    def __post_init__(self):
        self.sessions = {}
    
    # GPU 加速状态
    gpu_boosted: bool = False       # 当前是否已执行 GPU 加速
    gpu_last_active: float = 0.0    # 上次任务活跃时间，用于超时取消加速

    def get_session(
        self,
        task_id: str,
        socket_id: str = '',
        source: str = '',
        owner_kind: str = 'ws',
    ) -> RecognitionSession:
        """获取或创建识别会话"""
        key = make_task_key(owner_kind, task_id, socket_id)
        if key not in self.sessions:
            result = Result(
                task_id=task_id,
                socket_id=socket_id,
                type=source,
                owner_kind=owner_kind,
            )
            self.sessions[key] = RecognitionSession(task_id=task_id, result=result)
        return self.sessions[key]
    
    def cleanup_sessions(
        self,
        sockets_id: ListProxy,
        active_http_jobs: Optional[ListProxy] = None,
    ) -> int:
        """按 owner 清理已断开 WS 与不再活跃的 HTTP session。"""
        stale_ids = []
        for key, session in list(self.sessions.items()):
            owner_kind = session.result.owner_kind
            if owner_kind == 'ws':
                stale = session.result.socket_id not in sockets_id
            elif owner_kind == 'http':
                if active_http_jobs is None:
                    raise RuntimeError('HTTP 活跃任务集合不可用')
                stale = session.result.task_id not in active_http_jobs
            else:
                raise ValueError(f'未知任务归属类型: {owner_kind!r}')
            if stale:
                stale_ids.append(key)
        for key in stale_ids:
            self.sessions.pop(key, None)
        if stale_ids:
            from . import logger
            logger.debug(f"清理了 {len(stale_ids)} 个已断开连接的 session")
        return len(stale_ids)


def ensure_server_runtime(state) -> None:
    """为生产态与测试骨架补齐连接任务运行时字段。"""
    defaults = {
        'tasks': {},
        'connection_tasks': {},
        'out_queues': {},
        'sender_tasks': {},
        'handler_tasks': {},
        'pending_segments': {},
        'active_http_jobs': None,
        'http_result_sink': None,
        'http_active_job_counter': None,
        'punc_model': None,
        'reorder_merger': None,
        'recognize_processes': [],
    }
    for name, value in defaults.items():
        if not hasattr(state, name):
            setattr(state, name, value)
    # R7：admission_lock 是 dataclass 字段，默认值就是 None，因此不能靠上面的
    # hasattr 分支填。asyncio.Lock 构造不绑定事件循环（3.10+ 惰性取 loop），
    # 在同步装配期创建是安全的。
    if getattr(state, 'admission_lock', None) is None:
        state.admission_lock = asyncio.Lock()


def begin_task(state, key: TaskKey, max_inflight_segments: int = 4) -> None:
    ensure_server_runtime(state)
    owner_kind, owner_id, task_id = key
    if owner_kind == 'ws':
        derive_owner_id(owner_kind, task_id, owner_id)
    elif owner_kind == 'http':
        derive_owner_id(owner_kind, task_id)
        if state.active_http_jobs is None:
            raise RuntimeError('HTTP 活跃任务集合不可用')
        if task_id not in state.active_http_jobs:
            raise RuntimeError(f'HTTP 任务未注册为活跃任务: {task_id}')
    else:
        raise ValueError(f'未知任务归属类型: {owner_kind!r}')
    if owner_kind == 'ws':
        previous = state.connection_tasks.get(owner_id)
        # 同一连接重开任务会直接丢掉旧记录：旧任务若尚未终态，必须先补
        # 一条台账，否则「每个 begin_task 恰好一条台账」在覆盖路径上丢失。
        # 这里不走 transition_terminal：HTTP owner 释放路径有独立的位置表
        # 约束，覆盖只发生在 WS 连接内，不释放 HTTP owner。
        if previous is not None and previous != key:
            _ledger_superseded(state, previous)
            state.tasks.pop(previous, None)
    state.tasks[key] = TaskLifecycle(
        segment_slots=asyncio.Semaphore(max_inflight_segments)
    )
    if owner_kind == 'ws':
        state.connection_tasks[owner_id] = key
    state.pending_segments[key] = {}
    merger = getattr(state, 'reorder_merger', None)
    if merger is not None:
        merger.drop_task(key)


def register_http_job(state, job_id: str) -> None:
    """在 HTTP runner 首次入队前登记稳定 job_id。"""
    ensure_server_runtime(state)
    if state.active_http_jobs is None:
        raise RuntimeError('HTTP 活跃任务集合不可用')
    if not job_id:
        raise ValueError('HTTP job_id 不能为空')
    if job_id not in state.active_http_jobs:
        state.active_http_jobs.append(job_id)


def set_task_draining(state, key: TaskKey) -> bool:
    record = state.tasks.get(key)
    if record is None or record.status != 'RECEIVING':
        return False
    record.status = 'DRAINING'
    return True


def transition_terminal(state, key: TaskKey, status: str, code: str | None = None) -> bool:
    """集中完成任务唯一终态转移；已终态或未知任务不重复转移。

    已受理任务的台账唯一写端：每次真正转移恰好写一条。``FAILED`` 必须
    携带非空错误码（显式 code 或任务记录上已有的 error_code），否则直接抛
    ``ValueError`` 且不改变任务状态。
    """
    if status not in {'DONE', 'FAILED'}:
        raise ValueError(f'非法任务终态: {status}')
    if key[0] not in OWNER_KINDS:
        raise ValueError(f'未知任务归属类型: {key[0]!r}')
    derive_owner_id(key[0], key[2], key[1] if key[0] == 'ws' else '')
    ensure_server_runtime(state)
    record = state.tasks.get(key)
    if record is None or record.status in {'DONE', 'FAILED'}:
        return False
    resolved_code = code or record.error_code
    if status == 'FAILED' and not resolved_code:
        raise ValueError(
            f'FAILED 终态必须携带非空 code: task={key[2]} owner={key[1]}'
        )
    record.status = status
    record.error_code = resolved_code
    record.terminal_event.set()
    record.segment_slots = None
    if key[0] == 'ws':
        if state.connection_tasks.get(key[1]) == key:
            state.connection_tasks.pop(key[1], None)
    else:
        if state.active_http_jobs is None:
            raise RuntimeError('HTTP 活跃任务集合不可用')
        if key[2] in state.active_http_jobs:
            state.active_http_jobs.remove(key[2])
    state.pending_segments.pop(key, None)
    merger = getattr(state, 'reorder_merger', None)
    if merger is not None:
        merger.drop_task(key)
    ledger_record = _task_ledger_record(state, key, record)
    from . import logger
    logger.info(_task_end_message(ledger_record))
    from .task_ledger import emit_task
    emit_task(ledger_record)
    return True


def _ledger_superseded(state, key: TaskKey) -> None:
    """被同连接新任务覆盖的旧任务：就地标终态并补唯一一条台账。

    只处理尚未终态的记录；已终态的记录早先已经写过台账，不重复写。
    """
    record = state.tasks.get(key)
    if record is None or record.status in {'DONE', 'FAILED'}:
        return
    record.status = 'FAILED'
    record.error_code = 'superseded'
    record.terminal_event.set()
    record.segment_slots = None
    state.pending_segments.pop(key, None)
    merger = getattr(state, 'reorder_merger', None)
    if merger is not None:
        merger.drop_task(key)
    ledger_record = _task_ledger_record(state, key, record)
    from . import logger
    logger.info(_task_end_message(ledger_record))
    from .task_ledger import emit_task
    emit_task(ledger_record)


def note_audio_received(state, key: TaskKey, source: str) -> None:
    """登记音频已收齐：来源与收齐时刻各只写一次（重复末帧不覆盖）。"""
    record = state.tasks.get(key)
    if record is None or record.status in {'DONE', 'FAILED'}:
        return
    if record.source is None:
        record.source = source
    if record.recv_done_at is None:
        record.recv_done_at = time.monotonic()


def note_segment_infer(state, key: TaskKey, infer_s: float | None) -> None:
    """累加一段 worker 回传的纯推理耗时；None（空段/未计时）不计入。"""
    if infer_s is None:
        return
    record = state.tasks.get(key)
    if record is None:
        return
    record.infer_s = infer_s if record.infer_s is None else record.infer_s + infer_s
    record.infer_segments += 1


def _seconds(value: float | None) -> float | None:
    """耗时口径：缺失保持 None（台账写 JSON null），有值时截到毫秒。"""
    if value is None:
        return None
    return round(value, 6)


def _task_ledger_record(state, key: TaskKey, record: TaskLifecycle) -> dict:
    """终态台账与 task_end 日志的同一份事实：缺失的数值量保持 None。"""
    from config_server import ServerConfig as Config

    now = time.monotonic()
    recv_s = (
        None if record.recv_done_at is None
        else record.recv_done_at - record.started_at
    )
    tail_s = None if record.recv_done_at is None else now - record.recv_done_at
    return {
        'git_sha': getattr(state, 'git_sha', None),
        'model': Config.model_type,
        'owner_kind': key[0],
        'owner': key[1],
        'task_id': key[2],
        'status': 'done' if record.status == 'DONE' else 'failed',
        'code': record.error_code,
        'source': record.source,
        'encoding': record.encoding,
        'audio_s': round(record.samples_total / 16000, 6),
        'wall_s': _seconds(now - record.started_at),
        'recv_s': _seconds(recv_s),
        'tail_s': _seconds(tail_s),
        'infer_s': _seconds(record.infer_s),
        'infer_segments': record.infer_segments,
        'segments': record.segments,
    }


def _fmt_metric(value) -> str:
    return '-' if value is None else f'{value:.3f}'


def _task_end_message(record: dict) -> str:
    """task_end 日志与台账同源：缺失量打 '-' 而不是 0，不再单独口径。"""
    return (
        f"task_end owner_kind={record['owner_kind']} owner={record['owner']} "
        f"task={record['task_id']} status={record['status']} "
        f"code={record['code'] or '-'} "
        f"duration_s={record['audio_s']:.3f} "
        f"elapsed_s={_fmt_metric(record['wall_s'])} "
        f"recv_s={_fmt_metric(record['recv_s'])} "
        f"tail_s={_fmt_metric(record['tail_s'])} "
        f"infer_s={_fmt_metric(record['infer_s'])} "
        f"segments={record['segments']} encoding={record['encoding']}"
    )


def note_ws_progress(state, key: TaskKey, stage: str) -> None:
    """登记 WS 任务的一次进展（看门狗四处打点之一）。

    刻意不做「阶段是否合法」「是否为终态」的防御判断：四个打点都是本仓内部
    调用点，写错阶段属于编程错误，让它在 message 拼装处显形，而不是被静默吞掉。
    """
    record = state.tasks.get(key)
    if record is None:
        return
    record.last_progress_at = time.monotonic()
    record.progress_stage = stage


def set_ws_phase(state, key: TaskKey, phase: str) -> None:
    """登记 WS 任务当前所处的处理阶段（与进展时刻无关，不刷新时间戳）。"""
    record = state.tasks.get(key)
    if record is not None:
        record.phase = phase


def register_segment_submission(state, key: TaskKey, submitted_at: float,
                                seq_no: Optional[int] = None) -> None:
    """登记一个在途段：dict 按 seq_no 精确登记（无 seq_no 时退化为顺序键），
    兼容旧单测手动塞入的 deque 夹具。"""
    ensure_server_runtime(state)
    pending = state.pending_segments.setdefault(key, {})
    if isinstance(pending, dict):
        pending[seq_no if seq_no is not None else len(pending)] = submitted_at
    else:
        pending.append(submitted_at)
    if key[0] == 'ws':
        note_ws_progress(state, key, PROGRESS_SUBMIT)


def acknowledge_segment_result(state, key: TaskKey, seq_no: Optional[int] = None) -> None:
    """确认一个在途段：dict 优先按 seq_no 精确弹出（无 seq_no 时弹最早一段），
    命中后才释放在途名额；deque 夹具保持 popleft() 兼容。"""
    ensure_server_runtime(state)
    pending = state.pending_segments.get(key)
    if pending:
        if isinstance(pending, dict):
            if seq_no is not None:
                hit = pending.pop(seq_no, None)
            else:
                hit = pending.pop(min(pending)) if pending else None
        else:
            hit = pending.popleft()
        if hit is not None:
            record = state.tasks.get(key)
            if record is not None and record.segment_slots is not None:
                record.segment_slots.release()
            if not pending:
                state.pending_segments.pop(key, None)
    if key[0] == 'ws':
        note_ws_progress(state, key, PROGRESS_RESULT)


def release_terminal_task(state, key: TaskKey) -> None:
    """终态后释放 HTTP 任务的运行态记录。

    只有已终态的任务可以释放：非终态记录一旦被清掉，runner 就会误以为该任务
    已结束并停止提交后续段。结果 sink 与 runner 共用这一个出口，保证
    「持久化或可靠 FAILED 之后才释放」这条不变式只有一处实现。
    """
    record = state.tasks.get(key)
    if record is not None and record.status in {'DONE', 'FAILED'}:
        state.tasks.pop(key, None)
        from . import logger
        logger.debug(f"已释放终态 HTTP 任务运行态记录 task={key[2]}")
