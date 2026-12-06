# coding: utf-8
"""E1 owner_kind 与真实 multiprocessing 队列边界验收。"""

from __future__ import annotations

import asyncio
import multiprocessing
import queue
from collections import deque
from types import SimpleNamespace

import pytest

from core.server.schema import Result, SegmentResult, Task
from core.server.state import (
    ServerState,
    TaskLifecycle,
    WorkerState,
    begin_task,
    make_task_key,
    register_http_job,
    register_segment_submission,
    release_terminal_task,
    task_key_from_result,
    transition_terminal,
)
from core.server.connection.ws_send import ws_send
from core.server.worker.pipeline import TaskPipeline
from core.server.worker.task_handler import TaskHandler
from tests.harness.fake_engine import ProgrammableFakeEngine
from tests.harness.worker import result_payload, segment_payload

# 大于管道容量（Linux 默认 64KiB、上限通常 1MiB），保证 feeder 线程在父进程
# 读取前一直阻塞在管道写入上，后续 put 的 Result 只进内存缓冲、尚未序列化。
_BACKLOG_FILLER = b"x" * (4 * 1024 * 1024)


class TimestampFakeEngine(ProgrammableFakeEngine):
    """给最终 file 任务补最小真实时间戳，仍走 TaskPipeline。"""

    def decode_stream(self, stream, context=None, **kwargs):
        result = super().decode_stream(stream, context=context, **kwargs)
        result.tokens = ["x"]
        result.timestamps = [0.0]
        return result


class ObservingQueue:
    """在子进程消费真实 Queue payload，不另造 producer dict。"""

    def __init__(self, queue_in, observed):
        self.queue_in = queue_in
        self.observed = observed

    def get(self, *args, **kwargs):
        task = self.queue_in.get(*args, **kwargs)
        if task is not None:
            self.observed.put({
                "data": task.data,
                "offset": task.offset,
                "owner_kind": task.owner_kind,
                "socket_id": task.socket_id,
                "task_id": task.task_id,
                "is_final": task.is_final,
            })
        return task

    def get_nowait(self):
        # drain_queue 缓冲非空时走 get_nowait（卡 1），转发语义与 get 一致
        return self.get(block=False)


def run_owner_worker(queue_in, queue_out, sockets_id, active_http_jobs, observed):
    handler = TaskHandler(
        ObservingQueue(queue_in, observed),
        queue_out,
        sockets_id,
        WorkerState(),
        active_http_jobs,
    )
    handler.set_engine(TimestampFakeEngine())
    queue_out.put(True)
    handler.loop()


def run_backlog_worker(queue_in, queue_out, sockets_id, control):
    """真实 TaskHandler 子进程：先用大对象占满结果管道，把「put 交付 →
    feeder 序列化」的异步窗口固定打开，再处理两段音频。"""
    handler = TaskHandler(queue_in, queue_out, sockets_id, WorkerState())
    handler.set_engine(TimestampFakeEngine())
    queue_out.put(_BACKLOG_FILLER)
    real_put = queue_out.put
    published = 0

    def gating_put(obj, *args, **kwargs):
        nonlocal published
        outcome = real_put(obj, *args, **kwargs)
        if isinstance(obj, SegmentResult):
            published += 1
            if published == 2:
                # 事件闸：两段结果均已交付队列（但不保证已序列化）后
                # 通知父进程开始读取，不依赖 sleep。
                control.put("done")
        return outcome

    queue_out.put = gating_put
    handler.loop()


def make_mic_segment(data: bytes, *, offset: float, is_final: bool, seq_no: int = 0) -> Task:
    """足长（>=1600 采样点）麦克风片段，保证走真实推理与合并路径。"""
    return Task(
        type="mic",
        data=data,
        offset=offset,
        overlap=0.25,
        task_id="task-1",
        socket_id="socket-1",
        is_final=is_final,
        time_start=2.0,
        time_submit=3.0,
        seq_no=seq_no,
    )


def wire_segment_snapshot(segment) -> dict:
    """单段增量线上负载快照：排除墙钟字段 time_complete。"""
    payload = segment_payload(segment)
    payload.pop("time_complete")
    return payload


def make_http_task(data: bytes, *, task_id: str = "job-1") -> Task:
    return Task(
        type="file",
        data=data,
        offset=1.25,
        overlap=0.5,
        task_id=task_id,
        socket_id="",
        is_final=True,
        time_start=2.0,
        time_submit=3.0,
        owner_kind="http",
    )


def test_http_task_has_explicit_owner_kind():
    task = make_http_task(b"pcm")

    assert task.owner_kind == "http"
    assert task.socket_id == ""
    assert make_task_key(task.owner_kind, task.task_id, task.socket_id) == (
        "http",
        "job-1",
        "job-1",
    )


def test_legacy_task_and_result_default_to_ws():
    task = Task(
        type="mic",
        data=b"pcm",
        offset=0.0,
        overlap=0.0,
        task_id="legacy-task",
        socket_id="socket-1",
        is_final=False,
        time_start=0.0,
        time_submit=0.0,
    )
    result = Result(
        task_id="legacy-task",
        socket_id="socket-1",
        type="mic",
    )

    assert task.owner_kind == "ws"
    assert result.owner_kind == "ws"
    assert make_task_key(task.owner_kind, task.task_id, task.socket_id) == (
        "ws",
        "socket-1",
        "legacy-task",
    )


def test_http_registration_precedes_task_lifecycle():
    state = ServerState(
        queue_in=queue.Queue(),
        queue_out=queue.Queue(),
        active_http_jobs=[],
    )
    register_http_job(state, "job-1")
    key = make_task_key("http", "job-1")
    begin_task(state, key)

    assert state.active_http_jobs == ["job-1"]
    assert key in state.tasks
    assert state.connection_tasks == {}


def test_unknown_owner_kind_fails_fast():
    with pytest.raises(ValueError, match="未知任务归属类型"):
        make_task_key("ftp", "job-1")


@pytest.mark.parametrize("active", [True, False])
def test_http_owner_gate_crosses_real_queue(active):
    manager = multiprocessing.Manager()
    incoming = multiprocessing.Queue()
    outgoing = multiprocessing.Queue()
    observed = multiprocessing.Queue()
    sockets_id = manager.list()
    active_http_jobs = manager.list(["job-1"] if active else [])
    process = multiprocessing.Process(
        target=run_owner_worker,
        args=(incoming, outgoing, sockets_id, active_http_jobs, observed),
        daemon=True,
    )
    payload = b"\x00\x00\x80?" * 16
    try:
        process.start()
        assert outgoing.get(timeout=5) is True
        incoming.put(make_http_task(payload))
        if active:
            actual = observed.get(timeout=5)
            assert actual == {
                "data": payload,
                "offset": 1.25,
                "owner_kind": "http",
                "socket_id": "",
                "task_id": "job-1",
                "is_final": True,
            }
            result = outgoing.get(timeout=5)
            assert result.owner_kind == "http"
            assert result.socket_id == ""
            assert result.task_id == "job-1"
            assert result.is_final is True
        else:
            actual = observed.get(timeout=5)
            assert actual["owner_kind"] == "http"
            with pytest.raises(queue.Empty):
                outgoing.get(timeout=0.5)
        incoming.put(None)
        process.join(5)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        incoming.close()
        outgoing.close()
        observed.close()
        manager.shutdown()


def test_segment_snapshot_survives_queue_backlog():
    """积压下连续两次发布：父进程反序列化出的每条 SegmentResult 保持发布时内容。

    两段均经真实 multiprocessing 队列（feeder 线程异步序列化）；事件闸保证
    父进程只在两段都交付后才开始读取，不依赖 sleep。
    """
    # 首段采样全 0、次段首采样 1.0：假引擎把首采样编进正文，两段内容可区分。
    silence = b"\x00" * (4 * 16000)
    marked = b"\x00\x00\x80?" + b"\x00" * (4 * 16000 - 4)
    task1 = make_mic_segment(silence, offset=0.0, is_final=False, seq_no=0)
    task2 = make_mic_segment(marked, offset=1.0, is_final=True, seq_no=1)

    # 进程内同步参考运行：同代码同输入逐步快照，给出发布时刻的期望负载。
    reference = TaskPipeline(TimestampFakeEngine(), None, None, WorkerState())
    expected_first = wire_segment_snapshot(reference.process_segment(task1))
    expected_second = wire_segment_snapshot(reference.process_segment(task2))
    assert expected_first["is_final"] is False
    assert expected_second["is_final"] is True
    assert expected_first != expected_second

    ctx = multiprocessing.get_context("spawn")
    manager = ctx.Manager()
    incoming = ctx.Queue()
    outgoing = ctx.Queue()
    control = ctx.Queue()
    sockets_id = manager.list(["socket-1"])
    process = ctx.Process(
        target=run_backlog_worker,
        args=(incoming, outgoing, sockets_id, control),
        daemon=True,
    )
    try:
        process.start()
        incoming.put(task1)
        incoming.put(task2)
        assert control.get(timeout=30) == "done"
        assert outgoing.get(timeout=30) == _BACKLOG_FILLER
        first = outgoing.get(timeout=30)
        second = outgoing.get(timeout=30)

        actual_first = wire_segment_snapshot(first)
        actual_second = wire_segment_snapshot(second)
        # final 唯一：第一条仍是发布时的中间段，不被后续段改写成 final。
        assert actual_first["is_final"] is False
        assert actual_second["is_final"] is True
        assert actual_first == expected_first
        assert actual_second == expected_second
        assert first.time_complete <= second.time_complete
        # 增量边界：每段只携带本段自身 token（跨进程序列化后仍不合并）
        assert actual_first["seq_no"] == 0
        assert actual_second["seq_no"] == 1
        assert actual_second["tokens"] == expected_second["tokens"]

        # 断言完成后才让子进程收哨兵退出：提前送 None 会被 drain 批量吞掉，
        # 导致缓冲中的两段永远不被处理。
        incoming.put(None)
        process.join(10)
        assert process.exitcode == 0
        # final 唯一（总数锁）：子进程干净退出意味着队列后台线程已送完，
        # 此时父端不得再读到第三条消息。
        with pytest.raises(queue.Empty):
            outgoing.get_nowait()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        incoming.close()
        outgoing.close()
        control.close()
        manager.shutdown()


def run_recording_incremental_worker(queue_in, queue_out, sockets_id, received):
    """三段任务的真实 TaskHandler 子进程：逐条记录真实发出的 SegmentResult。"""
    handler = TaskHandler(queue_in, queue_out, sockets_id, WorkerState())
    handler.set_engine(TimestampFakeEngine())
    real_put = queue_out.put

    def recording_put(item, *args, **kwargs):
        if isinstance(item, SegmentResult):
            received.append({"event": "segment", **segment_payload(item)})
        return real_put(item, *args, **kwargs)

    queue_out.put = recording_put
    handler.loop()


@pytest.mark.asyncio
async def test_third_segment_payload_carries_only_its_own_tokens():
    """增量 IPC：三段任务中第 3 段回传的 SegmentResult.tokens 仅为第 3 段自身 token。

    旧协议在子进程累计整篇（第 3 段回传全篇 token，随段数二次方膨胀）；
    新协议每段只回传本段增量。经真实 spawn 子进程 + 真实 Queue 序列化验证。
    """
    segments = [
        make_mic_segment(
            b"\x00" * (4 * 16000),
            offset=float(offset),
            is_final=(offset == 2.0),
            seq_no=index,
        )
        for index, offset in enumerate((0.0, 1.0, 2.0))
    ]
    reference = TaskPipeline(TimestampFakeEngine(), None, None, WorkerState())
    expected = [wire_segment_snapshot(reference.process_segment(task)) for task in segments]

    ctx = multiprocessing.get_context("spawn")
    manager = ctx.Manager()
    incoming = ctx.Queue()
    outgoing = ctx.Queue()
    sockets_id = manager.list(["socket-1"])
    received = manager.list()
    process = ctx.Process(
        target=run_recording_incremental_worker,
        args=(incoming, outgoing, sockets_id, received),
        daemon=True,
    )
    try:
        process.start()
        for task in segments:
            incoming.put(task)
        deadline = asyncio.get_running_loop().time() + 30
        while len(received) < 3:
            assert asyncio.get_running_loop().time() < deadline, list(received)
            await asyncio.sleep(0.05)

        payloads = [
            {key: value for key, value in entry.items() if key != "event"}
            for entry in received if entry["event"] == "segment"
        ]
        assert [entry["seq_no"] for entry in payloads] == [0, 1, 2]
        for index, payload in enumerate(payloads):
            expected_entry = expected[index]
            payload.pop("time_complete")
            # 核心断言：第 3 段只带自己那段 token（["x"]），不是累计的全篇
            assert payload["tokens"] == expected_entry["tokens"] == ["x"], (
                f"第 {index} 段载荷不是单段增量: {payload!r}"
            )
            assert payload == expected_entry

        incoming.put(None)
        process.join(10)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        incoming.close()
        outgoing.close()
        manager.shutdown()


@pytest.mark.asyncio
async def test_parent_dispatcher_injects_http_sink_without_fake_socket():
    state = ServerState(queue_out=queue.Queue())
    state.active_http_jobs = ["job-1"]
    key = make_task_key("http", "job-1")
    state.tasks[key] = TaskLifecycle(segment_slots=asyncio.Semaphore(1))
    state.pending_segments[key] = deque([0.0])
    received = []

    async def sink(result):
        received.append(result)
        # 镜像真实 HttpResultSink 的终态责任：落库由存储层完成、这里由替身
        # 直接补内存终态（落库→转换→释放一体）。ws_send 的 HTTP 分支不再
        # 做任何转换——终态唯一收尾人是 sink。
        transition_terminal(state, key, "DONE")
        release_terminal_task(state, key)

    state.http_result_sink = sink
    state.queue_out.put(Result(
        task_id="job-1",
        socket_id="",
        type="file",
        owner_kind="http",
        is_final=True,
        text="done",
    ))
    state.queue_out.put(None)

    await ws_send(SimpleNamespace(state=state))

    assert len(received) == 1
    assert received[0].owner_kind == "http"
    assert received[0].socket_id == ""
    assert state.active_http_jobs == []
    # sink 收尾后运行态记录已按终态释放（与生产断言 state.tasks == {} 同口径）；
    # 终态事实由 transition_terminal 完成、release_terminal_task 弹出记录
    assert key not in state.tasks
