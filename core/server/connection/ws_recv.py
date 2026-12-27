# coding: utf-8
"""
WebSocket 接收处理模块

处理客户端发送的音频数据，进行分段和缓冲，提交到识别队列。
"""

import asyncio
import binascii
import json
import os
import time
from base64 import b64decode

import numpy as np
import websockets

from ..state import console
from ..state import (
    CounterUnavailable,
    PHASE_DECODE,
    PROGRESS_DECODE,
    PROGRESS_UPLOAD,
    begin_task,
    count_active_tasks,
    ensure_server_runtime,
    make_task_key,
    note_audio_received,
    note_ws_progress,
    register_segment_submission,
    set_ws_phase,
    transition_terminal,
    set_task_draining,
)
from ..schema import Task
from .. import segmenter as shared_segmenter
from ..segmenter import PcmSegmenter
from config_server import (
    ServerConfig as Config,
)
from core.protocol import AudioMessage
from core.constants import AudioFormat
from core.tools.my_status import Status
from .segmenter import get_cut_finder
from .audio_decoder import AudioDecodeError, AudioDecoder
from .. import logger
from .ws_send import queue_error_and_close
from ..task_ledger import emit_rejected


# 麦克风接收状态指示器
status_mic = Status('正在接收音频', spinner='point')
MAX_AUDIO_FRAME_BYTES = 64 * 1024 * 1024
SAMPLES_TOTAL_TOLERANCE = 16000


class AudioCache(PcmSegmenter):
    """
    音频缓冲区

    用于缓存接收到的音频数据，直到达到分段阈值后提交处理。
    """
    def __init__(self):
        super().__init__()
        self.task_id: str | None = None
        self.segmentation_params: tuple[float, float] | None = None
        self.started = False
        self.decoder: AudioDecoder | None = None
        self.decoder_task: asyncio.Task | None = None

    def reset(self) -> None:
        """重置缓冲区"""
        super().reset()
        self.task_id = None
        self.segmentation_params = None
        self.started = False
        self.decoder = None
        self.decoder_task = None


def _validate_segmentation(msg: AudioMessage, cache: AudioCache) -> None:
    """校验当前帧分段参数，并锁定任务首帧的参数值。

    取值范围与引擎单段上限是无状态共享规则，由 core.server.segmenter 统一提供；
    此处只保留 WS 连接的首帧锁定与缓冲任务匹配语义。
    """
    nominal, overlap = float(msg.seg_duration), float(msg.seg_overlap)
    shared_segmenter.validate_segment_params(nominal, overlap)

    if cache.task_id == msg.task_id:
        first_nominal, first_overlap = cache.segmentation_params
        if nominal != first_nominal:
            raise ValueError(
                f"seg_duration={nominal:g} 与该任务首帧值 {first_nominal:g} 不同"
            )
        if overlap != first_overlap:
            raise ValueError(
                f"seg_overlap={overlap:g} 与该任务首帧值 {first_overlap:g} 不同"
            )
    elif cache.task_id is not None:
        raise ValueError(f"任务 {msg.task_id} 与缓冲任务 {cache.task_id} 不匹配")
    else:
        cache.task_id = msg.task_id
        cache.segmentation_params = (nominal, overlap)


async def _submit_segments(
    msg: AudioMessage,
    cache: AudioCache,
    queue_in,
    socket_id: str,
    state=None,
    is_final: bool = False,
) -> bool:
    """缓冲达到阈值后切分并提交识别任务。

    seg_cut_snap 开启时，在名义切点附近吸附"最不像人声"的断点下刀
    （silero-VAD 优先，RMS 能量兜底），避免硬切在连续语音中间导致
    对齐器时间戳畸变：
    - file 任务：窗口内无可信断点时暂不下刀，等更多音频到达后延长
      搜索（上限 shared_segmenter.effective_max_cut()，按引擎取值，
      保证段长不超过引擎 chunk_size）；
    - mic 任务：音频按 1 倍速实时到达，只在已有缓冲内就地取最优点，
      绝不额外等待，不增加实时反馈延迟。
    """
    cache.configure(
        cut_finder=get_cut_finder() if Config.seg_cut_snap else None,
        engine_segment_limit=shared_segmenter.engine_segment_limit(),
        cut_snap=Config.seg_cut_snap,
        search_before=Config.seg_search_before,
        search_after=Config.seg_search_after,
        max_cut=shared_segmenter.effective_max_cut(),
    )
    segments = await cache.drain_ready(
        source=msg.source,
        nominal=msg.seg_duration,
        overlap=msg.seg_overlap,
        is_final=is_final,
    )
    for segment in segments:
        if not await _submit_pcm_segment(
            msg,
            segment,
            queue_in,
            socket_id,
            state=state,
            websocket=state.sockets.get(socket_id) if state is not None else None,
        ):
            return False
    return True


async def _acquire_segment_slot(state, key, websocket) -> bool:
    """等待本任务的结果名额；终态或断连会取消等待并丢弃信号量。"""
    record = state.tasks.get(key)
    if record is None or record.status in {'DONE', 'FAILED'} or record.segment_slots is None:
        return False

    semaphore = record.segment_slots
    acquire = asyncio.create_task(semaphore.acquire())
    terminal = asyncio.create_task(record.terminal_event.wait())
    closed = asyncio.create_task(websocket.wait_closed())
    waiters = (acquire, terminal, closed)
    # 等名额不再记账、不再推迟任何超时：「信号量被占满」本身就等价于
    # 「有 max_inflight_segments 个片段已提交未确认」，那种时刻本任务由
    # CW_SEGMENT_TIMEOUT 负责（pending_segments 非空），空闲看门狗不适用。
    try:
        done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if terminal in done or closed in done or record.status in {'DONE', 'FAILED'}:
            if acquire.done() and acquire.result():
                semaphore.release()
            if closed in done:
                transition_terminal(state, key, 'FAILED', code='client_disconnected')
            return False
        return True
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def _submit_pcm_segment(
    msg: AudioMessage,
    segment,
    queue_in,
    socket_id: str,
    state=None,
    websocket=None,
) -> bool:
    """把共享 PCM 段绑定到真实 WS Task 并提交到 multiprocessing Queue。"""
    key = make_task_key('ws', msg.task_id, socket_id)
    if state is not None and not await _acquire_segment_slot(
        state, key, websocket
    ):
        return False
    # 拿到名额后分配任务内单调段序号：父进程 ReorderMerger 按它有序重排
    seq_no = 0
    if state is not None:
        record = state.tasks.get(key)
        if record is not None:
            seq_no = record.segments
            record.segments += 1
    task = Task(
        type=msg.source,
        data=segment.data,
        offset=segment.offset,
        task_id=key[2],
        socket_id=socket_id,
        overlap=segment.overlap,
        is_final=segment.is_final,
        time_start=msg.time_start,
        time_submit=time.time(),
        context=msg.context,
        language=msg.language,
        owner_kind='ws',
        seq_no=seq_no,
    )
    queue_in.put(task)
    if state is not None:
        register_segment_submission(state, key, time.monotonic(), seq_no=seq_no)
    logger.debug(
        f"提交音频片段，任务ID: {msg.task_id}, 切点: {segment.offset:.2f}s, "
        f"偏移: {segment.offset}s, 数据大小: {len(segment.data)} bytes"
    )
    return True


def _check_task_duration(samples: int) -> None:
    max_seconds = float(
        (os.environ.get('CW_MAX_TASK_SECONDS') or '14400').strip() or '14400'
    )
    max_samples = max_seconds * AudioFormat.SAMPLE_RATE
    if samples > max_samples:
        raise AudioDecodeError(
            'audio_too_long',
            f"解码后样本数 {samples} 超过时长上限 {max_seconds:g}s",
        )


async def _consume_compressed_pcm(websocket, msg, cache, app) -> bool:
    key = make_task_key('ws', msg.task_id, str(websocket.id))
    async for pcm in cache.decoder.pcm_chunks():
        note_ws_progress(app.state, key, PROGRESS_DECODE)
        data = pcm.astype('<f4', copy=False).tobytes()
        # 走 append 增量扩展内部缓冲，避免经 chunks property 快照来回复制
        cache.append(data)
        record = app.state.tasks[key]
        record.samples_total = cache.byte_count // AudioFormat.BYTES_PER_SAMPLE
        _check_task_duration(record.samples_total)
        if not await _submit_segments(
            msg, cache, app.state.queue_in, key[1], app.state
        ):
            return False
    return True


async def _feed_compressed(cache, data: bytes) -> bool:
    feed = asyncio.create_task(cache.decoder.feed(data))
    try:
        done, _ = await asyncio.wait(
            (feed, cache.decoder_task), return_when=asyncio.FIRST_COMPLETED
        )
        if cache.decoder_task in done:
            cache.decoder_task.result()
            if not feed.done():
                feed.cancel()
                await asyncio.gather(feed, return_exceptions=True)
            return False
        await feed
        return True
    except BaseException:
        if not feed.done():
            feed.cancel()
            await asyncio.gather(feed, return_exceptions=True)
        raise


async def _submit_final_audio(websocket, msg, cache, app, socket_id: str) -> bool:
    if msg.source == 'mic':
        status_mic.stop()
    else:
        print(f'音频文件接收完毕，时长 {cache.total_duration:.2f}s')
        logger.info(f"音频文件接收完毕，任务ID: {msg.task_id}, 时长: {cache.total_duration:.2f}s")

    if not await _submit_segments(
        msg, cache, app.state.queue_in, socket_id, app.state, is_final=True
    ):
        return False
    # 末帧已收齐：之后的耗时属于推理尾延迟，不再计入接收时长
    note_audio_received(
        app.state, make_task_key('ws', msg.task_id, socket_id), source=msg.source
    )
    segment = cache.final_segment(msg.seg_overlap)
    key = make_task_key('ws', msg.task_id, socket_id)
    if not await _acquire_segment_slot(
        app.state, key, websocket
    ):
        return False
    record = app.state.tasks[key]
    seq_no = record.segments
    record.segments += 1
    task = Task(
        type=msg.source,
        data=segment.data,
        offset=segment.offset,
        task_id=key[2],
        socket_id=socket_id,
        overlap=segment.overlap,
        is_final=segment.is_final,
        time_start=msg.time_start,
        time_submit=time.time(),
        context=msg.context,
        language=msg.language,
        owner_kind='ws',
        seq_no=seq_no,
    )
    app.state.queue_in.put(task)
    register_segment_submission(app.state, key, time.monotonic(), seq_no=seq_no)
    logger.debug(f"提交最终片段，任务ID: {msg.task_id}, 数据大小: {len(segment.data)} bytes")
    cache.reset()
    return True


def _verify_samples_total(msg, record) -> None:
    if record.declared_encoding is not None:
        actual = record.samples_total
        if abs(actual - msg.samples_total) > SAMPLES_TOTAL_TOLERANCE:
            raise AudioDecodeError(
                'decode_failed',
                f"samples_total 声明 {msg.samples_total}，实际解码 {actual}，"
                f"差值超过 {SAMPLES_TOTAL_TOLERANCE}",
            )


async def message_handler(websocket, msg: AudioMessage, cache: AudioCache, app) -> bool:
    """按任务编码解码，再交给唯一的缓冲/切段执行者。"""
    global status_mic
    state = app.state
    queue_in = state.queue_in
    key = make_task_key('ws', msg.task_id, str(websocket.id))
    record = state.tasks[key]
    is_start = not cache.started
    cache.started = True

    if is_start and msg.source == 'mic' and Config.gpu_boost_enabled:
        queue_in.put(Task(
            type='cmd', task_id='gpu_boost', data=b'', offset=0, overlap=0,
            socket_id=key[1], is_final=False, time_start=0, time_submit=0,
            command='gpu_boost', owner_kind='ws',
        ))

    encoding = msg.encoding or 'f32le'
    if cache.decoder is None:
        cache.decoder = AudioDecoder(encoding)
    data = b64decode(msg.data, validate=True)
    if len(data) > MAX_AUDIO_FRAME_BYTES:
        raise AudioDecodeError(
            'bad_request',
            f"单帧解码后 {len(data)} bytes 超过上限 {MAX_AUDIO_FRAME_BYTES} bytes",
        )

    if encoding in {'f32le', 's16le'}:
        sample_width = 4 if encoding == 'f32le' else 2
        if len(data) % sample_width:
            raise AudioDecodeError('decode_failed', f"{encoding} 数据长度必须是 {sample_width} 的倍数")
        if encoding == 's16le':
            pcm = np.frombuffer(data, dtype='<i2').astype(np.float32) / 32768.0
            data = pcm.astype('<f4', copy=False).tobytes()
        samples = len(data) // AudioFormat.BYTES_PER_SAMPLE
        _check_task_duration(cache.byte_count // AudioFormat.BYTES_PER_SAMPLE + samples)
        # 走 append 增量扩展内部缓冲，避免经 chunks property 快照来回复制
        cache.append(data)
        record.samples_total = cache.byte_count // AudioFormat.BYTES_PER_SAMPLE
        if not msg.is_final:
            if msg.source == 'mic':
                status_mic.start()
            elif is_start:
                console.print('正在接收音频文件...')
                logger.info(f"开始接收音频文件，任务ID: {msg.task_id}")
            return await _submit_segments(msg, cache, queue_in, key[1], state)
        _verify_samples_total(msg, record)
        return await _submit_final_audio(websocket, msg, cache, app, key[1])

    if cache.decoder_task is None:
        cache.decoder_task = asyncio.create_task(
            _consume_compressed_pcm(websocket, msg, cache, app)
        )
        set_ws_phase(state, key, PHASE_DECODE)
    if not await _feed_compressed(cache, data):
        return False
    if not msg.is_final:
        if msg.source == 'mic':
            status_mic.start()
        elif is_start:
            console.print('正在接收音频文件...')
            logger.info(f"开始接收音频文件，任务ID: {msg.task_id}")
        return True

    if msg.source == 'mic':
        status_mic.stop()
    finish = asyncio.create_task(cache.decoder.finish())
    try:
        done, _ = await asyncio.wait(
            (finish, cache.decoder_task), return_when=asyncio.FIRST_COMPLETED
        )
        if cache.decoder_task in done:
            consumer_result = cache.decoder_task.result()
            if not consumer_result:
                if not finish.done():
                    finish.cancel()
                    await asyncio.gather(finish, return_exceptions=True)
                return False
        await finish
    except BaseException:
        if not finish.done():
            finish.cancel()
        await asyncio.gather(finish, return_exceptions=True)
        raise
    if not await cache.decoder_task:
        return False
    record.samples_total = cache.decoder.samples_emitted
    _verify_samples_total(msg, record)
    return await _submit_final_audio(websocket, msg, cache, app, key[1])


async def _receive_compressed_frame(websocket, consumer):
    """压缩任务的上行读取：只等两件事——下一帧到达，或消费协程提前结束。

    这里不做任何超时判定：解码阶段的停滞发生在本函数之外（_feed_compressed
    与 pcm_chunks 两处无时限 await 互等，接收协程根本回不到这里），超时统一
    交给 worker 监控协程的进展看门狗。
    """
    receive = asyncio.create_task(websocket.recv())
    try:
        done, _ = await asyncio.wait(
            (receive, consumer), return_when=asyncio.FIRST_COMPLETED
        )
        if consumer in done:
            if not receive.done():
                receive.cancel()
                await asyncio.gather(receive, return_exceptions=True)
                consumer.result()
                raise RuntimeError('压缩音频消费协程在末帧前结束')
            # 末帧与消费协程同时完成：先取出消费结果，已知失败压过末帧。
            consumer.result()
        return receive.result()
    finally:
        if not receive.done():
            receive.cancel()
        await asyncio.gather(receive, return_exceptions=True)


async def _cancel_audio_cache(cache: AudioCache) -> None:
    if cache.decoder_task is not None and not cache.decoder_task.done():
        cache.decoder_task.cancel()
    if cache.decoder_task is not None:
        await asyncio.gather(cache.decoder_task, return_exceptions=True)
    if cache.decoder is not None:
        await cache.decoder.cancel()


async def _discard_inbound_until_closed(websocket) -> None:
    try:
        while True:
            await websocket.recv()
    except websockets.ConnectionClosed:
        pass


async def _error_and_close(
    state, websocket, socket_id, task_id, code, message, retryable,
) -> None:
    # 仅接收循环退出时接管 recv（压缩接收的子任务也已回收）。丢弃迟到帧，
    # 让 websockets 恢复读取；否则队列背压也会挡住对端的 Close 回包。
    async with asyncio.TaskGroup() as group:
        discard = group.create_task(_discard_inbound_until_closed(websocket))
        try:
            await queue_error_and_close(
                state, websocket, socket_id, task_id, code, message, retryable,
            )
        finally:
            discard.cancel()


async def ws_recv(websocket, app) -> None:
    """
    WebSocket 接收主函数

    处理单个客户端连接，接收音频数据并分发处理。
    """
    global status_mic

    # 登记 socket 到连接池
    state = app.state
    sockets = state.sockets
    sockets_id = state.sockets_id
    socket_id = str(websocket.id)
    sockets[socket_id] = websocket
    sockets_id.append(socket_id)
    remote = websocket.remote_address
    console.print(f'[bold green]客户端已连接: {remote[0]}:{remote[1]}[/bold green]\n')
    logger.info(f"新客户端连接: {websocket}, ID: {socket_id}")

    ensure_server_runtime(state)
    outbound = asyncio.Queue(maxsize=256)
    state.out_queues[socket_id] = outbound
    sender = asyncio.create_task(_send_connection(websocket, outbound, socket_id))
    state.sender_tasks[socket_id] = sender
    state.handler_tasks[socket_id] = asyncio.current_task()

    # 创建音频缓冲区
    cache = AudioCache()

    # 同一连接内不允许终态任务 ID 重新进入准入路径；终态记录仍在 state.tasks
    # 时于收到对应帧时记入此集合，之后即使生命周期记录被替换也继续丢弃。
    terminal_task_ids: set[str] = set()

    # 接收并处理消息
    try:
        while True:
            active = state.connection_tasks.get(socket_id)
            record = state.tasks.get(active) if active else None
            try:
                if cache.decoder_task is not None and record is not None:
                    raw_message = await _receive_compressed_frame(
                        websocket, cache.decoder_task
                    )
                elif record is not None:
                    raw_message = await websocket.recv()
                else:
                    # 连接级上传看门狗：连接上没有任务时，它不占任何任务名额却能
                    # 无限期挂住，所以按同一上限要求客户端连上就开始上行。
                    raw_message = await asyncio.wait_for(
                        websocket.recv(), timeout=Config.upload_idle_seconds
                    )
            except TimeoutError:
                # 只有「连接上没有活动任务」这一条路径会到达；有任务的停滞超时
                # 统一由 worker 监控协程的进展看门狗判定。
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, '', 'decode_stalled',
                    f"上传阶段未推进：连接上没有活动任务，"
                    f"{Config.upload_idle_seconds:g}s 内未收到任何上行音频帧",
                    True,
                )
                return
            except AudioDecodeError as e:
                if active is not None:
                    await _cancel_audio_cache(cache)
                    await _error_and_close(
                        state, websocket, socket_id, active[2], e.code,
                        e.message, False,
                    )
                return
            except websockets.ConnectionClosedOK:
                break

            # 进展打点之一：读到一帧上行数据。首帧之前任务尚未登记，
            # begin_task 构造 TaskLifecycle 时即写入本任务的初始进展时刻。
            active = state.connection_tasks.get(socket_id)
            if active is not None:
                note_ws_progress(state, active, PROGRESS_UPLOAD)

            task_id = ''
            try:
                data = json.loads(raw_message)
                if isinstance(data, dict) and isinstance(data.get('task_id'), str):
                    task_id = data['task_id']
                if task_id:
                    incoming_key = make_task_key('ws', task_id, socket_id)
                    terminal_record = state.tasks.get(incoming_key)
                    if task_id in terminal_task_ids or (
                        terminal_record is not None
                        and terminal_record.status in {'DONE', 'FAILED'}
                    ):
                        terminal_task_ids.add(task_id)
                        logger.warning(f"丢弃终态任务 {task_id} 的迟到上行帧")
                        continue
                _validate_audio_dict(data)
                msg = AudioMessage.from_dict(data)
            except Exception as e:
                logger.warning(f"客户端 {socket_id} 发送坏请求: {type(e).__name__}: {e}")
                active = state.connection_tasks.get(socket_id)
                # 每个坏首帧恰好一条台账：带 task_id 的由下方终态收口（failed）。
                # 没有 task_id 且连接上没有活动任务时无从登记终态，只记一条准入拒绝。
                if active is None and not task_id:
                    emit_rejected(
                        owner_kind='ws', owner=socket_id, task_id='',
                        code='bad_request',
                        git_sha=getattr(state, 'git_sha', None),
                    )
                if active:
                    await _cancel_audio_cache(cache)
                    transition_terminal(state, active, 'FAILED', code='bad_request')
                malformed_key = make_task_key('ws', task_id, socket_id) if task_id else None
                if malformed_key is not None and active != malformed_key:
                    begin_task(state, malformed_key)
                    transition_terminal(state, malformed_key, 'FAILED', code='bad_request')
                await _error_and_close(
                    state, websocket, socket_id, task_id, 'bad_request',
                    f"{type(e).__name__}: {e}", False,
                )
                return

            key = make_task_key('ws', msg.task_id, socket_id)
            active = state.connection_tasks.get(socket_id)
            if active is not None and active != key:
                await _cancel_audio_cache(cache)
                transition_terminal(state, active, 'FAILED', code='task_conflict')
                begin_task(state, key)
                transition_terminal(state, key, 'FAILED', code='task_conflict')
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'task_conflict',
                    f"连接上任务 {active[2]} 尚未终结，不能开始任务 {msg.task_id}", False,
                )
                return

            if active is None:
                # R7：WS 准入与 HTTP commit 共用同一原语与同一总量口径
                # （内存非终态 + DB 里 QUEUED+RUNNING 的 HTTP Job，按 job_id 去重）。
                # 排队中的 HTTP Job 在 WS 侧同样占名额。WS 口径仍是 overloaded。
                #
                # 「计数 → 判定 → 登记」三步全在共享准入锁内完成。登记（begin_task）
                # 必须在锁内：否则 N 个并发首帧可以都读到未达上限的计数、各自通过判定，
                # 再先后登记，静默越过 max_tasks。拒绝路径的网络写（_error_and_close）
                # 刻意放在锁外，不让一个慢客户端占着准入锁。
                ensure_server_runtime(state)
                try:
                    async with state.admission_lock:
                        active_count = await count_active_tasks(state)
                        accepted = active_count < Config.max_tasks
                        if accepted:
                            begin_task(state, key, Config.max_inflight_segments)
                except CounterUnavailable as exc:
                    # 停机窗口：DB 侧计数已失效。这里绝不按内存口径放行（那会漏掉
                    # 仍在 SQLite 里排队的 Job、静默突破共享上限），显式失败并留日志。
                    logger.error("WS 准入被拒：共享预算的 DB 侧计数不可用（HTTP 正在停机）：%s", exc)
                    raise
                if not accepted:
                    emit_rejected(
                        owner_kind='ws', owner=socket_id, task_id=msg.task_id,
                        code='overloaded', source=msg.source,
                        git_sha=getattr(state, 'git_sha', None),
                    )
                    await _error_and_close(
                        state, websocket, socket_id, msg.task_id, 'overloaded',
                        f"服务端活动任务已达上限 {Config.max_tasks}", True,
                    )
                    return
            record = state.tasks[key]
            if msg.model is not None and msg.model != Config.model_type:
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'bad_request',
                    f"请求模型 {msg.model!r} 与服务端模型 {Config.model_type!r} 不符", False,
                )
                return
            if not record.encoding_set:
                record.declared_encoding = msg.encoding
                record.encoding = msg.encoding or 'v1'
                record.encoding_set = True
            elif msg.encoding != record.declared_encoding:
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'bad_request',
                    '同一任务的 encoding 不可改变', False,
                )
                return
            if record.status in {'DONE', 'FAILED'}:
                terminal_task_ids.add(msg.task_id)
                logger.warning(f"丢弃终态任务 {msg.task_id} 的迟到上行帧")
                continue

            try:
                _validate_segmentation(msg, cache)
            except ValueError as e:
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'bad_request',
                    str(e), False,
                )
                return

            if msg.is_final and not set_task_draining(state, key):
                logger.warning(f"丢弃任务 {msg.task_id} 重复的 is_final 帧")
                continue

            try:
                if not await message_handler(websocket, msg, cache, app):
                    return
            except AudioDecodeError as e:
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, e.code,
                    e.message, False,
                )
                return
            except binascii.Error as e:
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'decode_failed',
                    f"{type(e).__name__}: {e}", False,
                )
                return
            except Exception as e:
                logger.error(f"连接 {socket_id} 处理任务异常", exc_info=True)
                await _cancel_audio_cache(cache)
                await _error_and_close(
                    state, websocket, socket_id, msg.task_id, 'internal',
                    f"{type(e).__name__}: {e}", True,
                )
                return

        logger.info(f"客户端正常关闭连接: {socket_id}")

    except websockets.ConnectionClosed:
        console.print("ConnectionClosed...")
        logger.warning(f"客户端连接已关闭: {socket_id}")
    except websockets.InvalidState:
        console.print("InvalidState...")
        logger.error(f"WebSocket 状态异常: {socket_id}")
    except Exception as e:
        console.print("Exception:", e)
        logger.error(f"WebSocket 接收异常，客户端ID {socket_id}: {e}", exc_info=True)
        active = state.connection_tasks.get(socket_id)
        if active:
            await _cancel_audio_cache(cache)
            await _error_and_close(
                state, websocket, socket_id, active[2], 'internal',
                f"{type(e).__name__}: {e}", True,
            )
    finally:
        # 清理资源
        await _cancel_audio_cache(cache)
        status_mic.stop()
        status_mic.on = False
        sockets.pop(socket_id, None)
        if socket_id in sockets_id:
            sockets_id.remove(socket_id)
        active = state.connection_tasks.get(socket_id)
        if active:
            transition_terminal(state, active, 'FAILED', code='client_disconnected')
        for key in [key for key in state.tasks if key[0] == 'ws' and key[1] == socket_id]:
            state.tasks.pop(key, None)
            state.pending_segments.pop(key, None)
        state.connection_tasks.pop(socket_id, None)
        state.out_queues.pop(socket_id, None)
        state.sender_tasks.pop(socket_id, None)
        state.handler_tasks.pop(socket_id, None)
        if not sender.done():
            sender.cancel()
            try:
                await asyncio.wait_for(sender, timeout=5)
            except asyncio.CancelledError:
                pass

        console.print(f'[bold red]客户端已断开: {remote[0]}:{remote[1]}[/bold red]\n')

        # 注意：session 清理由 TaskHandler 在子进程中定期执行
        # （通过检查 sockets_id 判断客户端是否已断开）
        logger.debug(f"客户端资源已清理: {socket_id}")


async def _send_connection(websocket, outbound: asyncio.Queue, socket_id: str) -> None:
    """每个 WebSocket 独立发送，避免慢连接阻塞其它结果。"""
    try:
        while True:
            try:
                payload = await asyncio.wait_for(outbound.get(), timeout=1)
            except TimeoutError:
                # 没有待发结果是正常空闲态；周期醒来可响应连接关闭取消。
                continue
            try:
                await websocket.send(payload)
            finally:
                outbound.task_done()
    except websockets.ConnectionClosed:
        logger.debug(f"连接 {socket_id} 的发送协程随 socket 关闭")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.error(f"连接 {socket_id} 的发送协程异常", exc_info=True)
        await websocket.close()


def _validate_audio_dict(data) -> None:
    if not isinstance(data, dict):
        raise TypeError("音频帧必须是 JSON 对象")
    required = ('task_id', 'source', 'data', 'is_final', 'time_start')
    missing = [name for name in required if name not in data]
    if missing:
        raise KeyError(f"缺少必需字段: {', '.join(missing)}")
    string_fields = ('task_id', 'source', 'data', 'context', 'language', 'encoding', 'model')
    for name in string_fields:
        if name in data and not isinstance(data[name], str):
            raise TypeError(f"字段 {name} 必须是字符串")
    if type(data['is_final']) is not bool:
        raise TypeError("字段 is_final 必须是布尔值")
    if 'samples_total' in data and (
        type(data['samples_total']) is not int or data['samples_total'] < 0
    ):
        raise TypeError("字段 samples_total 必须是非负整数")
    if 'encoding' in data and data['is_final'] and 'samples_total' not in data:
        raise KeyError("v2 末帧缺少必需字段: samples_total")
    if data['source'] not in {'mic', 'file'}:
        raise ValueError("字段 source 只能是 mic 或 file")
    number_fields = ('time_start', 'seg_duration', 'seg_overlap')
    for name in number_fields:
        if name in data and (isinstance(data[name], bool) or not isinstance(data[name], (int, float))):
            raise TypeError(f"字段 {name} 必须是数字")
