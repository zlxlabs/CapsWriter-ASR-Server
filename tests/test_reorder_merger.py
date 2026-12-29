# coding: utf-8
"""ReorderMerger 有序重排合并 + (TaskKey, seq_no) 看门狗与还槽语义验收。

锁定的行为：
  * 乱序段按 0..final_seq 有序合并；final 仅在末段齐备后有界执行一次；
  * 任意段失败/非法 seq_no 立即封口：清空缓冲、丢弃迟到段、唯一错误 Result；
  * 发布点独立快照，防止共享列表污染；
  * 最终格式化只跑在 cw-format 有界线程池上，close() 回收；
  * segment_slots 只在有序下游消费点精确还槽，乱序缓冲与 final 格式化窗口内
    pending_segments[key] 保持非空且不提前还槽（空闲看门狗不适用）。
"""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import queue
import threading
from collections import deque
from types import SimpleNamespace

import pytest

from config_server import ServerConfig
from core.server import reorder_merger as reorder_merger_module
from core.server.connection.ws_send import ws_send
from core.server.reorder_merger import ReorderMerger
from core.server.schema import Result, SegmentResult
from core.server.state import (
    ServerState,
    TaskLifecycle,
    acknowledge_segment_result,
    begin_task,
    ensure_server_runtime,
    make_task_key,
    register_segment_submission,
    transition_terminal,
)
from core.server.worker.process_manager import _earliest_submission


KEY = make_task_key("ws", "task-1", "socket-1")


def _segment(
    seq_no: int,
    *,
    text: str | None = None,
    tokens: list[str] | None = None,
    is_final: bool = False,
    offset: float | None = None,
    **kwargs,
) -> SegmentResult:
    if tokens is None:
        tokens = [text] if text is not None else []
    if offset is None:
        offset = float(seq_no)
    return SegmentResult(
        task_id="task-1",
        socket_id="socket-1",
        type="mic",
        seq_no=seq_no,
        offset=offset,
        overlap=0.0,
        duration_delta=1.0,
        time_start=0.0,
        time_submit=1.0 + seq_no,
        raw_text=text if text is not None else "".join(tokens),
        tokens=list(tokens),
        # 引擎给出的是段内相对时刻；父进程合并时再加 offset
        timestamps=[i * 0.1 for i in range(len(tokens))],
        is_final=is_final,
        owner_kind="ws",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_unmatched_english_handoff_keeps_text_and_token_contract():
    merger = ReorderMerger()
    try:
        await merger.ingest(_segment(0, text="end", tokens=["end"]))
        (final,) = await merger.ingest(
            _segment(1, text="and", tokens=["and"], is_final=True)
        )
    finally:
        merger.close()
    assert final.text == final.text_accu == "end and"
    assert final.tokens == ["end ", "and"]
    assert len(final.tokens) == len(final.timestamps)
    assert "".join(final.tokens) == final.text_accu


@pytest.mark.asyncio
async def test_default_file_final_preserves_tokens_without_rewriting(monkeypatch):
    assert ServerConfig.format_spell is False

    def unexpected(*args):
        pytest.fail("Default file finalization must not format text or resync tokens")

    merger = ReorderMerger()
    monkeypatch.setattr(merger._formatter, "format", unexpected)
    monkeypatch.setattr(reorder_merger_module, "sync_tokens_from_text", unexpected)
    try:
        first = _segment(0, text="回显", tokens=["甲", "@@"], offset=0.0)
        last = _segment(1, text="中文Python", tokens=["乙", "Python。"], is_final=True, offset=1.0)
        first.type = last.type = "file"
        (partial,) = await merger.ingest(first)
        (final,) = await merger.ingest(last)
    finally:
        merger.close()

    assert not partial.is_final
    assert final.is_final and not final.error_code
    assert final.text == "回显中文Python"
    assert final.tokens == ["甲", "@@", "乙", "Python。"]
    assert final.timestamps == pytest.approx([0.0, 0.1, 1.0, 1.1])
    assert len(final.tokens) == len(final.timestamps)
    assert "".join(final.tokens) == final.text_accu == "甲@@乙Python。"


@pytest.mark.asyncio
async def test_explicit_spacing_resyncs_file_tokens(monkeypatch):
    monkeypatch.setattr(ServerConfig, "format_spell", True)
    segment = _segment(0, text="用Python写", tokens=["用", "Python", "写"], is_final=True)
    segment.type = "file"
    merger = ReorderMerger()
    try:
        (final,) = await merger.ingest(segment)
    finally:
        merger.close()

    assert final.is_final and not final.error_code
    assert final.text == final.text_accu == "用 Python 写"
    assert final.tokens == ["用", " ", "Python", " ", "写"]
    assert len(final.tokens) == len(final.timestamps)
    assert "".join(final.tokens) == final.text_accu


@pytest.mark.asyncio
async def test_out_of_order_segments_merge_in_order():
    """乱序 [1, 2, 0, 3(final)]：只在有序前缀推进时发布，final 最后一次。"""
    merger = ReorderMerger()
    try:
        assert await merger.ingest(_segment(1, text="乙")) == []
        assert await merger.ingest(_segment(2, text="丙")) == []

        ready = await merger.ingest(_segment(0, text="甲"))
        # 连续推进：seg0 到达后，已缓冲的 seq1/seq2 一并有序发布
        assert [r.seq_no for r in ready] == [0, 1, 2]
        assert all(r.is_final is False for r in ready)
        assert ready[-1].text == "甲乙丙"
        assert ready[-1].tokens == ["甲", "乙", "丙"]

        ready = await merger.ingest(_segment(3, text="丁", is_final=True))
        assert [r.seq_no for r in ready] == [3]
        assert [r.is_final for r in ready] == [True]
        assert ready[-1].text == "甲乙丙丁"
        assert ready[-1].tokens == ["甲", "乙", "丙", "丁"]
        assert ready[-1].duration == pytest.approx(4.0)
        # 任务合并完毕即清理，不留缓冲
        assert merger._entries == {}
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_final_segment_arriving_first_waits_for_prefix():
    """末段先到 [2(final), 0, 1]：final 缓冲到前缀齐备才合并发布。"""
    merger = ReorderMerger()
    try:
        assert await merger.ingest(_segment(2, text="丙", is_final=True)) == []
        ready = await merger.ingest(_segment(0, text="甲"))
        assert [r.seq_no for r in ready] == [0]
        ready = await merger.ingest(_segment(1, text="乙"))
        assert [r.seq_no for r in ready] == [1, 2]
        assert [r.is_final for r in ready] == [False, True]
        assert ready[-1].text == "甲乙丙"
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_error_after_success_seals_and_drops_buffer_without_success_final():
    """后段成功后前段报错：立即封口、清空缓冲、丢弃迟到段、绝不发布成功 final。"""
    merger = ReorderMerger()
    try:
        ready = await merger.ingest(_segment(0, text="甲"))
        assert [r.seq_no for r in ready] == [0]

        failing = _segment(
            1, text="乙", error_code="inference_failed", error_message="boom"
        )
        ready = await merger.ingest(failing)
        assert len(ready) == 1
        error = ready[0]
        assert error.error_code == "inference_failed"
        assert error.error_message == "boom"
        assert error.is_final is False
        assert error.seq_no == 1

        # 已封口：迟到段（含 final）全部丢弃，缓冲被清空
        assert await merger.ingest(_segment(2, text="丙")) == []
        assert await merger.ingest(_segment(3, text="丁", is_final=True)) == []
        assert merger._entries == {}
        assert KEY in merger._sealed_failed
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_error_with_prefix_in_flight_seals_immediately():
    """后段报错时前段仍在途：封口先行，随后到达的前段同样被丢弃。"""
    merger = ReorderMerger()
    try:
        failing = _segment(
            1, text="乙", error_code="inference_failed", error_message="boom"
        )
        ready = await merger.ingest(failing)
        assert ready[0].error_code == "inference_failed"
        assert await merger.ingest(_segment(0, text="甲")) == []
        assert await merger.ingest(_segment(2, text="丙", is_final=True)) == []
    finally:
        merger.close()


@pytest.mark.parametrize(
    "shape",
    ["dup", "late", "negative", "past_final", "second_final"],
)
@pytest.mark.asyncio
async def test_invalid_seq_seals_with_reorder_invalid_seq(shape):
    """非法/重复 seq_no：封口并发布唯一 REORDER_INVALID_SEQ 错误 Result。"""
    merger = ReorderMerger()
    try:
        if shape == "dup":
            assert await merger.ingest(_segment(0, text="甲"))
            invalid = _segment(0, text="甲")
        elif shape == "late":
            assert await merger.ingest(_segment(0, text="甲"))
            assert await merger.ingest(_segment(1, text="乙"))
            invalid = _segment(0, text="甲")
        elif shape == "negative":
            invalid = _segment(-1, text="甲")
        elif shape == "past_final":
            # 末段先到只缓冲不发布（前缀缺失），迟到更大 seq 立即非法
            assert await merger.ingest(_segment(1, text="乙", is_final=True)) == []
            invalid = _segment(2, text="丙")
        else:  # second_final
            assert await merger.ingest(_segment(1, text="乙", is_final=True)) == []
            invalid = _segment(0, text="甲", is_final=True)

        ready = await merger.ingest(invalid)
        assert len(ready) == 1
        error = ready[0]
        assert error.error_code == "inference_failed"
        assert error.error_message.startswith("REORDER_INVALID_SEQ"), error
        assert error.is_final is False
        # 封口：缓冲与迟到段全部丢弃
        assert merger._entries == {}
        assert await merger.ingest(_segment(9, text="丁", is_final=True)) == []
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_final_lower_than_buffered_later_seq_seals_immediately():
    """逆序越界：先收 seq=3 非 final 缓冲，后收 seq=2 final 立即封口清缓冲。

    final 序号小于已缓冲的更晚段号说明上游流序错乱；若不封口，final 会永远
    等不到 0..1 前缀而把任务悬挂到段超时。
    """
    merger = ReorderMerger()
    try:
        assert await merger.ingest(_segment(3, text="丁")) == []
        assert merger._entries[KEY].buffered.keys() == {3}

        ready = await merger.ingest(_segment(2, text="丙", is_final=True))
        assert len(ready) == 1
        error = ready[0]
        assert error.error_code == "inference_failed"
        assert error.error_message.startswith("REORDER_INVALID_SEQ"), error
        assert error.seq_no == 2
        assert error.is_final is False
        # 封口：缓冲被清空，迟到段全部丢弃
        assert merger._entries == {}
        assert await merger.ingest(_segment(4, text="戊", is_final=True)) == []
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_empty_eof_and_short_tail_finalize_accumulated_content():
    """空 EOF / 短尾 final：只更新时序并收尾累计内容，不计重复时长。"""
    merger = ReorderMerger()
    try:
        ready = await merger.ingest(_segment(0, text="甲"))
        assert [r.seq_no for r in ready] == [0]

        # 空 EOF final（skipped_empty）：无推理内容，不重复计时长
        eof = _segment(1, is_final=True, text="", tokens=[])
        eof.skipped_empty = True
        eof.duration_delta = 0.0
        ready = await merger.ingest(eof)
        assert [r.seq_no for r in ready] == [1]
        final = ready[0]
        assert final.is_final is True
        assert final.text == "甲"
        assert final.duration == pytest.approx(1.0)
    finally:
        merger.close()

    # 短尾 final（无 tokens 的普通段）：mic 回退按时长均分时间戳
    merger = ReorderMerger()
    try:
        ready = await merger.ingest(_segment(0, text="甲", tokens=[]))
        assert ready[0].text == "甲"
        ready = await merger.ingest(_segment(1, text="乙", tokens=[], is_final=True))
        final = ready[-1]
        assert final.is_final is True
        assert final.tokens == ["甲", "乙"]
        assert final.timestamps == pytest.approx([0.0, 1.0])
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_empty_only_file_final_is_a_valid_final():
    """空文件任务（空 EOF）收尾为合法 final，不触发文件契约失败。"""
    merger = ReorderMerger()
    try:
        empty = _segment(0, is_final=True, text="", tokens=[])
        empty.type = "file"
        empty.skipped_empty = True
        ready = await merger.ingest(empty)
        final = ready[0]
        assert final.is_final is True
        assert final.tokens == [] and final.timestamps == []
        assert "".join(final.tokens) == final.text_accu == ""
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_emitted_snapshots_are_independent_of_accumulator():
    """独立快照：改写已发布结果的列表绝不污染后续发布与最终结果。"""
    merger = ReorderMerger()
    try:
        (first,) = await merger.ingest(_segment(0, text="甲"))
        first.tokens.append("污染")
        first.timestamps.append(-1.0)
        first.text = "污染"

        (second,) = await merger.ingest(_segment(1, text="乙"))
        assert second.tokens == ["甲", "乙"]
        assert second.text == "甲乙"
        assert second.timestamps[:2] == [0.0, 1.0]

        (final,) = await merger.ingest(_segment(2, text="丙", is_final=True))
        assert final.is_final is True
        assert final.tokens == ["甲", "乙", "丙"]
        assert final.text == "甲乙丙"
    finally:
        merger.close()


@pytest.mark.asyncio
async def test_final_formatting_runs_on_bounded_cw_format_thread():
    """最终格式化必须跑在 cw-format 有界线程池上；text==text_accu 只格式化一次。"""
    calls: list[str] = []

    class CountingPunc:
        def punctuate(self, text):
            calls.append(f"{threading.current_thread().name}:{text}")
            return text

    merger = ReorderMerger(CountingPunc())
    try:
        (final,) = await merger.ingest(_segment(0, text="甲", is_final=True))
        assert final.is_final is True
        # text 与 text_accu 相等：单线程池、单次标点推理
        assert calls == ["cw-format_0:甲"], calls
        assert threading.current_thread().name != "cw-format"
    finally:
        merger.close()

    # close() 之后执行器拒绝新工作（有界回收），缓冲清空
    with pytest.raises(RuntimeError):
        merger._executor.submit(lambda: None)


def test_real_queue_serialization_roundtrip():
    """真实 multiprocessing.Queue 往返：SegmentResult 跨进程序列化无损。"""
    ctx = multiprocessing.get_context("spawn")
    outgoing = ctx.Queue()
    segment = _segment(2, text="丙", is_final=True)
    outgoing.put(segment)
    restored = outgoing.get(timeout=10)
    outgoing.close()
    outgoing.join_thread()
    assert isinstance(restored, SegmentResult)
    assert restored.seq_no == segment.seq_no
    assert restored.tokens == segment.tokens
    assert restored.is_final is True
    assert restored.owner_kind == "ws"


# ------------------------------------------------------ (TaskKey, seq_no) 看门狗


def test_acknowledge_releases_slots_precisely_by_seq_no():
    """dict 在途段按 seq_no 精确确认：命中才还槽，空了才摘键。"""
    state = ServerState()
    ensure_server_runtime(state)
    begin_task(state, KEY, max_inflight_segments=2)

    register_segment_submission(state, KEY, 10.0, seq_no=0)
    register_segment_submission(state, KEY, 20.0, seq_no=1)
    assert state.pending_segments[KEY] == {0: 10.0, 1: 20.0}

    acknowledge_segment_result(state, KEY, seq_no=1)
    assert state.pending_segments[KEY] == {0: 10.0}
    acknowledge_segment_result(state, KEY, seq_no=0)
    assert KEY not in state.pending_segments


def test_acknowledge_without_seq_no_pops_earliest_dict_entry():
    state = ServerState()
    ensure_server_runtime(state)
    begin_task(state, KEY, max_inflight_segments=2)
    register_segment_submission(state, KEY, 10.0, seq_no=0)
    register_segment_submission(state, KEY, 20.0, seq_no=1)

    acknowledge_segment_result(state, KEY)
    assert state.pending_segments[KEY] == {1: 20.0}
    acknowledge_segment_result(state, KEY)
    assert KEY not in state.pending_segments


def test_acknowledge_missing_seq_no_does_not_release_slot():
    """未登记的 seq_no 不还槽（防超额释放），也不摘键。"""
    state = ServerState()
    ensure_server_runtime(state)
    begin_task(state, KEY, max_inflight_segments=1)
    slots = state.tasks[KEY].segment_slots
    register_segment_submission(state, KEY, 10.0, seq_no=0)

    async def in_flight():
        await slots.acquire()  # 名额已被在途段占住

    asyncio.run(in_flight())
    acknowledge_segment_result(state, KEY, seq_no=5)
    assert state.pending_segments[KEY] == {0: 10.0}
    assert slots._value == 0


def test_acknowledge_keeps_deque_fixture_compat():
    """旧单测手动塞入的 deque 夹具保持 popleft() 兼容。"""
    state = ServerState()
    ensure_server_runtime(state)
    state.tasks[KEY] = TaskLifecycle(segment_slots=asyncio.Semaphore(1))
    state.pending_segments[KEY] = deque(["first", "second"])

    acknowledge_segment_result(state, KEY)
    assert list(state.pending_segments[KEY]) == ["second"]
    acknowledge_segment_result(state, KEY)
    assert KEY not in state.pending_segments


def test_monitor_earliest_submission_supports_dict_and_deque():
    """ProcessManager.monitor 的最早提交时间：dict 取最小值，deque 兼容取队首。"""
    assert _earliest_submission({3: 5.0, 1: 2.0}) == 2.0
    assert _earliest_submission([7.0, 9.0]) == 7.0


# ------------------------------------------------------ ws_send 有序还槽语义


def _sender_state(slots: int = 2):
    state = ServerState(queue_out=queue.Queue())
    ensure_server_runtime(state)
    state.tasks[KEY] = TaskLifecycle(segment_slots=asyncio.Semaphore(slots))
    state.sockets["socket-1"] = object()
    outbound = asyncio.Queue()
    state.out_queues["socket-1"] = outbound
    return state, state.queue_out, outbound, state.tasks[KEY].segment_slots


@pytest.mark.asyncio
async def test_ws_send_releases_slots_only_at_ordered_consumption():
    """seq=1(final) 缓冲期间不还槽；seq=0 到达有序分发后分别精确归还 0 与 1。

    final（seq=1）先到：缓冲与格式化都发生在 ingest 内，ack 在发布之后，
    期间 pending_segments[key] 始终非空（空闲看门狗不适用）。
    """
    state, queue_out, outbound, slots = _sender_state()
    register_segment_submission(state, KEY, 10.0, seq_no=0)
    register_segment_submission(state, KEY, 20.0, seq_no=1)
    # 模拟两段都在途：名额已占满
    await slots.acquire()
    await slots.acquire()
    assert slots._value == 0

    sender = asyncio.create_task(ws_send(SimpleNamespace(state=state)))
    try:
        # 末段（final）先到：被 merger 缓冲，无发布、无还槽
        queue_out.put(_segment(1, text="乙", is_final=True))
        await asyncio.sleep(0.15)
        assert outbound.empty(), "缓冲中的乱序段不得提前发布"
        assert slots._value == 0, "乱序缓冲期间不得提前还在途名额"
        assert state.pending_segments.get(KEY) == {0: 10.0, 1: 20.0}

        # 前段到达：有序推进，先发布 seq=0 快照，再发布格式化后的 final
        queue_out.put(_segment(0, text="甲"))
        first = json.loads(await asyncio.wait_for(outbound.get(), timeout=2))
        final = json.loads(await asyncio.wait_for(outbound.get(), timeout=2))
        assert first["text"] == "甲" and first["is_final"] is False
        assert final["is_final"] is True and final["text"] == "甲乙"
        assert slots._value == 2, "两条有序发布必须分别精确归还 0 与 1"
        assert KEY not in state.pending_segments
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)


@pytest.mark.asyncio
async def test_ws_send_reuses_preexisting_merger_without_closing_it():
    """预置 merger（共享父进程标点）只复用、退出不关闭、也不摘除。"""
    state, queue_out, outbound, _slots = _sender_state()
    preexisting = ReorderMerger()
    state.reorder_merger = preexisting

    sender = asyncio.create_task(ws_send(SimpleNamespace(state=state)))
    try:
        queue_out.put(Result(
            task_id="task-1", socket_id="socket-1", type="mic",
            text="你好", is_final=False,
        ))
        message = json.loads(await asyncio.wait_for(outbound.get(), timeout=2))
        assert message["text"] == "你好"
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)

    assert state.reorder_merger is preexisting
    # 未被 close：执行器仍能接受工作
    preexisting._executor.submit(lambda: None).result(timeout=2)
    preexisting.close()


@pytest.mark.asyncio
async def test_ws_send_closes_self_created_merger_on_exit():
    """自建 merger 在退出时关闭回收，并从 state 摘除。"""
    state, queue_out, _outbound, _slots = _sender_state()
    queue_out.put(None)
    await asyncio.wait_for(ws_send(SimpleNamespace(state=state)), timeout=5)
    assert state.reorder_merger is None


def test_state_lifecycle_drops_merger_entries():
    """begin_task 重开与 transition_terminal 终态都清理 merger 的任务缓冲。"""
    state = ServerState()
    ensure_server_runtime(state)

    class RecordingMerger:
        def __init__(self):
            self.dropped = []

        def drop_task(self, key):
            self.dropped.append(key)

    recorder = RecordingMerger()
    state.reorder_merger = recorder
    begin_task(state, KEY)
    transition_terminal(state, KEY, "FAILED", code="inference_failed")
    assert recorder.dropped == [KEY, KEY]


def _interpolated_segment(
    seq_no: int,
    text: str,
    timestamps: list[float],
    *,
    offset: float,
    overlap: float,
    is_final: bool = False,
) -> SegmentResult:
    """真实文件段：interpolate 后端逐字符插值，时间戳带 ±1.5s 误差。"""
    return SegmentResult(
        task_id="task-1",
        socket_id="socket-1",
        type="file",
        seq_no=seq_no,
        offset=offset,
        overlap=overlap,
        duration_delta=25.0,
        time_start=0.0,
        time_submit=1.0 + seq_no,
        time_complete=2.0 + seq_no,
        raw_text=text,
        tokens=list(text),
        timestamps=list(timestamps),
        is_final=is_final,
        owner_kind="ws",
    )


@pytest.mark.asyncio
async def test_interpolate_backend_dedupes_two_segment_overlap_without_interleaving(monkeypatch):
    """interpolate 后端 2s 重叠：两段按文本去重，text/text_accu 一致且无字符交错。"""
    monkeypatch.setattr(ServerConfig, "aligner_backend", "interpolate")
    merger = ReorderMerger()
    try:
        (first,) = await merger.ingest(_interpolated_segment(
            0, "一下子就觉得好轻松。",
            [22.0, 23.6, 25.1, 26.4, 27.9, 29.3, 30.8, 32.0, 33.6, 35.1],
            offset=0.0, overlap=0.0,
        ))
        assert first.text == "一下子就觉得好轻松。"

        (final,) = await merger.ingest(_interpolated_segment(
            1, "觉得好轻松，这种感觉",
            [0.4, 1.9, 3.2, 4.8, 6.1, 7.5, 9.0, 10.4, 11.9, 13.2],
            offset=23.0, overlap=2.0, is_final=True,
        ))
    finally:
        merger.close()

    assert final.is_final is True
    assert final.text == "一下子就觉得好轻松，这种感觉"
    assert final.text_accu == final.text
    # file 任务契约：tokens 拼接与 text_accu 逐字一致，长度与时间戳等长
    assert "".join(final.tokens) == final.text_accu
    assert len(final.tokens) == len(final.timestamps)
    assert all(a <= b for a, b in zip(final.timestamps, final.timestamps[1:]))
    # 基线 bug 的典型产物：前后段字符逐字交错
    assert "松觉得" not in final.text


@pytest.mark.asyncio
async def test_interpolate_unmatched_english_handoff_keeps_token_text_contract(monkeypatch):
    monkeypatch.setattr(ServerConfig, "aligner_backend", "interpolate")
    merger = ReorderMerger()
    try:
        await merger.ingest(_interpolated_segment(
            0, "end", [0.0, 0.1, 0.2], offset=0.0, overlap=0.0
        ))
        (final,) = await merger.ingest(_interpolated_segment(
            1, "xyz", [0.0, 0.1, 0.2], offset=1.0, overlap=2.0, is_final=True
        ))

    finally:
        merger.close()
    assert final.text == final.text_accu == "end xyz"
    assert "".join(final.tokens) == final.text_accu
    assert len(final.tokens) == len(final.timestamps)


@pytest.mark.asyncio
async def test_aligner_backend_decides_approximate_timestamps(monkeypatch):
    """只有 interpolate（大小写不敏感）后端才按近似时间戳做文本重叠去重。"""
    calls: list[bool] = []
    real = reorder_merger_module.merge_tokens_by_sequence_matcher

    def record(**kwargs):
        calls.append(kwargs["approximate_timestamps"])
        return real(**kwargs)

    monkeypatch.setattr(reorder_merger_module, "merge_tokens_by_sequence_matcher", record)
    for backend in ("gguf", "MLX", "Interpolate"):
        monkeypatch.setattr(ServerConfig, "aligner_backend", backend)
        merger = ReorderMerger()
        try:
            await merger.ingest(_segment(0, text="甲"))
            await merger.ingest(_segment(1, text="乙", is_final=True))
        finally:
            merger.close()

    # 每个后端两段：首段与次段都传递同一取值
    assert calls == [False, False, False, False, True, True]
