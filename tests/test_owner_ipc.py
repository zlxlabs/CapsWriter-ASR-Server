# coding: utf-8
"""E1 owner_kind 与真实 multiprocessing 队列边界验收。"""

from __future__ import annotations

import asyncio
import multiprocessing
import queue
from collections import deque
from types import SimpleNamespace

import pytest

from core.server.schema import Result, Task
from core.server.state import (
    ServerState,
    TaskLifecycle,
    WorkerState,
    begin_task,
    make_task_key,
    register_http_job,
    release_terminal_task,
    task_key_from_result,
    transition_terminal,
)
from core.server.connection.ws_send import ws_send
from core.server.worker.pipeline import TaskPipeline
from core.server.worker.task_handler import TaskHandler
from tests.harness.fake_engine import ProgrammableFakeEngine
from tests.harness.worker import result_payload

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
    source_lists = None

    def gating_put(obj, *args, **kwargs):
        nonlocal published, source_lists
        outcome = real_put(obj, *args, **kwargs)
        if isinstance(obj, Result):
            published += 1
            if published == 1:
                # 留住首段发布时刻会话的两个源列表引用。pipeline 处理后续段
                # 时给会话赋新列表，若发布对象漏拷贝列表就仍引用这两个旧列表。
                key = task_key_from_result(obj)
                session_result = handler.state.sessions[key].result
                source_lists = (session_result.tokens, session_result.timestamps)
            elif published == 2:
                # 末段交付后、开闸前就地改写源列表：发布对象若与会话共享列表
                # 引用，父端第一条反序列化结果即被污染；快照拷贝了列表则免疫。
                tokens_src, timestamps_src = source_lists
                tokens_src.append("MUTATED")
                timestamps_src.append(-1.0)
                # 事件闸：两段结果均已交付队列（但不保证已序列化）后
                # 通知父进程开始读取，不依赖 sleep。
                control.put("done")
        return outcome

    queue_out.put = gating_put
    handler.loop()


def make_mic_segment(data: bytes, *, offset: float, is_final: bool) -> Task:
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
    )


def wire_snapshot(result) -> dict:
    """线上负载快照：跨线语义字段原样拷贝，排除墙钟字段 time_complete。"""
    payload = result_payload(result)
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


def test_result_snapshot_survives_queue_backlog():
    """积压下连续两次发布：父进程反序列化出的第一条必须保持发布时内容。

    会话累计 Result 被 pipeline 就地改写；若 put 交付的是同一引用，feeder
    延迟序列化后两条消息都会变成 final 状态。事件闸（control 队列）保证
    父进程只在两段都交付后才开始读取，不依赖 sleep。
    """
    # 首段采样全 0、次段首采样 1.0：假引擎把首采样编进正文，两段内容可区分。
    silence = b"\x00" * (4 * 16000)
    marked = b"\x00\x00\x80?" + b"\x00" * (4 * 16000 - 4)
    task1 = make_mic_segment(silence, offset=0.0, is_final=False)
    task2 = make_mic_segment(marked, offset=1.0, is_final=True)

    # 进程内同步参考运行：同代码同输入逐步快照，给出发布时刻的期望负载。
    reference = TaskPipeline(TimestampFakeEngine(), None, None, WorkerState())
    expected_first = wire_snapshot(reference.process(task1))
    expected_second = wire_snapshot(reference.process(task2))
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

        actual_first = wire_snapshot(first)
        actual_second = wire_snapshot(second)
        # final 唯一：第一条仍是发布时的中间结果，不被后续段改写成 final。
        assert actual_first["is_final"] is False
        assert actual_second["is_final"] is True
        # 列表独立性分字段锁：夹具已在开闸前就地改写会话源列表，发布对象
        # 漏拷贝哪项列表，对应断言即变红。
        assert actual_first["tokens"] == expected_first["tokens"]
        assert actual_first["timestamps"] == expected_first["timestamps"]
        assert actual_first == expected_first
        assert actual_second == expected_second
        assert first.time_complete <= second.time_complete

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
