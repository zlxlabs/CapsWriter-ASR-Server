# coding: utf-8
"""服务端任务级 JSONL 台账：真实 producer 落盘，真实读者脚本汇总。

覆盖卡面 6 条行为验收与不变式：

* 完整 WS 与 HTTP 任务各产出 1 条 status=done 的合法行，字段齐全且不含 text/rtf；
* 断连失败产出 status=failed 且 code 非空，未收齐音频时 recv_s/tail_s 为 null；
* transition_terminal(..., 'FAILED') 缺少 code 时直接抛 ValueError；
* begin_task 之前的准入拒绝产出 status=rejected 且 code 非空；
* 坏首帧恰好一条台账：带 task_id 记 failed，没有 task_id 记 rejected（均 bad_request）；
* rejected 行带 model 与 git_sha，汇总脚本按 model 聚合时归属真实模型；
* HTTP 写路由的鉴权失败（401 unauthorized）不写台账；
* 不可写路径 fail-open 并记 task-ledger-init-degraded；关闭开关不写文件；
* scripts/task_ledger_summary.py 直接读真实产出的 JSONL 并汇总一致。

另锁死：begin_task 覆盖同连接旧任务时旧任务也必须有终态行（每个 begin_task 恰好
一条台账）；批推理 infer_s 按 duration_delta 占比分摊且之和等于整批耗时，
空段 infer_s 为 None。
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import multiprocessing
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import websockets

REPO_ROOT = Path(__file__).resolve().parents[1]
SUMMARY = REPO_ROOT / "scripts" / "task_ledger_summary.py"

from config_server import ServerConfig  # noqa: E402
from core.server.connection.ws_recv import ws_recv  # noqa: E402
from core.server.schema import SegmentResult, Task  # noqa: E402
from core.server.state import (  # noqa: E402
    ServerState,
    WorkerState,
    begin_task,
    make_task_key,
    note_audio_received,
    note_segment_infer,
    register_http_job,
    transition_terminal,
)
from core.server.task_ledger import (  # noqa: E402
    LEDGER_SCHEMA_VERSION,
    configure_task_ledger,
    emit_node_start,
    emit_rejected,
    reset_task_ledger,
)
from core.server.worker.pipeline import TaskPipeline  # noqa: E402
from tests.harness.client import send_audio, collect_terminal  # noqa: E402
from tests.harness.fake_engine import ProgrammableFakeEngine  # noqa: E402
from tests.harness.worker import run_fake_worker  # noqa: E402


@pytest.fixture
def ledger_path(tmp_path, monkeypatch):
    """每个测试用独立临时文件，绝不写仓库真实 logs/tasks.jsonl。"""
    path = tmp_path / "tasks.jsonl"
    monkeypatch.setenv("CW_TASK_LEDGER_ENABLED", "1")
    monkeypatch.setenv("CW_TASK_LEDGER_PATH", str(path))
    monkeypatch.setenv("CW_TASK_LEDGER_RETENTION_DAYS", "30")
    reset_task_ledger()
    configure_task_ledger(path=path, enabled=True, retention_days=30)
    yield path
    reset_task_ledger()


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _task_rows(path: Path, task_id: str) -> list[dict]:
    return [
        row for row in _rows(path)
        if row.get("event") == "task" and row.get("task_id") == task_id
    ]


DONE_FIELDS = {
    "v", "event", "status", "code", "ts", "run_id", "git_sha", "model",
    "owner_kind", "owner", "task_id", "source", "encoding", "audio_s",
    "wall_s", "recv_s", "tail_s", "infer_s", "infer_segments", "segments",
}


def _assert_done_shape(row: dict) -> None:
    assert row["v"] == LEDGER_SCHEMA_VERSION == 1
    assert row["event"] == "task"
    assert row["status"] == "done"
    assert row["code"] is None
    for name in (
        "model", "audio_s", "wall_s", "recv_s", "tail_s", "infer_s",
        "segments", "encoding", "source", "run_id", "git_sha",
    ):
        assert name in row, name
        assert row[name] is not None, name
    assert row["audio_s"] > 0
    assert row["infer_s"] > 0
    assert row["infer_segments"] >= 1
    assert "text" not in row
    assert "rtf" not in row
    assert set(row) == DONE_FIELDS
    assert row["ts"].endswith("Z")


# ---------------------------------------------------------------- 终态收口


def test_failed_without_code_raises(ledger_path):
    """缺少 code 且 record.error_code 为空时，transition_terminal 直接抛 ValueError。"""
    state = ServerState()
    key = make_task_key("ws", "task-no-code", "socket-1")
    begin_task(state, key)
    with pytest.raises(ValueError, match="code"):
        transition_terminal(state, key, "FAILED")
    # fail-fast 不得把任务推进成终态，也不得写台账
    assert state.tasks[key].status == "RECEIVING"
    assert _task_rows(ledger_path, "task-no-code") == []


def test_failed_uses_existing_record_error_code(ledger_path):
    """调用方未传 code 但 record.error_code 已非空时不报错，台账 code 取该值。"""
    state = ServerState()
    key = make_task_key("ws", "task-preset-code", "socket-1")
    begin_task(state, key)
    state.tasks[key].error_code = "preset_code"
    assert transition_terminal(state, key, "FAILED") is True
    rows = _task_rows(ledger_path, "task-preset-code")
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["code"] == "preset_code"
    assert rows[0]["recv_s"] is None
    assert rows[0]["tail_s"] is None
    assert rows[0]["infer_s"] is None


def test_done_row_carries_timings_and_second_terminal_is_silent(ledger_path):
    """收齐音频且有推理后的 DONE 行字段齐全；重复终态不再写第二条。"""
    state = ServerState()
    key = make_task_key("ws", "task-done", "socket-1")
    begin_task(state, key)
    record = state.tasks[key]
    record.samples_total = 32000
    record.segments = 2
    record.encoding = "v1"
    note_audio_received(state, key, source="mic")
    note_segment_infer(state, key, 0.11)
    note_segment_infer(state, key, 0.13)
    time.sleep(0.01)
    assert transition_terminal(state, key, "DONE") is True
    assert transition_terminal(state, key, "DONE") is False
    rows = _task_rows(ledger_path, "task-done")
    assert len(rows) == 1
    _assert_done_shape(rows[0])
    assert rows[0]["source"] == "mic"
    assert rows[0]["owner_kind"] == "ws"
    assert rows[0]["audio_s"] == pytest.approx(2.0)
    assert rows[0]["infer_s"] == pytest.approx(0.24)
    assert rows[0]["infer_segments"] == 2
    assert rows[0]["segments"] == 2
    assert rows[0]["recv_s"] >= 0
    assert rows[0]["tail_s"] >= 0
    assert rows[0]["wall_s"] >= rows[0]["recv_s"]


def test_begin_task_supersedes_previous_task_with_one_ledger_row(ledger_path):
    """同连接重开任务时，被覆盖的旧任务也必须恰好一条终态台账（code=superseded）。"""
    state = ServerState()
    first = make_task_key("ws", "task-old", "socket-1")
    second = make_task_key("ws", "task-new", "socket-1")
    begin_task(state, first)
    begin_task(state, second)
    rows = _task_rows(ledger_path, "task-old")
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["code"] == "superseded"
    assert first not in state.tasks
    note_audio_received(state, second, source="mic")
    note_segment_infer(state, second, 0.05)
    state.tasks[second].samples_total = 16000
    state.tasks[second].segments = 1
    transition_terminal(state, second, "DONE")
    assert len(_task_rows(ledger_path, "task-new")) == 1
    assert len(_task_rows(ledger_path, "task-old")) == 1


def test_null_numeric_fields_are_json_null_not_zero(ledger_path):
    """未发生的数值量写 JSON null，绝不填 0。"""
    state = ServerState()
    key = make_task_key("ws", "task-empty", "socket-1")
    begin_task(state, key)
    transition_terminal(state, key, "FAILED", code="client_disconnected")
    row = _task_rows(ledger_path, "task-empty")[0]
    raw = [
        line for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if "task-empty" in line
    ][0]
    assert row["recv_s"] is None and '"recv_s": null' in raw
    assert row["tail_s"] is None and '"tail_s": null' in raw
    assert row["infer_s"] is None and '"infer_s": null' in raw
    assert row["audio_s"] == 0.0


# ---------------------------------------------------------------- 准入拒绝


def test_emit_rejected_before_begin_task(ledger_path):
    emit_rejected(
        owner_kind="ws", owner="socket-9", task_id="task-rejected",
        code="overloaded", source="mic",
    )
    rows = _task_rows(ledger_path, "task-rejected")
    assert len(rows) == 1
    assert rows[0]["event"] == "task"
    assert rows[0]["status"] == "rejected"
    assert rows[0]["code"] == "overloaded"
    assert rows[0]["v"] == 1
    assert "text" not in rows[0]


def test_emit_rejected_requires_code(ledger_path):
    with pytest.raises(ValueError):
        emit_rejected(owner_kind="http", owner="", task_id="", code="")


def test_emit_rejected_carries_model_and_git_sha(ledger_path):
    """rejected 行带 model 与 git_sha：汇总按 model 聚合时不再落进空桶。"""
    emit_rejected(
        owner_kind="ws", owner="socket-1", task_id="",
        code="overloaded", git_sha="abc1234",
    )
    emit_rejected(
        owner_kind="http", owner="upload-1", task_id="",
        code="server_busy", git_sha="def5678", model="model-x",
    )
    default_row, explicit_row = _rows(ledger_path)
    # model 缺省取 Config.model_type，与已受理任务的终态行同一来源
    assert default_row["model"] == ServerConfig.model_type
    assert default_row["git_sha"] == "abc1234"
    # 显式传入时不被默认值覆盖
    assert explicit_row["model"] == "model-x"
    assert explicit_row["git_sha"] == "def5678"


# ---------------------------------------------------------------- fail-open / 开关


def test_unwritable_path_fails_open(tmp_path, monkeypatch, caplog):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("file", encoding="utf-8")
    target = blocked / "tasks.jsonl"
    monkeypatch.setenv("CW_TASK_LEDGER_ENABLED", "1")
    monkeypatch.setenv("CW_TASK_LEDGER_PATH", str(target))
    reset_task_ledger()
    caplog.set_level(logging.WARNING)
    configure_task_ledger()
    state = ServerState()
    key = make_task_key("ws", "task-degraded", "socket-1")
    begin_task(state, key)
    note_segment_infer(state, key, 0.2)
    # 业务路径不抛：终态仍然落到内存
    assert transition_terminal(state, key, "DONE") is True
    assert state.tasks[key].status == "DONE"
    assert not target.exists()
    assert any("task-ledger-init-degraded" in record.getMessage() for record in caplog.records)
    reset_task_ledger()


def test_disabled_ledger_writes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "tasks.jsonl"
    monkeypatch.setenv("CW_TASK_LEDGER_ENABLED", "0")
    monkeypatch.setenv("CW_TASK_LEDGER_PATH", str(path))
    reset_task_ledger()
    configure_task_ledger()
    state = ServerState()
    key = make_task_key("ws", "task-off", "socket-1")
    begin_task(state, key)
    transition_terminal(state, key, "FAILED", code="client_disconnected")
    emit_rejected(owner_kind="ws", owner="socket-off", task_id="x", code="overloaded")
    emit_node_start(SimpleNamespace(
        state=ServerState(), process_manager=SimpleNamespace(
            models_ready=True, aligner_status="not_required",
            _processes=[], _process=None,
        ),
    ))
    assert not path.exists()
    reset_task_ledger()


def test_illegal_retention_falls_back_with_warning(tmp_path, monkeypatch, caplog):
    path = tmp_path / "tasks.jsonl"
    monkeypatch.setenv("CW_TASK_LEDGER_ENABLED", "1")
    monkeypatch.setenv("CW_TASK_LEDGER_PATH", str(path))
    monkeypatch.setenv("CW_TASK_LEDGER_RETENTION_DAYS", "not-a-number")
    reset_task_ledger()
    caplog.set_level(logging.WARNING)
    configure_task_ledger()
    assert any("task-ledger-init-degraded" in record.getMessage() for record in caplog.records)
    emit_node_start(SimpleNamespace(
        state=ServerState(), process_manager=SimpleNamespace(
            models_ready=False, aligner_status="not_required",
            _processes=[], _process=None,
        ),
    ))
    rows = _rows(path)
    assert len(rows) == 1 and rows[0]["event"] == "node_start"
    reset_task_ledger()


# ---------------------------------------------------------------- 批推理 infer_s 分摊


class _Stream:
    def __init__(self):
        self.result = SimpleNamespace(text="你好", tokens=["你", "好"], timestamps=[0.0, 0.1])

    def accept_waveform(self, sample_rate, audio):
        self.sample_rate = sample_rate
        self.samples = audio


class _BatchEngine:
    """可控耗时的批引擎：整批只睡一次，供分摊断言取真实批耗时。"""

    capabilities = []

    def __init__(self, sleep_s: float):
        self.sleep_s = sleep_s
        self.batch_calls = 0

    def create_stream(self):
        return _Stream()

    def decode_stream(self, stream, context="", language="auto"):
        time.sleep(self.sleep_s)

    def decode_streams(self, streams, contexts, languages):
        self.batch_calls += 1
        time.sleep(self.sleep_s)


def _pcm_task(task_id: str, samples: int, *, overlap: float, is_final: bool,
              seq_no: int) -> Task:
    return Task(
        type="mic", data=np.zeros(samples, dtype=np.float32).tobytes(),
        offset=0.0, overlap=overlap, task_id=task_id, socket_id="socket-1",
        is_final=is_final, time_start=0.0, time_submit=0.0, seq_no=seq_no,
    )


def test_batch_infer_s_is_apportioned_by_duration_delta():
    """整批纯推理耗时按各非空段 duration_delta 占比分摊，之和等于批耗时；空段为 None。"""
    engine = _BatchEngine(sleep_s=0.05)
    pipeline = TaskPipeline(engine, state=WorkerState())
    tasks = [
        _pcm_task("A", 16000, overlap=0.0, is_final=False, seq_no=0),   # delta 1.0
        _pcm_task("B", 100, overlap=0.0, is_final=False, seq_no=0),     # 空段
        _pcm_task("C", 32000, overlap=0.0, is_final=True, seq_no=0),    # delta 2.0
    ]
    results = pipeline.process_segments_batch(tasks)
    assert engine.batch_calls == 1
    assert results[1].skipped_empty is True
    assert results[1].infer_s is None
    assert results[0].infer_s is not None and results[2].infer_s is not None
    assert results[0].infer_s == pytest.approx(results[2].infer_s / 2, rel=1e-6)
    total = results[0].infer_s + results[2].infer_s
    assert total == pytest.approx(results[0].infer_s * 3, rel=1e-9)
    assert total >= 0.05


def test_batch_infer_s_splits_evenly_when_duration_delta_is_zero():
    """非空段 duration_delta 之和 <= 0 时按段数均摊。"""
    engine = _BatchEngine(sleep_s=0.0)
    pipeline = TaskPipeline(engine, state=WorkerState())
    # overlap == 片段时长且非 final → duration_delta == 0，仍是非空段
    tasks = [
        _pcm_task("A", 16000, overlap=1.0, is_final=False, seq_no=0),
        _pcm_task("B", 16000, overlap=1.0, is_final=False, seq_no=1),
    ]
    results = pipeline.process_segments_batch(tasks)
    assert results[0].duration_delta == 0.0
    assert results[0].infer_s == pytest.approx(results[1].infer_s)
    assert results[0].infer_s >= 0.0


def test_process_segment_records_its_own_infer_s():
    engine = _BatchEngine(sleep_s=0.02)
    pipeline = TaskPipeline(engine, state=WorkerState())
    segment = pipeline.process_segment(
        _pcm_task("A", 16000, overlap=0.0, is_final=True, seq_no=0)
    )
    assert segment.infer_s is not None and segment.infer_s >= 0.02
    empty = pipeline.process_segment(
        _pcm_task("B", 100, overlap=0.0, is_final=True, seq_no=0)
    )
    assert empty.skipped_empty is True
    assert empty.infer_s is None


# ---------------------------------------------------------------- 真实 WS 端到端


async def _serve_ws(app, ready):
    server = await websockets.serve(
        __import__("functools").partial(
            __import__("core.server.connection.ws_recv", fromlist=["ws_recv"]).ws_recv,
            app=app,
        ),
        "127.0.0.1", 0, max_size=None, ping_interval=None,
    )
    from core.server.connection.ws_send import ws_send

    sender = asyncio.create_task(ws_send(app))
    ready.set()
    try:
        await sender
    finally:
        server.close()
        await server.wait_closed()
    return server


@pytest.mark.asyncio
async def test_ws_paths_emit_done_failed_and_rejected(ledger_path, monkeypatch):
    """真实 ws_recv/ws_send + 真实 worker 子进程：成功、断连失败、准入拒绝各一行。"""
    monkeypatch.setattr(ServerConfig, "seg_cut_snap", False)
    monkeypatch.setattr(ServerConfig, "max_tasks", 1)
    manager = multiprocessing.Manager()
    queue_in = multiprocessing.Queue()
    queue_out = multiprocessing.Queue()
    sockets_id = manager.list()
    calls = manager.list()
    state = ServerState(queue_in=queue_in, queue_out=queue_out)
    state.sockets_id = sockets_id
    app = SimpleNamespace(state=state)
    worker = multiprocessing.Process(
        target=run_fake_worker,
        args=(queue_in, queue_out, sockets_id, {
            "supports_timestamps": True,
            "result_text": "正文",
            "result_tokens": ["正", "文"],
            "result_timestamps": [0.1, 0.2],
            "delay_seconds": 0.05,
            "delay_on_call": 1,
        }, calls),
        daemon=True,
    )
    worker.start()
    from core.server.connection.ws_send import ws_send
    import functools
    from core.server.connection.ws_recv import ws_recv

    server = await websockets.serve(
        functools.partial(ws_recv, app=app), "127.0.0.1", 0,
        max_size=None, ping_interval=None,
    )
    sender = asyncio.create_task(ws_send(app))
    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    done_id = "task-ws-done"
    failed_id = "task-ws-failed"
    rejected_id = "task-ws-rejected"
    try:
        async def wait_task_accepted(task_id: str, timeout: float = 5.0) -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if any(key[2] == task_id for key in state.tasks):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内被受理")

        samples = np.zeros(16000, dtype=np.float32)
        async with websockets.connect(url, max_size=None, ping_interval=None) as client:
            await send_audio(
                client, samples, task_id=done_id, source="mic",
                seg_duration=5, seg_overlap=0, chunk_seconds=1.0,
            )
            messages, _ = await collect_terminal(client, task_id=done_id, timeout=15)
        assert messages[-1]["is_final"] is True

        async with websockets.connect(url, max_size=None, ping_interval=None) as client:
            await client.send(json.dumps({
                "task_id": failed_id, "source": "mic", "data": "",
                "is_final": False, "time_start": time.time(),
                "seg_duration": 5, "seg_overlap": 0,
            }))
            await wait_task_accepted(failed_id)
            # 客户端在末帧前断开：已受理任务以 client_disconnected 收口

        async with websockets.connect(url, max_size=None, ping_interval=None) as holder:
            await holder.send(json.dumps({
                "task_id": "task-ws-holder", "source": "mic", "data": "",
                "is_final": False, "time_start": time.time(),
                "seg_duration": 5, "seg_overlap": 0,
            }))
            await wait_task_accepted("task-ws-holder")
            async with websockets.connect(url, max_size=None, ping_interval=None) as rejected:
                await rejected.send(json.dumps({
                    "task_id": rejected_id, "source": "file", "data": "",
                    "is_final": False, "time_start": time.time(),
                    "seg_duration": 5, "seg_overlap": 0,
                }))
                reply = json.loads(await asyncio.wait_for(rejected.recv(), 5))
            assert reply["code"] == "overloaded"
    finally:
        server.close()
        await server.wait_closed()
        queue_in.put(None)
        await asyncio.to_thread(worker.join, 5)
        queue_out.put(None)
        await asyncio.wait_for(sender, 5)

    done_rows = _task_rows(ledger_path, done_id)
    assert len(done_rows) == 1
    _assert_done_shape(done_rows[0])
    assert done_rows[0]["source"] == "mic"
    assert done_rows[0]["audio_s"] == pytest.approx(1.0, abs=0.01)

    failed_rows = _task_rows(ledger_path, failed_id)
    assert len(failed_rows) == 1
    assert failed_rows[0]["status"] == "failed"
    assert failed_rows[0]["code"] == "client_disconnected"
    assert failed_rows[0]["recv_s"] is None
    assert failed_rows[0]["tail_s"] is None
    assert failed_rows[0]["infer_s"] is None

    rejected_rows = _task_rows(ledger_path, rejected_id)
    assert len(rejected_rows) == 1
    assert rejected_rows[0]["status"] == "rejected"
    assert rejected_rows[0]["code"] == "overloaded"
    assert rejected_rows[0]["model"] == ServerConfig.model_type
    assert rejected_rows[0]["git_sha"] == state.git_sha


@pytest.mark.parametrize(
    ("frame", "task_id", "status"),
    [
        ({"task_id": "task-bad-first", "source": "tel"}, "task-bad-first", "failed"),
        ({"source": "mic"}, "", "rejected"),
        ({"task_id": 123, "source": "mic"}, "", "rejected"),
    ],
    ids=["with-task-id", "missing-task-id", "non-string-task-id"],
)
@pytest.mark.asyncio
async def test_ws_bad_first_frame_writes_exactly_one_ledger_row(
    ledger_path, frame, task_id, status,
):
    """真实 ws_recv：坏首帧恰好一条台账——带 task_id 记 failed，没有 task_id 记 rejected。"""
    state = ServerState()
    state.sockets_id = []
    app = SimpleNamespace(state=state)
    server = await websockets.serve(
        functools.partial(ws_recv, app=app), "127.0.0.1", 0,
        max_size=None, ping_interval=None,
    )
    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with websockets.connect(url, max_size=None, ping_interval=None) as client:
            await client.send(json.dumps({
                "data": "", "is_final": False, "time_start": 0, **frame,
            }))
            error = json.loads(await asyncio.wait_for(client.recv(), 5))
            assert error["code"] == "bad_request"
            assert error["task_id"] == task_id
    finally:
        # wait_closed 等全部连接的 ws_recv 协程（含 finally 清理）跑完
        server.close()
        await server.wait_closed()

    rows = _rows(ledger_path)
    assert len(rows) == 1
    assert rows[0]["status"] == status
    assert rows[0]["code"] == "bad_request"
    assert rows[0]["task_id"] == task_id
    assert rows[0]["owner_kind"] == "ws"
    assert rows[0]["model"] == ServerConfig.model_type
    assert rows[0]["git_sha"] == state.git_sha


# ---------------------------------------------------------------- 真实 HTTP 端到端


def _wav_bytes(samples: int = 16000) -> bytes:
    import struct
    pcm = np.zeros(samples, dtype="<f4").tobytes()
    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16, 3, 1, 16000,
        16000 * 4, 4, 32, b"data", data_size,
    )
    return header + pcm


@pytest.mark.asyncio
async def test_http_done_and_rejected_rows(ledger_path, tmp_path, monkeypatch):
    """真实 HttpServer + HttpFileRunner + worker：成功一行 done，名额满时一行 rejected。"""
    aiohttp = pytest.importorskip("aiohttp")
    del aiohttp
    monkeypatch.setattr(ServerConfig, "seg_cut_snap", False)
    monkeypatch.setattr(ServerConfig, "max_tasks", 3)
    from core.server.http_file_runner import HttpFileRunner
    from core.server.http_server import HttpServer
    from core.server.connection.ws_send import ws_send
    from tests.harness.worker import run_recording_worker

    manager = multiprocessing.Manager()
    queue_in = multiprocessing.Queue()
    queue_out = multiprocessing.Queue()
    state = ServerState(queue_in=queue_in, queue_out=queue_out)
    state.sockets_id = manager.list()
    state.active_http_jobs = manager.list()
    received = manager.list()
    calls = manager.list()
    loop = asyncio.get_running_loop()
    app = SimpleNamespace(state=state, loop=loop)
    worker = multiprocessing.Process(
        target=run_recording_worker,
        args=(queue_in, queue_out, state.sockets_id, state.active_http_jobs, {
            "supports_timestamps": True,
            "result_text": "正文",
            "result_tokens": ["正", "文"],
            "result_timestamps": [0.1, 0.2],
        }, calls, received),
        daemon=True,
    )
    worker.start()
    from core.server.worker.process_manager import ProcessManager
    state.recognize_process = worker
    process_manager = ProcessManager(app)
    process_manager._process = worker
    process_manager.is_alive = True
    app.process_manager = process_manager
    await asyncio.to_thread(process_manager._wait_for_models)

    http_server = HttpServer(app, "127.0.0.1", 0, tmp_path / "httpdata")
    http_server.prepare()
    runner = HttpFileRunner(state, http_server)
    http_server.attach_runner(runner)
    state.http_result_sink = runner.result_sink
    app.http_file_runner = runner
    state.app = app
    await http_server._runner.setup()
    site = http_server._web.TCPSite(http_server._runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    sender = asyncio.create_task(ws_send(app))
    base = f"http://127.0.0.1:{port}"
    job_id = None
    try:
        import httpx
        body = _wav_bytes(16000)
        digest = __import__("hashlib").sha256(body).hexdigest()
        async with httpx.AsyncClient(timeout=30) as client:
            created = await client.post(
                f"{base}/v1/uploads",
                headers={"Authorization": "Bearer token-1", "Idempotency-Key": "key-1"},
                json={"size_bytes": len(body), "sha256": digest},
            )
            assert created.status_code == 201, created.text
            upload_id = created.json()["upload_id"]
            patched = await client.patch(
                f"{base}/v1/uploads/{upload_id}",
                headers={
                    "Authorization": "Bearer token-1",
                    "Upload-Offset": "0",
                    "Content-Type": "application/octet-stream",
                },
                content=body,
            )
            assert patched.status_code == 204, patched.text
            committed = await client.post(
                f"{base}/v1/uploads/{upload_id}/commit",
                headers={"Authorization": "Bearer token-1", "Content-Length": "0"},
            )
            assert committed.status_code == 202, committed.text
            job_id = committed.json()["job_id"]
            deadline = loop.time() + 30
            while loop.time() < deadline:
                status = await client.get(
                    f"{base}/v1/jobs/{job_id}",
                    headers={"Authorization": "Bearer token-1"},
                )
                if status.json()["state"] in {"DONE", "FAILED"}:
                    break
                await asyncio.sleep(0.05)
            assert status.json()["state"] == "DONE", status.text

            # 名额占满：SQLite 持久化队列预算 = max_tasks(3) - WS_RESERVED_SLOTS(2) = 1，
            # 上面的 Job 已终态不占名额；先占住 runner 运行闸门提交一个保持 QUEUED 的
            # 真实 Job，再提交第二条必须触发 429 too_many_jobs 与 rejected 台账。
            await runner._run_gate.acquire()
            holding_job_id = None
            try:
                holding = await client.post(
                    f"{base}/v1/uploads",
                    headers={"Authorization": "Bearer token-holding", "Idempotency-Key": "key-holding"},
                    json={"size_bytes": len(body), "sha256": digest},
                )
                assert holding.status_code == 201, holding.text
                upload_holding = holding.json()["upload_id"]
                patched_holding = await client.patch(
                    f"{base}/v1/uploads/{upload_holding}",
                    headers={
                        "Authorization": "Bearer token-holding",
                        "Upload-Offset": "0",
                        "Content-Type": "application/octet-stream",
                    },
                    content=body,
                )
                assert patched_holding.status_code == 204, patched_holding.text
                committed_holding = await client.post(
                    f"{base}/v1/uploads/{upload_holding}/commit",
                    headers={"Authorization": "Bearer token-holding", "Content-Length": "0"},
                )
                assert committed_holding.status_code == 202, committed_holding.text
                holding_job_id = committed_holding.json()["job_id"]

                rejected = await client.post(
                    f"{base}/v1/uploads",
                    headers={"Authorization": "Bearer token-2", "Idempotency-Key": "key-2"},
                    json={"size_bytes": len(body), "sha256": digest},
                )
                assert rejected.status_code == 201, rejected.text
                upload2 = rejected.json()["upload_id"]
                await client.patch(
                    f"{base}/v1/uploads/{upload2}",
                    headers={
                        "Authorization": "Bearer token-2", "Upload-Offset": "0",
                        "Content-Type": "application/octet-stream",
                    },
                    content=body,
                )
                busy = await client.post(
                    f"{base}/v1/uploads/{upload2}/commit",
                    headers={"Authorization": "Bearer token-2", "Content-Length": "0"},
                )
                assert busy.status_code == 429, busy.text
                assert busy.json()["code"] == "too_many_jobs"
            finally:
                if holding_job_id is not None:
                    runner.cancel(holding_job_id)
                runner._run_gate.release()
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
        await http_server.stop()
        queue_in.put(None)
        await asyncio.to_thread(worker.join, 5)
        queue_out.put(None)

    assert job_id is not None
    done_rows = _task_rows(ledger_path, job_id)
    assert len(done_rows) == 1, _rows(ledger_path)
    _assert_done_shape(done_rows[0])
    assert done_rows[0]["source"] == "file"
    assert done_rows[0]["owner_kind"] == "http"
    assert done_rows[0]["audio_s"] == pytest.approx(1.0, abs=0.05)

    rejected_rows = [
        row for row in _rows(ledger_path)
        if row.get("status") == "rejected" and row.get("code") == "too_many_jobs"
    ]
    assert len(rejected_rows) == 1
    assert rejected_rows[0]["owner_kind"] == "http"


@pytest.mark.asyncio
async def test_http_server_busy_is_rejected(ledger_path, tmp_path, monkeypatch):
    """handler 名额满时在 begin_task 之前拒绝，产出 status=rejected code=server_busy。"""
    pytest.importorskip("aiohttp")
    from core.server.http_server import HttpServer, MAX_HANDLERS

    state = ServerState()
    app = SimpleNamespace(state=state, loop=asyncio.get_running_loop())
    http_server = HttpServer(app, "127.0.0.1", 0, tmp_path / "httpdata")
    http_server.prepare()
    await http_server._runner.setup()
    site = http_server._web.TCPSite(http_server._runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    # 把 handler 名额占满：下一个请求必须拿到 server_busy
    for _ in range(MAX_HANDLERS):
        await http_server._handler_slots.acquire()
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                f"http://127.0.0.1:{port}/v1/jobs/job-x",
                headers={"Authorization": "Bearer token-1"},
            )
        assert response.status_code == 429
        assert response.json()["code"] == "server_busy"
    finally:
        for _ in range(MAX_HANDLERS):
            http_server._handler_slots.release()
        await http_server.stop()

    rows = [row for row in _rows(ledger_path) if row.get("status") == "rejected"]
    assert len(rows) == 1
    assert rows[0]["code"] == "server_busy"
    assert rows[0]["owner_kind"] == "http"
    assert rows[0]["model"] == ServerConfig.model_type
    assert rows[0]["git_sha"] == state.git_sha


@pytest.mark.asyncio
async def test_http_unauthorized_is_not_ledgered(ledger_path, tmp_path):
    """真实 HttpServer：写路由上的 401 unauthorized 是鉴权失败，不写 rejected 行。

    对照：同一路由上带令牌但未被受理的 400 仍记一条 rejected，证明 401 的零行
    不是因为台账没开。
    """
    pytest.importorskip("aiohttp")
    from core.server.http_server import HttpServer

    state = ServerState()
    app = SimpleNamespace(state=state, loop=asyncio.get_running_loop())
    http_server = HttpServer(app, "127.0.0.1", 0, tmp_path / "httpdata")
    http_server.prepare()
    await http_server._runner.setup()
    site = http_server._web.TCPSite(http_server._runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    body = {"size_bytes": 4, "sha256": hashlib.sha256(b"abcd").hexdigest()}
    unknown_upload = "00000000-0000-4000-8000-000000000000"
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            missing_token = await client.post(
                f"{base}/v1/uploads",
                headers={"Idempotency-Key": "key-1"},
                json=body,
            )
            assert (missing_token.status_code, missing_token.json()["code"]) == (
                401, "unauthorized",
            )
            missing_token_commit = await client.post(
                f"{base}/v1/uploads/{unknown_upload}/commit",
                headers={"Content-Length": "0"},
            )
            assert (missing_token_commit.status_code, missing_token_commit.json()["code"]) == (
                401, "unauthorized",
            )
            not_admitted = await client.post(
                f"{base}/v1/uploads",
                headers={"Authorization": "Bearer token-1"},
                json=body,
            )
            assert not_admitted.status_code == 400
    finally:
        await http_server.stop()

    assert [(row["status"], row["code"]) for row in _rows(ledger_path)] == [
        ("rejected", "idempotency_key_required"),
    ]


# ---------------------------------------------------------------- 读者脚本消费真实产出


def test_summary_script_reads_real_ledger(ledger_path):
    """跨 JSONL 持久化边界：汇总脚本直接读真实 task_ledger 写出的文件。"""
    state = ServerState()
    done_key = make_task_key("ws", "task-sum-done", "socket-1")
    begin_task(state, done_key)
    state.tasks[done_key].samples_total = 48000
    state.tasks[done_key].segments = 3
    note_audio_received(state, done_key, source="mic")
    note_segment_infer(state, done_key, 0.30)
    time.sleep(0.01)
    transition_terminal(state, done_key, "DONE")

    failed_key = make_task_key("http", "task-sum-failed")
    state.active_http_jobs = []
    register_http_job(state, "task-sum-failed")
    begin_task(state, failed_key)
    transition_terminal(state, failed_key, "FAILED", code="decode_failed")
    emit_rejected(
        owner_kind="ws", owner="socket-2", task_id="task-sum-rejected",
        code="overloaded", source="file",
    )
    emit_node_start(SimpleNamespace(
        state=state, process_manager=SimpleNamespace(
            models_ready=True, aligner_status="not_required",
            _processes=[], _process=None,
        ),
    ))

    proc = subprocess.run(
        [sys.executable, str(SUMMARY), str(ledger_path), "--json"],
        check=True, capture_output=True, text=True,
    )
    summary = json.loads(proc.stdout)
    assert summary["tasks"] == 3
    by_status = {item["status"]: item for item in summary["by_status"]}
    assert by_status["done"]["count"] == 1
    assert by_status["failed"]["count"] == 1
    assert by_status["rejected"]["count"] == 1
    assert by_status["done"]["audio_s"] == pytest.approx(3.0)
    assert by_status["done"]["infer_s_avg"] == pytest.approx(0.30, abs=1e-9)
    # 等效 RTF 由读者事后计算，台账本身不存 rtf
    assert by_status["done"]["rtf"] == pytest.approx(0.30 / 3.0)
    codes = {item["code"]: item["count"] for item in summary["by_code"]}
    assert codes["decode_failed"] == 1
    assert codes["overloaded"] == 1
    assert summary["node_starts"] == 1
    # rejected 行带 model：三种状态都归属真实模型，没有 model=None 的空桶
    by_model = {(item["model"], item["status"]): item["count"] for item in summary["by_model"]}
    assert by_model == {
        (ServerConfig.model_type, name): 1 for name in ("done", "failed", "rejected")
    }
    # null 字段不进入均值：失败行 infer_s 为 null，不把 done 的均值拉低
    assert by_status["failed"]["infer_s_avg"] is None


def test_summary_help_mentions_json():
    proc = subprocess.run(
        [sys.executable, str(SUMMARY), "--help"],
        check=True, capture_output=True, text=True,
    )
    assert "--json" in proc.stdout
