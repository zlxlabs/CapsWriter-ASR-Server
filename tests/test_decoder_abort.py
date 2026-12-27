"""#93 解码子进程中止顺序与时长越线回归。"""
from __future__ import annotations

import asyncio
import base64
import functools
import logging
import multiprocessing
import os
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import websockets

from core.protocol import AudioMessage
from core.server.connection import ws_recv as ws_recv_module
from core.server.connection.audio_decoder import AudioDecoder
from core.server.connection.ws_recv import ws_recv
from core.server.connection.ws_send import ws_send
from core.server.http_file_runner import FileSourceDecoder
from tests.harness.client import collect_terminal
from tests.harness.server import ObservedTaskQueue
from tests.harness.worker import run_fake_worker


ISOLATED_TIMEOUT_SECONDS = 15.0
# 与单轮背压准备、终态和关闭握手的判据分开，仅负责隔离进程回收。
ISOLATED_WS_ROUND_TIMEOUT_SECONDS = 25.0


def _encode_audio(samples: np.ndarray, codec: str, output_format: str) -> bytes:
    if shutil.which("ffmpeg") is None:
        pytest.fail("本测试需要真实 ffmpeg")
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "f32le", "-ar", "16000", "-ac", "1", "-i", "pipe:0",
            "-c:a", codec, "-f", output_format, "pipe:1",
        ],
        input=samples.astype("<f4", copy=False).tobytes(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return result.stdout


@pytest.fixture(scope="module")
def long_compressed_audio() -> tuple[np.ndarray, dict[str, bytes]]:
    samples = np.random.default_rng(93).uniform(
        -0.8, 0.8, 60 * 16000
    ).astype("<f4")
    return samples, {
        "flac": _encode_audio(samples, "flac", "flac"),
        "ogg_opus": _encode_audio(samples, "libopus", "ogg"),
    }


def _backpressure_state(reader) -> str:
    return f"paused={reader._paused} buffered={len(reader._buffer)} limit={reader._limit}"


async def _wait_for_backpressure(reader, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    # StreamReader 只有在降至 limit 时才恢复读取，不能用暂停时的高水位判断。
    while not reader._paused:
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"backpressure-setup-failed: ffmpeg stdout 未形成真实背压；"
                f"{_backpressure_state(reader)}"
            )
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_wait_for_backpressure_accepts_stream_reader_hysteresis():
    reader = asyncio.StreamReader(limit=1024)
    transport = Mock(spec=asyncio.ReadTransport)
    reader.set_transport(transport)
    reader.feed_data(bytes(2560))
    transport.pause_reading.assert_called_once()

    # 消费一块后稍停：缓冲已低于暂停水位，但仍高于恢复水位。
    await reader.read(1024)
    await asyncio.sleep(0.01)
    assert 1024 < len(reader._buffer) <= 2048
    await _wait_for_backpressure(reader, timeout=0.1)
    transport.resume_reading.assert_not_called()

    await reader.read(512)
    transport.resume_reading.assert_called_once()
    with pytest.raises(AssertionError, match="backpressure-setup-failed:.*paused=False"):
        await _wait_for_backpressure(reader, timeout=0.01)


def _ffmpeg_pids() -> set[int]:
    pids = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = Path(f"/proc/{entry.name}/comm").read_text().strip()
        except OSError:
            continue
        if comm == "ffmpeg":
            pids.add(int(entry.name))
    return pids


def _live_group_pids(pgid: int) -> list[int]:
    """列出该进程组内仍活着的 pid；僵尸不计，它不占文件描述符、挂不住管道。"""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry.name}/stat").read_text()
        except OSError:
            continue
        # comm 里可能带空格和右括号，只能从最后一个 ")" 之后开始切
        fields = stat[stat.rindex(")") + 2:].split()
        if fields[0] != "Z" and int(fields[2]) == pgid:
            pids.append(int(entry.name))
    return sorted(pids)


def _kill_group(pgid: int, timeout: float = 5.0) -> list[int]:
    """SIGKILL 整个隔离子进程组；返回杀完仍存活的 pid。

    等的是内核把被 SIGKILL 的成员摘掉，不是等它自己正常退出。
    """
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return []
    deadline = time.monotonic() + timeout
    while True:
        leftover = _live_group_pids(pgid)
        if not leftover or time.monotonic() >= deadline:
            return leftover
        time.sleep(0.02)


def _isolated_child(kind: str, args: tuple, conn) -> None:
    os.setsid()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        result = loop.run_until_complete(_isolated_scenario(kind, args))
        conn.send(("ok", result))
    except BaseException as exc:
        try:
            conn.send(("err", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
        os._exit(1)
    os._exit(0)


def _run_isolated(kind: str, args: tuple, timeout: float = ISOLATED_TIMEOUT_SECONDS):
    """在独立进程组跑场景；子进程一停就回收整个组，通过路径也不留孤儿进程。

    孤儿会继承 pytest 的 stdout/stderr 管道写端，CI 里 `pytest | cat` 拿不到 EOF，
    步骤就在汇总行之后一直挂着。
    """
    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    before = _ffmpeg_pids()
    proc = ctx.Process(target=_isolated_child, args=(kind, args, child_conn))
    proc.start()
    child_conn.close()
    try:
        proc.join(timeout)
        if proc.is_alive():
            raise AssertionError(
                f"expected isolated {kind} to finish in {timeout:g}s, "
                f"actual hung pid={proc.pid} "
                f"leftover_ffmpeg={sorted(_ffmpeg_pids() - before)}"
            )
        if not parent_conn.poll(0.2):
            raise AssertionError(
                f"expected isolated {kind} result pipe, actual exitcode={proc.exitcode}"
            )
        status, payload = parent_conn.recv()
        if status != "ok":
            raise AssertionError(f"isolated {kind} failed: {payload}")
        return payload
    finally:
        leftover_group_pids = _kill_group(proc.pid)
        if leftover_group_pids:
            raise AssertionError(
                f"expected isolated {kind} to leave no live process, "
                f"actual pgid={proc.pid} leftover_group_pids={leftover_group_pids}"
            )


async def _isolated_scenario(kind: str, args: tuple):
    if kind == "cancel":
        return await _scenario_cancel(*args)
    if kind == "finish_cancel":
        return await _scenario_finish_cancel(*args)
    if kind == "ws":
        return await _scenario_ws(*args)
    raise AssertionError(f"unknown isolated kind {kind}")


async def _scenario_cancel(encoding: str, payload: bytes) -> None:
    decoder = AudioDecoder(encoding)
    await decoder.feed(b"")
    process = decoder.process
    feed_task = asyncio.create_task(decoder.feed(payload))
    started = time.monotonic()
    await _wait_for_backpressure(process.stdout)
    await decoder.cancel()
    elapsed = time.monotonic() - started
    if elapsed >= 2:
        raise AssertionError(f"expected cancel() in <2s, actual {elapsed:.3f}s")
    if process.returncode is None:
        raise AssertionError("expected ffmpeg reaped, actual returncode=None")
    if not process.stdout.at_eof() or not process.stderr.at_eof():
        raise AssertionError("expected stdout/stderr EOF after cancel")
    if not feed_task.done():
        feed_task.cancel()
        await asyncio.gather(feed_task, return_exceptions=True)


async def _scenario_finish_cancel(payload: bytes) -> None:
    decoder = AudioDecoder("flac")
    await decoder.feed(b"")
    process = decoder.process
    feed_task = asyncio.create_task(decoder.feed(payload))
    await _wait_for_backpressure(process.stdout)
    finish_task = asyncio.create_task(decoder.finish())
    await asyncio.sleep(0)
    finish_task.cancel()
    try:
        await finish_task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("expected CancelledError from finish(), actual returned")
    if process.returncode is None:
        raise AssertionError("expected ffmpeg reaped, actual returncode=None")
    if not feed_task.done():
        feed_task.cancel()
        await asyncio.gather(feed_task, return_exceptions=True)


def _compressed_frame(task_id: str, payload: bytes, encoding: str, *,
                      final: bool, samples_total: int) -> str:
    return AudioMessage(
        task_id=task_id, source="mic",
        data=base64.b64encode(payload).decode("ascii"), is_final=final,
        time_start=time.time(), seg_duration=5.0, seg_overlap=0.0,
        encoding=encoding, samples_total=samples_total if final else None,
    ).to_json()


def _tracking_decoder_class(real_decoder):
    class TrackingDecoder(real_decoder):
        instances = []

        def __init__(self, decoder_encoding):
            super().__init__(decoder_encoding)
            self.abort_started_at = None
            self.backpressure_error = None
            type(self).instances.append(self)

        async def pcm_chunks(self):
            async for pcm in super().pcm_chunks():
                if self.samples_emitted > 5 * 16000 and self.abort_started_at is None:
                    try:
                        await _wait_for_backpressure(self.process.stdout, timeout=10)
                    except AssertionError as exc:
                        self.backpressure_error = str(exc)
                        raise
                    # 只有在真实暂停后才交出越线块，触发服务端时长检查与中止。
                    self.abort_started_at = time.monotonic()
                yield pcm

    return TrackingDecoder


def _require_prepared_decoder(decoder_class):
    if not decoder_class.instances:
        raise AssertionError("backpressure-setup-failed: 未创建 TrackingDecoder")
    decoder = decoder_class.instances[-1]
    if decoder.backpressure_error is not None:
        raise AssertionError(decoder.backpressure_error)
    if decoder.abort_started_at is None:
        state = (
            _backpressure_state(decoder.process.stdout)
            if decoder.process is not None else "ffmpeg 未启动"
        )
        raise AssertionError(
            f"backpressure-setup-failed: 未在越线前观测到真实背压；"
            f"samples_emitted={decoder.samples_emitted} {state}"
        )
    return decoder


async def _run_ws_client(url, payload, encoding, samples_total, *, final_only, decoder_class):
    task_id = f"cw93-{encoding}-{uuid.uuid4()}"
    decoder_class.instances.clear()
    # 客户端自己的断链超时必须晚于 2s 握手断言，不能靠客户端先放弃来过关。
    async with websockets.connect(
        url, max_size=None, ping_interval=None, close_timeout=3
    ) as client:
        async def send_stream() -> None:
            if final_only:
                await client.send(_compressed_frame(
                    task_id, payload, encoding, final=True, samples_total=samples_total
                ))
                return
            chunk_size = 64 * 1024
            for offset in range(0, len(payload), chunk_size):
                await client.send(_compressed_frame(
                    task_id, payload[offset:offset + chunk_size], encoding,
                    final=False, samples_total=samples_total,
                ))
            await client.send(_compressed_frame(
                task_id, b"", encoding, final=True, samples_total=samples_total
            ))

        sender = asyncio.create_task(send_stream())
        try:
            try:
                messages, closed = await collect_terminal(client, task_id=task_id, timeout=15)
            except AssertionError:
                _require_prepared_decoder(decoder_class)
                raise
            terminal_received_at = time.monotonic()
            decoder = _require_prepared_decoder(decoder_class)
            assert not closed, f"终态到达前连接已关闭：{messages!r}"
            error = messages[-1]
            assert error.get("type") == "error" and error.get("code") == "audio_too_long", error
            abort_elapsed = terminal_received_at - decoder.abort_started_at
            assert abort_elapsed <= 5, f"中止至错误终态超过 5s：{abort_elapsed:.3f}s"

            try:
                with pytest.raises(websockets.ConnectionClosed) as close:
                    await asyncio.wait_for(client.recv(), timeout=2)
            except TimeoutError as exc:
                raise AssertionError("audio_too_long 后 2s 内未完成服务端关闭握手") from exc
            close_elapsed = time.monotonic() - terminal_received_at
            received = close.value.rcvd
            assert received is not None and received.code == 4000, close.value
            assert received.reason == "audio_too_long", close.value
            assert decoder.process.returncode is not None, "ffmpeg 未回收"
        finally:
            if not sender.done():
                sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
    return abort_elapsed, close_elapsed


async def _scenario_ws(encoding, payload, samples_total, final_only, rounds):
    decoder_class = _tracking_decoder_class(ws_recv_module.AudioDecoder)
    ws_recv_module.AudioDecoder = decoder_class
    ws_recv_module.Config.seg_cut_snap = False
    ws_recv_module.Config.upload_idle_seconds = 120.0
    os.environ["CW_MAX_TASK_SECONDS"] = "5"
    manager = multiprocessing.Manager()
    sockets_id = manager.list()
    calls = manager.list()
    observed = manager.list()
    queue_in = multiprocessing.Queue()
    queue_out = multiprocessing.Queue()
    worker = multiprocessing.Process(
        target=run_fake_worker,
        args=(queue_in, queue_out, sockets_id, {}, calls),
        daemon=True,
    )
    worker.start()
    app = SimpleNamespace(state=SimpleNamespace(
        queue_in=ObservedTaskQueue(queue_in, observed),
        queue_out=queue_out, sockets={}, sockets_id=sockets_id,
    ))
    server = await websockets.serve(
        functools.partial(ws_recv, app=app),
        "127.0.0.1", 0, max_size=None, ping_interval=None,
    )
    sender = asyncio.create_task(ws_send(app))
    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    elapsed = []
    try:
        for _ in range(rounds):
            elapsed.append(await _run_ws_client(
                url, payload, encoding, samples_total,
                final_only=final_only, decoder_class=decoder_class,
            ))
        return elapsed
    finally:
        server.close()
        worker.kill()
        worker.join(5)
        if not sender.done():
            sender.cancel()
        manager.shutdown()


@pytest.mark.parametrize("encoding", ["flac", "ogg_opus"])
def test_cancel_drains_backpressured_ffmpeg_pipes(long_compressed_audio, encoding):
    _, encoded = long_compressed_audio
    _run_isolated("cancel", (encoding, encoded[encoding]))


def test_external_finish_cancellation_propagates(long_compressed_audio):
    _, encoded = long_compressed_audio
    _run_isolated("finish_cancel", (encoded["flac"],))


@pytest.mark.asyncio
async def test_http_decoder_close_drains_backpressured_ffmpeg_pipes(
    tmp_path: Path, long_compressed_audio, caplog
):
    _, encoded = long_compressed_audio
    source = tmp_path / "long.flac"
    source.write_bytes(encoded["flac"])
    decoder = await FileSourceDecoder(source).start()
    chunks = decoder.pcm_chunks()
    process = decoder.process
    await anext(chunks)
    try:
        await _wait_for_backpressure(process.stdout)
        with caplog.at_level(logging.ERROR):
            await asyncio.wait_for(decoder.close(), timeout=2)
        assert process.returncode is not None
        assert process.stdout.at_eof()
        assert process.stderr.at_eof()
        assert not any("kill 后仍未退出" in record.getMessage() for record in caplog.records)
    finally:
        await chunks.aclose()
        if process.returncode is None:
            process.kill()
        await asyncio.gather(process.stdout.read(), process.stderr.read())
        await process.wait()


@pytest.mark.parametrize("encoding", ["flac", "ogg_opus"])
def test_ws_compressed_audio_too_long_is_delivered_with_backpressure(
    long_compressed_audio, encoding
):
    samples, encoded = long_compressed_audio
    rounds = 5
    elapsed = _run_isolated(
        "ws",
        (encoding, encoded[encoding], int(samples.size), False, rounds),
        rounds * ISOLATED_WS_ROUND_TIMEOUT_SECONDS,
    )
    assert len(elapsed) == rounds and all(abort <= 5 for abort, _ in elapsed), elapsed
    for round_number, (abort, close) in enumerate(elapsed, start=1):
        print(
            f"cw93_e2e_latency encoding={encoding} round={round_number} "
            f"elapsed_s={abort:.6f} close_s={close:.6f}",
            flush=True,
        )


@pytest.mark.parametrize("encoding", ["flac", "ogg_opus"])
def test_ws_final_frame_audio_too_long_observes_decoder_failure(
    long_compressed_audio, encoding
):
    samples, encoded = long_compressed_audio
    _run_isolated(
        "ws",
        (encoding, encoded[encoding], int(samples.size), True, 1),
        ISOLATED_WS_ROUND_TIMEOUT_SECONDS,
    )
