"""真实 HTTP 上传、FFmpeg 解码与独立 SQLite 回读的输入完整性回归。"""
from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from core.server.http_file_runner import HttpFileRunner, JobFailure
from tests.test_http_file_runner import (
    install_recording_ffmpeg,
    pytestmark,
    raw_get,
    read_ffmpeg_invocations,
    read_ffmpeg_starts,
    running_runner_server,
    submit,
    tone_pcm,
    wait_terminal,
)


def _chunk(tag: bytes, payload: bytes) -> bytes:
    return struct.pack("<4sI", tag, len(payload)) + payload + b"\0" * (len(payload) % 2)


def _wav_pair(layout: str) -> tuple[bytes, bytes, int]:
    """坏件保留完整件的 RIFF/data 长度声明，只保留前 16000 个样本。"""
    signal = np.frombuffer(tone_pcm(2.0), dtype="<f4")
    if layout == "odd_data_pad":
        pcm = (128 + signal * 127).astype("u1").tobytes() + b"\x80"
        width = 1
    else:
        pcm = (signal * 32767).astype("<i2").tobytes()
        width = 2
    fmt = _chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 16000, 16000 * width, width, 8 * width))
    list_chunk = _chunk(b"LIST", b"INFO" + _chunk(b"INAM", b"caps\0"))
    # 奇数 JUNK 检查跳过 chunk 时是否包含 pad；data 后的 LIST 不是音频。
    before = _chunk(b"JUNK", b"x") + list_chunk if layout == "list" else b""
    after = list_chunk if layout == "list" else b""
    body = b"WAVE" + fmt + before + _chunk(b"data", pcm) + after
    complete = _chunk(b"RIFF", body)
    data_offset = 12 + len(fmt) + len(before) + 8
    return complete, complete[:data_offset + 16000 * width], len(pcm) // width


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["pcm16", "list", "odd_data_pad"])
async def test_wav_requires_complete_data_before_publishing_result(tmp_path, monkeypatch, layout):
    complete, truncated, samples = _wav_pair(layout)
    ffmpeg_log = install_recording_ffmpeg(tmp_path, monkeypatch)
    async with running_runner_server(tmp_path) as harness:
        for name, payload in [("complete", complete), ("truncated", truncated)]:
            source = tmp_path / f"{name}.wav"
            source.write_bytes(payload)
            recovery = tmp_path / f"{name}.json"
            handle = await submit(harness, source, recovery)
            persisted_source = harness.data_dir / "sources" / f"{handle.upload_id}.bin"
            assert persisted_source.read_bytes() == payload
            status = await wait_terminal(harness, recovery)
            response = await raw_get(harness, recovery, "/result")
            job = harness.read_db(
                "SELECT state, error_code FROM jobs WHERE job_id=?", (handle.job_id,)
            )[0]
            results = harness.read_db("SELECT payload FROM results WHERE job_id=?", (handle.job_id,))
            # 证明 FFmpeg 对两个真实上传输入都正常退出，坏件由容器完整性判据拒绝。
            assert read_ffmpeg_starts(ffmpeg_log)[-1]["argv"][5:7] == ["-i", str(persisted_source)]
            assert read_ffmpeg_invocations(ffmpeg_log)[-1] == {"event": "end", "rc": 0}
            if name == "complete":
                assert status.state == "DONE" and tuple(job) == ("DONE", None)
                assert response.status_code == 200
                assert response.json()["duration"] == pytest.approx(samples / 16000)
                assert len(results) == 1
            else:
                assert (status.state, status.error_code) == ("FAILED", "decode_failed")
                assert tuple(job) == ("FAILED", "decode_failed")
                assert response.status_code == 409
                assert response.json()["code"] == "job_failed"
                assert response.json()["error_code"] == "decode_failed"
                assert not results


@pytest.mark.asyncio
async def test_second_decode_waits_for_first_failure_commit(tmp_path, monkeypatch):
    broken = tmp_path / "broken.mp3"
    broken.write_bytes(bytes((index * 31 + 7) % 251 for index in range(4096)))
    valid = tmp_path / "valid.wav"
    valid.write_bytes(_wav_pair("pcm16")[0])
    a_recovery, b_recovery = tmp_path / "a.json", tmp_path / "b.json"
    ffmpeg_log = install_recording_ffmpeg(tmp_path, monkeypatch)
    before_commit = asyncio.Event()
    allow_commit = asyncio.Event()
    b_at_gate = asyncio.Event()
    b_acquired = asyncio.Event()
    async with running_runner_server(tmp_path) as harness:
        runner = harness.state.app.http_file_runner
        real_fail_job = harness.http_server.fail_job
        real_acquire = runner._run_gate.acquire

        async def blocked_fail_job(job_id, error_code):
            assert error_code == "decode_failed"
            before_commit.set()
            await allow_commit.wait()
            return await real_fail_job(job_id, error_code)

        async def observe_acquire():
            # B 必须实际走到 acquire，否则只看进程日志可能因 B 尚未被调度而假绿。
            is_b = before_commit.is_set()
            if is_b:
                b_at_gate.set()
            result = await real_acquire()
            if is_b:
                b_acquired.set()
            return result

        monkeypatch.setattr(harness.http_server, "fail_job", blocked_fail_job)
        monkeypatch.setattr(runner._run_gate, "acquire", observe_acquire)
        a = await submit(harness, broken, a_recovery)
        try:
            await asyncio.wait_for(before_commit.wait(), 4)
            b = await submit(harness, valid, b_recovery)
            await asyncio.wait_for(b_at_gate.wait(), 4)
            assert not b_acquired.is_set(), "A 未提交失败时 B 已取得运行资格"
            pending = harness.read_db(
                "SELECT job_id, state FROM jobs WHERE job_id IN (?, ?)", (a.job_id, b.job_id)
            )
            assert dict(map(tuple, pending)) == {a.job_id: "RUNNING", b.job_id: "QUEUED"}
            invocations = read_ffmpeg_invocations(ffmpeg_log)
            assert [entry["event"] for entry in invocations] == ["start", "end"]
            assert invocations[1]["rc"] != 0
            a_source = harness.data_dir / "sources" / f"{a.upload_id}.bin"
            assert invocations[0]["argv"][5:7] == ["-i", str(a_source)]
        finally:
            allow_commit.set()

        await wait_terminal(harness, a_recovery)
        await wait_terminal(harness, b_recovery)
        terminal = harness.read_db(
            "SELECT job_id, state, error_code FROM jobs WHERE job_id IN (?, ?)", (a.job_id, b.job_id)
        )
        assert {tuple(row) for row in terminal} == {
            (a.job_id, "FAILED", "decode_failed"), (b.job_id, "DONE", None),
        }
        assert b_acquired.is_set()
        assert [entry["argv"][5:7] for entry in read_ffmpeg_starts(ffmpeg_log)] == [
            ["-i", str(harness.data_dir / "sources" / f"{handle.upload_id}.bin")] for handle in (a, b)
        ]


@pytest.mark.asyncio
async def test_runner_keeps_gate_closed_when_failure_persist_raises(monkeypatch):
    """落库本身失败时走既有非零监督通道，不把失败写入当成已提交。"""
    async def broken_source(job_id):
        raise JobFailure("decode_failed", "解码失败")

    async def broken_store(job_id, error_code):
        assert (job_id, error_code) == ("job-a", "decode_failed")
        raise OSError("终态写入失败")

    runner = HttpFileRunner(SimpleNamespace(), SimpleNamespace(fail_job=broken_store))
    monkeypatch.setattr(runner, "_run_under_gate", broken_source)
    with pytest.raises(SystemExit) as exc:
        await runner._run_job("job-a")
    assert exc.value.code == 1
    assert runner._run_gate.locked()
