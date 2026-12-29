"""#76：SDK 从连接建立起就覆盖上传阶段的双向真实进展判据（card B）。

被测条件全部经真实 ``transcribe_file`` 入口与 SDK 真实产出的上传帧（假服务端只替代远端
服务端，SDK 内部不做替换）。本地假服务端刻意**不用** ``websockets.serve``：它的帧
组装器会把未读完整的帧无限缓冲进用户态，回环 socket 的真实背压根本到不了客户端
（见 docs/sessions/261006-issue-root-fixes/progress/sdk-progress-progress.md 探针 D），
因此这里用最小 raw-socket WebSocket 对端，读到哪一帧由测试自己控制。

矩阵（每条都走真实上传帧，task_id 取自服务端实际收到的帧）：
1. 发送阻塞 + 下行静默 → 上传尚未完成即在 idle 上失败，报阶段/已发帧/中间结果/距进展时间。
2. 持续成功发送但无回复 → 上传途中不得误报；上传完成后无结果仍按 idle 失败。
3. 发送阻塞但合法结果连续到达 → 超过单次 idle 也不误杀，解除背压后能拿到 final；
   未知 type 与非当前 task_id 的消息不得刷新 idle，必须在 idle 上暴露。
4. error 帧上传途中透传；连接提前关闭且无 error/final → connection_lost；
   任务异常不得被同轮 final 改判成功。
5. 显式 deadline_total 在连续有效结果下仍按用户要求终止；取消后无遗留任务。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import re
import shutil
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

# 只读导入服务端协议定义，让夹具发出去的 result 帧就是生产协议真实序列化的形状
# （含 time_start/time_submit/time_complete 等必填字段），而不是手搓一个子集。
from core.protocol import ErrorMessage, RecognitionMessage

from sdk.capswriter_asr import AsrError, Transcript, transcribe_file
from sdk.capswriter_asr import client as sdk_client

# 本文件要造真实 socket 背压，必须让 SDK 把真实音频转码成足量的线上字节，
# 因此依赖真 ffmpeg（与 tests/test_sdk_transcode_track.py 同一约定）：缺工具明确失败，
# 不静默 skip，否则 CI 会以「矩阵没跑」的形式假绿（issue #75）。
if shutil.which("ffmpeg") is None:
    pytest.fail(
        "测试环境缺少 ffmpeg：本文件用真实音频造真实上传帧与真实 socket 背压，"
        "缺 ffmpeg 必须失败而非 skip",
        pytrace=False,
    )

REPO_ROOT = Path(__file__).resolve().parents[1]

# 60 秒 s16le 帧 = 1 920 000 字节原始 + base64 后的 2 560 000 字节 wire。
# 10 帧 ≈ 19.2 MB，远超回环 socket 在「对端停止读取」时能吞下的量，上传必然被卡住。
AUDIO_SECONDS = 600
FRAME_SECONDS = 60
READ_WINDOW_BYTES = FRAME_SECONDS * 16000 * 2
LONG_AUDIO_BYTES = AUDIO_SECONDS * 16000 * 2
IDLE = 1.0


# --------------------------------------------------------------------------- #
# 最小 raw-socket WebSocket 对端：自己完成 /health 与 RFC6455 握手/帧解析。
# --------------------------------------------------------------------------- #

_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_HEALTH_BODY = json.dumps({"protocol_version": 2, "encodings": ["s16le"]}).encode()


def _encode_server_text(payload: str) -> bytes:
    data = payload.encode("utf-8")
    header = bytearray([0x81])
    if len(data) < 126:
        header.append(len(data))
    elif len(data) < 65536:
        header.append(126)
        header += len(data).to_bytes(2, "big")
    else:
        header.append(127)
        header += len(data).to_bytes(8, "big")
    return bytes(header) + data


def _unmask(data: bytes, mask: bytes) -> bytes:
    """整数异或整段去掩码：2.5 MB 帧不能用逐字节 Python 循环。"""
    repeats = -(-len(data) // 4)
    key = (mask * repeats)[: len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(len(data), "big")


class FakeRemote:
    """一次 WS 会话的观测与控制面板。"""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.task_id: str | None = None
        self.results_sent = 0
        self.noise_sent = 0
        self.final_sent = False
        self.error_sent: dict | None = None
        self.session_ended = False
        # 对端 socket 实际怎么结束的：eof（读到干净 EOF）/ reset（被 RST）/ None（还活着）
        self.peer_read_end: str | None = None
        # 读闸：清零后对端不再从 socket 取数据，内核接收窗口随即关闭，
        # 客户端 ws.send 会在真实背压下阻塞。
        self.audio_bytes = 0
        self.read_gate = asyncio.Event()
        self.read_gate.set()
        # 下行结果闸：关掉后 keep_sending_results 停止发帧，用于把「最后一刻进展」
        # 与 idle 触发时刻分开观察。
        self.progress_gate = asyncio.Event()
        self.progress_gate.set()

    @property
    def frames_read(self) -> int:
        return len(self.frames)


class FakeRemoteServer:
    """按测试脚本行事的本地假服务端。

    progress_kind:
        ``none``    —— 下行完全静默
        ``matched`` —— 持续发与当前 task_id 匹配的合法中间结果
        ``unknown`` —— 持续发协议未定义的 type
        ``foreign`` —— 持续发别的 task_id 的合法中间结果
    on_upload_complete:
        ``final`` / ``error`` / ``close`` / ``silent``
    """

    def __init__(
        self,
        *,
        read_interval: float = 0.0,
        progress_kind: str = "none",
        progress_interval: float = 0.4,
        on_upload_complete: str = "final",
        error_code: str = "decode_stalled",
        final_after_frames: int | None = None,
        hold_open_after_final: bool = False,
    ) -> None:
        self.read_interval = read_interval
        self.progress_kind = progress_kind
        self.progress_interval = progress_interval
        self.on_upload_complete = on_upload_complete
        self.error_code = error_code
        # None = 等 is_final 帧；给整数则在读到第 N 帧时就发 final 并停止读取。
        self.final_after_frames = final_after_frames
        self.hold_open_after_final = hold_open_after_final
        self.before_early_final = None
        self.remote = FakeRemote()
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._sessions: list[asyncio.Task] = []

    # -- 帧层 ------------------------------------------------------------- #

    async def _read_frame(self, reader: asyncio.StreamReader) -> dict | None:
        try:
            header = await reader.readexactly(2)
        except asyncio.IncompleteReadError:
            self.remote.peer_read_end = "eof"
            return None
        except ConnectionResetError:
            self.remote.peer_read_end = "reset"
            return None
        length = header[1] & 0x7F
        try:
            if length == 126:
                length = int.from_bytes(await reader.readexactly(2), "big")
            elif length == 127:
                length = int.from_bytes(await reader.readexactly(8), "big")
            mask = await reader.readexactly(4)
            payload = await reader.readexactly(length)
        except asyncio.IncompleteReadError:
            self.remote.peer_read_end = "eof"
            return None
        except ConnectionResetError:
            self.remote.peer_read_end = "reset"
            return None
        return json.loads(_unmask(payload, mask))

    def _progress_payload(self) -> str | None:
        remote = self.remote
        if self.progress_kind == "none":
            return None
        if self.progress_kind == "unknown":
            return json.dumps({"type": "heartbeat", "task_id": remote.task_id})
        task_id = remote.task_id if self.progress_kind == "matched" else "ffffffff-not-mine"
        return RecognitionMessage(
            task_id=task_id, is_final=False, duration=0.0,
            time_start=0.0, time_submit=0.0, time_complete=0.0, text="进度",
        ).to_json()

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        remote = self.remote

        async def keep_sending_results() -> None:
            while True:
                await remote.progress_gate.wait()
                await asyncio.sleep(self.progress_interval)
                payload = self._progress_payload()
                if payload is None or (remote.task_id is None and self.progress_kind != "unknown"):
                    continue
                writer.write(_encode_server_text(payload))
                await writer.drain()
                if self.progress_kind == "matched":
                    remote.results_sent += 1
                else:
                    remote.noise_sent += 1

        async def read_frames() -> None:
            next_window = READ_WINDOW_BYTES
            while True:
                # 读闸关闭后不再从 socket 取数据：内核接收窗口随即关闭，
                # 客户端 ws.send 在真实背压下阻塞。
                await remote.read_gate.wait()
                # Pace the first four windows, then drain freely so the server
                # can read the terminal frame before a post-upload idle timeout.
                if self.read_interval and next_window <= min(remote.audio_bytes, 4 * READ_WINDOW_BYTES):
                    await asyncio.sleep(self.read_interval)
                    next_window += READ_WINDOW_BYTES
                frame = await self._read_frame(reader)
                if frame is None:
                    return
                remote.frames.append(frame)
                remote.audio_bytes += len(base64.b64decode(frame["data"]))
                remote.task_id = frame["task_id"]
                if self.final_after_frames is not None and len(remote.frames) >= self.final_after_frames:
                    remote.read_gate.clear()
                    writer.transport.pause_reading()
                    if self.before_early_final is not None:
                        await self.before_early_final()
                    await self._finish(writer)
                    # Keep the connection open without reading after the final.
                    await remote.read_gate.wait()
                    return
                if not frame["is_final"]:
                    continue
                await self._finish(writer)
                if self.hold_open_after_final:
                    remote.read_gate.clear()
                    await remote.read_gate.wait()
                if self.on_upload_complete != "silent":
                    return
                # silent 形态：收完上传后仍保持连接，让客户端自己在 idle 上失败。

        sender = asyncio.create_task(keep_sending_results())
        try:
            await read_frames()
        finally:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender

    async def _finish(self, writer: asyncio.StreamWriter) -> None:
        remote = self.remote
        if self.on_upload_complete == "final":
            writer.write(_encode_server_text(RecognitionMessage(
                task_id=remote.task_id, is_final=True, duration=1.0,
                time_start=0.0, time_submit=0.0, time_complete=1.0,
                text="背压之后的结果。",
            ).to_json()))
            await writer.drain()
            remote.final_sent = True
        elif self.on_upload_complete == "error":
            error = ErrorMessage(
                task_id=remote.task_id, code=self.error_code,
                message=f"服务端拒绝：{self.error_code}", retryable=False,
            )
            remote.error_sent = json.loads(error.to_json())
            writer.write(_encode_server_text(error.to_json()))
            await writer.drain()
        elif self.on_upload_complete == "close":
            # 提前关闭且不发 error/final：客户端必须报 connection_lost。
            writer.transport.abort()

    # -- 连接层 ----------------------------------------------------------- #

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._sessions.append(asyncio.current_task())
        self._writers.append(writer)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            if head.startswith(b"GET /health"):
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(_HEALTH_BODY)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + _HEALTH_BODY
                )
                await writer.drain()
                return
            key = re.search(rb"Sec-WebSocket-Key:\s*(\S+)", head, re.I)
            accept = base64.b64encode(
                hashlib.sha1(key.group(1) + _WS_GUID).digest()
            ).decode()
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
            )
            await writer.drain()
            await self._session(reader, writer)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionResetError,
                asyncio.CancelledError):
            return
        finally:
            self.remote.session_ended = True
            with contextlib.suppress(Exception):
                writer.close()

    async def __aenter__(self) -> "FakeRemoteServer":
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_exc) -> None:
        # 先中止 WS 会话协程，再关监听：start_server 派生的任务不在 _server 里，
        # 不显式收尾会让 teardown 挂死（#85 同类形态）。
        for task in self._sessions:
            task.cancel()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        if self._sessions:
            await asyncio.gather(*self._sessions, return_exceptions=True)
        self._sessions.clear()
        self._writers.clear()

    @property
    def url(self) -> str:
        port = self._server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}"


@pytest.fixture
def long_s16le_audio(tmp_path) -> Path:
    """真实音频文件：s16le 不压缩，帧字节数与时长一一对应，便于核对帧数。"""
    path = tmp_path / "long.wav"
    samples = np.zeros(16000 * AUDIO_SECONDS, dtype=np.int16)
    sf.write(path, samples, 16000, subtype="PCM_16")
    return path


@pytest.fixture
def short_s16le_audio(tmp_path) -> Path:
    """1 秒真实音频：经真 ffmpeg 转码后恰好一帧（is_final）。"""
    path = tmp_path / "short.wav"
    sf.write(path, np.zeros(16000, dtype=np.int16), 16000, subtype="PCM_16")
    return path


def _parse_stall_counts(message: str) -> tuple[int, int | None, int]:
    """Read the sent count and the total, which is unknown before EOF."""
    frames = re.search(r"已发送 (\d+)/(\d+|未知) 帧", message)
    results = re.search(r"收到中间结果 (\d+) 条", message)
    assert frames and results, f"停滞消息缺少计数事实：{message}"
    total = None if frames.group(2) == "未知" else int(frames.group(2))
    return int(frames.group(1)), total, int(results.group(1))


def _pending_sdk_tasks() -> list[str]:
    pending = []
    for task in asyncio.all_tasks():
        qualname = getattr(task.get_coro(), "__qualname__", "")
        if (
            qualname == sdk_client._receive.__qualname__
            or qualname.startswith(("_transcribe_connected.", "transcribe_file.", "_operation."))
        ):
            if not task.done():
                pending.append(qualname)
    return pending


# --------------------------------------------------------------------------- #
# 1. 发送阻塞 + 下行静默：上传未完成即在 idle 上失败
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_blocked_upload_with_silent_server_fails_on_idle_before_upload_done(
    long_s16le_audio,
):
    """真实背压 + 完全静默：上传还没发完就得在 idle 上失败，而不是等总预算。"""
    async with FakeRemoteServer(progress_kind="none", on_upload_complete="silent") as server:
        remote = server.remote
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=90)
        )
        # 先让第一帧真的上传出去（拿到真实 task_id），随后对端停止读取。
        assert await _wait_for_frames(remote, 1, timeout=20), "服务端没有收到任何上传帧"
        remote.read_gate.clear()  # 真实背压：客户端卡在 ws.send
        started = time.monotonic()
        done, _ = await asyncio.wait({caller}, timeout=30)
        elapsed = time.monotonic() - started

        assert caller in done, "发送阻塞且下行静默时调用没有在有界时间内结束"
        error = caller.exception()
        leaked = _pending_sdk_tasks()

    assert isinstance(error, AsrError) and error.code == "timeout", error
    sent, total, results = _parse_stall_counts(error.message)
    assert total is None, f"流式上传在转码 EOF 前不应猜总帧数：{error.message}"
    assert sent > 0
    assert 0 < remote.audio_bytes < LONG_AUDIO_BYTES
    assert not remote.frames[-1]["is_final"]
    assert results == 0
    assert error.message.startswith("上传连续"), error.message
    assert "距最近进展" in error.message
    assert 0 < elapsed < IDLE + 3.0, f"应在 idle（{IDLE}s）附近失败，实际 {elapsed:.1f}s"
    assert leaked == [], f"失败后 SDK 内部任务未回收：{leaked}"


# --------------------------------------------------------------------------- #
# 2. 持续成功发送但无回复
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_successful_sends_keep_upload_alive_past_one_idle_window(long_s16le_audio):
    """上传耗时超过一个 idle 窗口，但每帧都真的发出去 → 上传途中不得误报无进展。"""
    read_interval = 0.35  # Pace each audio window rather than each variable-sized WS frame.
    async with FakeRemoteServer(
        read_interval=read_interval, progress_kind="none", on_upload_complete="silent"
    ) as server:
        remote = server.remote
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=90)
        )
        started = time.monotonic()
        async with asyncio.timeout(20):
            while remote.audio_bytes < READ_WINDOW_BYTES * 5:
                await asyncio.sleep(0.05)
        elapsed_mid_upload = time.monotonic() - started
        alive_mid_upload = not caller.done()
        bytes_mid_upload = remote.audio_bytes
        done, _ = await asyncio.wait({caller}, timeout=60)
        leaked = _pending_sdk_tasks()

    assert elapsed_mid_upload > IDLE, "上传观察点未跨过一个 idle 窗口"
    assert 0 < bytes_mid_upload < LONG_AUDIO_BYTES, "观察点必须落在上传途中"
    assert alive_mid_upload, "上传仍在推进时被误报为双向无进展"
    assert caller in done
    error = caller.exception()
    assert isinstance(error, AsrError) and error.code == "timeout", error
    sent, total, results = _parse_stall_counts(error.message)
    assert (sent, total, results) == (remote.frames_read, remote.frames_read, 0), error.message
    assert remote.audio_bytes == LONG_AUDIO_BYTES and remote.frames[-1]["is_final"]
    # 上传发完后不再有 send 刷新，上行一停就该按 idle 失败。
    assert error.message.startswith("等待结果连续"), error.message
    assert leaked == [], f"SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
async def test_idle_fires_after_upload_completes_without_any_result(short_s16le_audio):
    """上传完成且一条结果都没有：按 idle 失败，消息如实报「已发满」。"""
    async with FakeRemoteServer(progress_kind="none", on_upload_complete="silent") as server:
        remote = server.remote
        with pytest.raises(AsrError) as caught:
            await transcribe_file(short_s16le_audio, server.url, encoding="s16le",
                                  idle_timeout=IDLE, deadline_total=60)

    assert caught.value.code == "timeout"
    assert _parse_stall_counts(caught.value.message) == (remote.frames_read, remote.frames_read, 0)
    assert caught.value.message.startswith("等待结果连续"), caught.value.message
    assert remote.audio_bytes == 16000 * 2 and remote.frames[-1]["is_final"] is True


# --------------------------------------------------------------------------- #
# 3. 背压 + 持续合法结果 / 噪声不刷新 idle
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_backpressure_with_continuous_results_survives_and_finalizes(long_s16le_audio, monkeypatch):
    """正常背压：服务端停止读取但仍在回中间结果 → 超过一个 idle 也不误杀，松开后能 final。"""
    async with FakeRemoteServer(
        progress_kind="matched", progress_interval=0.15, on_upload_complete="final"
    ) as server:
        remote = server.remote
        observer = _CloseObserver()
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=120,
                            on_progress=lambda _r: None)
        )
        await _wait_for_frames(remote, 2, timeout=20)
        remote.read_gate.clear()  # 真实背压：客户端 ws.send 阻塞
        await asyncio.sleep(IDLE + 0.5)
        results_after_idle = remote.results_sent
        await asyncio.sleep(IDLE * 2)
        alive_under_backpressure = not caller.done()
        send_pending_under_backpressure = observer.send_pending
        results_under_backpressure = remote.results_sent
        bytes_under_backpressure = remote.audio_bytes
        remote.read_gate.set()  # 解除背压
        done, _ = await asyncio.wait({caller}, timeout=60)
        leaked = _pending_sdk_tasks()
        transcript = caller.result() if caller in done else None
        send_pending_after_completion = observer.send_pending

    assert alive_under_backpressure, "有持续合法中间结果时被背压误杀"
    assert send_pending_under_backpressure is True, "观察点没有真实未完成的 ws.send"
    assert results_after_idle >= 5, (
        f"跨过一个 idle 窗口前没有持续收到合法中间结果（{results_after_idle} 条）"
    )
    assert results_under_backpressure > results_after_idle, (
        f"跨过 idle 窗口后结果未继续到达（{results_after_idle} → {results_under_backpressure}）"
    )
    assert 0 < bytes_under_backpressure < LONG_AUDIO_BYTES, "观察点必须落在上传途中"
    assert caller in done, "解除背压后没有拿到最终结果"
    assert isinstance(transcript, Transcript) and transcript.text == "背压之后的结果。"
    assert transcript.task_id == remote.task_id
    assert remote.frames[-1]["is_final"] is True
    assert send_pending_after_completion is False, "真实 ws.send 完成后观察状态未清理"
    assert leaked == [], f"SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,noise_field", [("unknown", "noise_sent"), ("foreign", "noise_sent")])
async def test_messages_that_are_not_task_progress_do_not_refresh_idle(
    short_s16le_audio, kind, noise_field
):
    """未知 type 与陌生 task_id 持续到达：必须在 idle 上暴露，不得拖到总预算。"""
    async with FakeRemoteServer(
        progress_kind=kind, progress_interval=0.1, on_upload_complete="silent"
    ) as server:
        remote = server.remote
        started = time.monotonic()
        with pytest.raises(AsrError) as caught:
            await transcribe_file(short_s16le_audio, server.url, encoding="s16le",
                                  idle_timeout=IDLE, deadline_total=90)
        elapsed = time.monotonic() - started

    assert caught.value.code == "timeout", caught.value
    assert _parse_stall_counts(caught.value.message)[2] == 0, caught.value.message
    assert elapsed < IDLE + 3.0, f"应在 idle 上暴露，实际拖了 {elapsed:.1f}s（总预算是 90s）"
    assert getattr(remote, noise_field) >= 5, (
        f"噪声消息没有持续到达（{getattr(remote, noise_field)} 条），被测前提不成立"
    )


# --------------------------------------------------------------------------- #
# 4. 服务端错误帧与连接关闭
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["decode_stalled", "audio_too_long", "inference_failed"])
async def test_server_error_frame_during_upload_is_propagated(long_s16le_audio, code, monkeypatch):
    """上传 send 未完成时主动发真实 error 帧，按原 code 透传并回收任务。"""
    async with FakeRemoteServer(
        progress_kind="none", on_upload_complete="error", error_code=code
    ) as server:
        remote = server.remote
        observer = _CloseObserver()
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=60)
        )
        assert await _wait_for_frames(remote, 1, timeout=20), "服务端没有收到第一帧"
        remote.read_gate.clear()  # 后续读取停止，保留真实 socket 背压
        loop = asyncio.get_running_loop()
        send_deadline = loop.time() + 20
        while not observer.send_pending and loop.time() < send_deadline:
            await asyncio.sleep(0.01)
        send_pending_before_error = observer.send_pending
        bytes_before_error = remote.audio_bytes
        last_frame_final_before_error = remote.frames[-1]["is_final"]
        await server._finish(server._writers[-1])  # 生产 ErrorMessage 序列化并真实发出
        done, _ = await asyncio.wait({caller}, timeout=20)
        caller_finished = caller in done
        error = None
        if caller_finished:
            with pytest.raises(AsrError) as caught:
                caller.result()
            error = caught.value
        else:
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
        leaked = _pending_sdk_tasks()
        send_pending_after_error = observer.send_pending

    assert send_pending_before_error is True, "error 到达前真实 ws.send 尚未进入 pending"
    assert 0 < bytes_before_error < LONG_AUDIO_BYTES
    assert last_frame_final_before_error is False, "error 到达前最后读取帧已是 final"
    assert caller_finished, "服务端 error 后调用没有在有界时间内结束"
    assert isinstance(error, AsrError)
    assert error.code == code
    assert error.message == f"服务端拒绝：{code}"
    assert remote.error_sent == {
        "type": "error", "task_id": remote.task_id,
        "code": code, "message": f"服务端拒绝：{code}", "retryable": False,
    }
    assert remote.final_sent is False
    assert remote.session_ended is True, "error 收尾后假服务端会话仍存活"
    assert send_pending_after_error is False, "error 收尾后真实 ws.send 观察状态未清理"
    assert leaked == [], f"SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
async def test_connection_closed_without_error_frame_reports_connection_lost(
    long_s16le_audio,
):
    """连接提前关闭且没有 error/final：报 connection_lost，不静默成功。"""
    async with FakeRemoteServer(progress_kind="none", on_upload_complete="close") as server:
        remote = server.remote
        with pytest.raises(AsrError) as caught:
            await transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                                  idle_timeout=IDLE, deadline_total=60)

    assert caught.value.code == "connection_lost", caught.value
    assert remote.final_sent is False


@pytest.mark.asyncio
async def test_error_frame_wins_over_final_sent_in_the_same_tick(short_s16le_audio):
    """error 与合法 final 紧邻到达：任务异常不得被同轮结果改判成功。"""
    async with FakeRemoteServer(progress_kind="none", on_upload_complete="silent") as server:
        remote = server.remote
        caller = asyncio.create_task(
            transcribe_file(short_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=60)
        )
        async with asyncio.timeout(20):
            while not remote.frames or not remote.frames[-1]["is_final"]:
                await asyncio.sleep(0.01)
        # 连续写入 error 后紧跟 final：服务端一次 flush，SDK 可能在同一轮收到两条。
        writer = server._writers[-1]
        writer.write(_encode_server_text(json.dumps({
            "type": "error", "task_id": remote.task_id, "code": "decode_stalled",
            "message": "先到的是错误", "retryable": False,
        })))
        writer.write(_encode_server_text(json.dumps({
            "type": "result", "task_id": remote.task_id, "is_final": True,
            "text": "不该被采纳", "duration": 1.0,
        })))
        await writer.drain()
        done, _ = await asyncio.wait({caller}, timeout=30)

    assert caller in done
    with pytest.raises(AsrError) as caught:
        caller.result()
    assert caught.value.code == "decode_stalled"
    assert "不该被采纳" not in str(caught.value)


# --------------------------------------------------------------------------- #
# 5. 绝对墙钟预算与取消
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_explicit_deadline_total_still_wins_with_continuous_results(long_s16le_audio):
    """连续有效结果下，显式 deadline_total 仍按用户要求终止（它是绝对墙钟）。"""
    async with FakeRemoteServer(
        progress_kind="matched", progress_interval=0.2, on_upload_complete="silent"
    ) as server:
        remote = server.remote
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=2,
                            on_progress=lambda _r: None)
        )
        await _wait_for_frames(remote, 1, timeout=20)
        remote.read_gate.clear()
        started = time.monotonic()
        done, _ = await asyncio.wait({caller}, timeout=30)
        elapsed = time.monotonic() - started
        leaked = _pending_sdk_tasks()

    assert caller in done
    error = caller.exception()
    assert isinstance(error, AsrError) and error.code == "timeout", error
    assert "转录超过deadline_total" in error.message
    assert elapsed < 20, f"显式 deadline_total=2 未在有界时间内终止，实际 {elapsed:.1f}s"
    assert remote.results_sent >= 3, "被测前提不成立：期间没有持续有效结果"
    assert leaked == [], f"SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
async def test_cancellation_under_backpressure_reclaims_everything(long_s16le_audio, monkeypatch):
    """真实背压（上传协程正卡在 ws.send）下取消：CancelledError 上抛且不留内部任务。"""
    async with FakeRemoteServer(
        progress_kind="none", on_upload_complete="silent"
    ) as server:
        remote = server.remote
        observer = _CloseObserver()
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        caller = asyncio.create_task(
            transcribe_file(long_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=IDLE, deadline_total=90)
        )
        await _wait_for_frames(remote, 1, timeout=20)
        remote.read_gate.clear()
        loop = asyncio.get_running_loop()
        send_deadline = loop.time() + 20
        while not observer.send_pending and loop.time() < send_deadline:
            await asyncio.sleep(0.01)
        assert observer.send_pending is True, "取消前真实 ws.send 尚未进入 pending"
        pending_before_cancel = _pending_sdk_tasks()
        caller.cancel()
        done, _ = await asyncio.wait({caller}, timeout=20)
        leaked = _pending_sdk_tasks()

    assert caller in done and caller.cancelled(), "调用方取消没有传播为 CancelledError"
    assert sdk_client._receive.__qualname__ in pending_before_cancel, pending_before_cancel
    assert leaked == [], f"取消后 SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
async def test_matching_results_refresh_the_diagnostic_last_progress(short_s16le_audio):
    """连续匹配结果停止后：idle 与诊断消息读同一个 last_at，两者都约等于 1 秒。

    旧实现里 last_at 只由上传侧写，_receive 只发令牌不刷新，于是结果明明一秒前刚到，
    消息却把整段持续结果的时间算进「距最近进展」（首审 P2-2 的实测：报 2 秒）。
    """
    idle = 1.0
    async with FakeRemoteServer(
        progress_kind="matched", progress_interval=0.1, on_upload_complete="silent"
    ) as server:
        remote = server.remote
        remote.progress_gate.clear()
        caller = asyncio.create_task(
            transcribe_file(short_s16le_audio, server.url, encoding="s16le",
                            idle_timeout=idle, deadline_total=60,
                            on_progress=lambda _r: None)
        )
        assert await _wait_for_frames(remote, 1, timeout=20)
        remote.progress_gate.set()
        await asyncio.sleep(idle * 1.5)  # 先让匹配结果流一段时间
        flowing = remote.results_sent
        remote.progress_gate.clear()  # 停发；最后一刻进展就在这一刻
        stopped_at = time.monotonic()
        done, _ = await asyncio.wait({caller}, timeout=30)
        elapsed = time.monotonic() - stopped_at

    assert flowing >= 5, f"被测前提不成立：没有持续到达的匹配结果（{flowing} 条）"
    assert caller in done
    error = caller.exception()
    assert isinstance(error, AsrError) and error.code == "timeout", error
    # 真正过了 idle 这么久才失败（不是「一停就死」，也不是拖到总预算）。
    assert idle * 0.6 < elapsed < idle * 2.5, f"停发后 {elapsed:.2f}s 才失败，应约等于 idle"
    results = _parse_stall_counts(error.message)[2]
    assert results >= 5, f"被测前提不成立：中途结果计数只有 {results} 条"
    gap = re.search(r"距最近进展 (\d+) 秒", error.message)
    assert gap, error.message
    # 诊断口径与 idle 口径必须是同一个事实：都约等于一个 idle 窗口。
    assert int(gap.group(1)) <= 1, (
        f"「距最近进展」把停发前持续结果的时间算进去了：{error.message}"
    )


@pytest.mark.asyncio
async def test_early_final_is_rejected_during_real_backpressure(long_s16le_audio, monkeypatch):
    async with FakeRemoteServer(final_after_frames=3) as server:
        observer = _CloseObserver()
        server.before_early_final = observer.wait_for_backpressure
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        with pytest.raises(AsrError, match="发送音频末帧前") as caught:
            await transcribe_file(long_s16le_audio, server.url, encoding="s16le", deadline_total=20)
    assert caught.value.code == "bad_request"
    assert server.remote.frames_read == 3 and not server.remote.frames[-1]["is_final"]
    assert server.remote.final_sent and observer.ws.transport.is_closing()
    assert _pending_sdk_tasks() == []


@pytest.mark.asyncio
async def test_deadline_during_graceful_close_aborts_the_connection(
    short_s16le_audio, monkeypatch
):
    """A valid final followed by a stalled close handshake must still be bounded."""
    async with FakeRemoteServer(hold_open_after_final=True) as server:
        remote = server.remote
        observer = _CloseObserver()
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        started = time.monotonic()
        with pytest.raises(AsrError) as caught:
            await transcribe_file(short_s16le_audio, server.url, encoding="s16le",
                                  idle_timeout=30, deadline_total=2)
        elapsed = time.monotonic() - started
        leaked = _pending_sdk_tasks()

    assert remote.final_sent is True, "被测前提不成立：final 没真实到达客户端"
    assert remote.frames[-1]["is_final"] and remote.audio_bytes == 16000 * 2
    assert caught.value.code == "timeout"
    assert "转录超过deadline_total" in caught.value.message
    # 优雅 close 确实被截止打断了（而不是提前 close 完事）：
    assert observer.exit_started is True and observer.exit_cancelled is True, observer.__dict__
    # 关键断言：打断之后连接确实被中止回收，而不是停在 CLOSING 让对端会话继续存活。
    # 读时点必须在 SDK 整个收尾之后 —— 中止发生在 __aexit__ 被取消之后的 finally 里。
    assert observer.ws.transport.is_closing() is True, (
        "优雅 close 被截止打断后 transport 未被中止，仍停在 CLOSING（首审 P2-1）"
    )
    assert elapsed < 20, f"显式 deadline_total=2 未在有界时间内终止，实际 {elapsed:.1f}s"
    assert leaked == [], f"SDK 内部任务未回收：{leaked}"


@pytest.mark.asyncio
async def test_cancel_at_real_cleanup_gather_aborts_after_final(
    short_s16le_audio, monkeypatch
):
    """真实 cleanup gather 等待子任务回收时被取消，也必须先中止 transport。"""
    async with FakeRemoteServer(hold_open_after_final=True) as server:
        remote = server.remote
        observer = _CloseObserver()
        monkeypatch.setattr(sdk_client.websockets, "connect", observer.connect)
        original_gather = sdk_client.asyncio.gather
        operation = None
        cleanup_gather_called = False
        cancel_scheduled = False

        def observe_gather(*aws, **kwargs):
            nonlocal cleanup_gather_called, cancel_scheduled
            has_idle_watch = any(
                isinstance(task, asyncio.Task)
                and getattr(task.get_coro(), "__qualname__", "")
                == "_transcribe_connected.<locals>.idle_watch"
                for task in aws
            )
            gathered = original_gather(*aws, **kwargs)
            if has_idle_watch and not cancel_scheduled:
                cleanup_gather_called = True
                cancel_scheduled = True
                # 人工控制的是原 operation 在真实 gather await 点被取消，
                # 不是替换 gather 或人为延迟任一子任务。
                asyncio.get_running_loop().call_soon(operation.cancel)
            return gathered

        monkeypatch.setattr(sdk_client.asyncio, "gather", observe_gather)
        operation = asyncio.create_task(
            transcribe_file(
                short_s16le_audio, server.url, encoding="s16le",
                idle_timeout=30, deadline_total=90,
            )
        )
        started = time.monotonic()
        try:
            done, _ = await asyncio.wait({operation}, timeout=20)
            finished = operation in done
        finally:
            remote.read_gate.set()
            if not operation.done():
                operation.cancel()
            await original_gather(operation, return_exceptions=True)
        elapsed = time.monotonic() - started
        leaked = _pending_sdk_tasks()

    assert finished, "真实 cleanup gather 被取消后调用没有在有界时间内结束"
    assert operation.cancelled(), "cleanup gather 处的取消没有传播到原 operation"
    assert cleanup_gather_called, "没有命中包含真实 idle_watch 的 cleanup gather"
    assert remote.final_sent is True, "被测前提不成立：final 没真实到达客户端"
    assert remote.frames[-1]["is_final"] and remote.audio_bytes == 16000 * 2
    assert observer.send_pending_seen is True, "没有观察到真实 ws.send 调用"
    assert observer.ws.transport.is_closing() is True, "取消收尾后 transport 未中止"
    assert elapsed < 20, f"取消收尾未有界结束，实际 {elapsed:.1f}s"
    assert leaked == [], f"取消后 SDK 内部任务未回收：{leaked}"


class _CloseObserver:
    """只观测不动手：记录真实 send 与 __aexit__ 的收尾状态。"""

    def __init__(self) -> None:
        self.exit_started = None
        self.exit_cancelled = None
        self.send_pending = False
        self.send_pending_seen = False
        self.ws = None
        self._cm = None
        self._ws = None
        # 必须在 monkeypatch 之前抓住真 connect，否则会自我包装。
        self._original = sdk_client.websockets.connect

    async def wait_for_backpressure(self):
        async with asyncio.timeout(10):
            previous = 0
            while True:
                size = self.ws.transport.get_write_buffer_size() if self.send_pending and self.ws.paused else 0
                # A transient pause while the kernel still accepts bytes does not
                # exercise close on a genuinely blocked write buffer.
                if size and size == previous:
                    return
                previous = size
                await asyncio.sleep(0.1)

    def connect(self, url, **kwargs):
        original = self._original
        outer = self

        class _Wrapped:
            async def __aenter__(self_):
                outer._cm = original(url, **kwargs)
                outer._ws = await outer._cm.__aenter__()
                outer.ws = outer._ws
                return self_

            async def __aexit__(self_, *exc):
                outer.exit_started = True
                try:
                    result = await outer._cm.__aexit__(*exc)
                except asyncio.CancelledError:
                    outer.exit_cancelled = True
                    raise
                return result

            async def send(self_, message):
                outer.send_pending_seen = True
                outer.send_pending = True
                try:
                    return await outer._ws.send(message)
                finally:
                    outer.send_pending = False

            async def recv(self_):
                return await outer._ws.recv()

            @property
            def transport(self_):
                return outer._ws.transport

        connect = _Wrapped()
        connect.__signature__ = inspect.signature(original)
        return connect


async def _wait_for_frames(remote: FakeRemote, count: int, *, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while remote.frames_read < count and loop.time() < deadline:
        await asyncio.sleep(0.05)
    return remote.frames_read >= count


@pytest.mark.asyncio
async def test_scenario_constants_match_the_real_frame_layout(long_s16le_audio):
    """Verify the actual frame layout of the backpressure fixture."""
    sizes = []

    async def collect(chunk):
        sizes.append(len(chunk))

    final, samples = await sdk_client._stream_audio(long_s16le_audio, "s16le", collect)
    sizes.append(len(final))
    assert sum(sizes) == LONG_AUDIO_BYTES
    assert all(size % 2 == 0 and size <= READ_WINDOW_BYTES for size in sizes)
    assert samples == 16000 * AUDIO_SECONDS
    assert len(sizes) >= 6, "帧数太少，回环 socket 可能把整份负载吞下，背压前提不成立"
    assert inspect.iscoroutinefunction(transcribe_file)
