"""CapsWriter ASR 协议 v2 文件客户端。"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets


class AsrError(Exception):
    """服务端或 SDK 可识别的转录失败。"""

    def __init__(
        self,
        code: str,
        message: str,
        retryable: bool = False,
        *,
        recovery_path=None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.recovery_path = recovery_path


@dataclass
class Transcript:
    text: str
    tokens: list[str]
    timestamps: list[float]
    duration: float
    raw: dict
    task_id: str | None = None
    is_final: bool = True
    time_start: float | None = None
    time_submit: float | None = None
    time_complete: float | None = None
    text_accu: str | None = None


_CHUNK_BYTES = 256 * 1024
_RAW_SAMPLE_RATE = 16000

# 服务端协议错误码；本地 timeout/connection_lost 等 SDK 异常不在此集合内。
PROTOCOL_ERROR_CODES = frozenset({
    "bad_request",
    "unsupported_encoding",
    "decode_failed",
    "decode_stalled",
    "task_conflict",
    "audio_too_long",
    "inference_failed",
    "inference_timeout",
    "overloaded",
    "slow_consumer",
    "no_backend",
    "internal",
})
_RAW_FRAME_SECONDS = 60


class _FFmpegProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    def __init__(self, loop):
        super().__init__(limit=64 * 1024, loop=loop)
        self.exited = loop.create_future()

    def process_exited(self):
        super().process_exited()
        # Process.wait() can wait for a paused stdout pipe even after the child exits.
        self.exited.set_result(None)


async def _stream_audio(
    path: Path,
    encoding: str,
    send_chunk: Callable[[bytes], Awaitable[None]],
) -> tuple[bytes, int]:
    """Send available chunks with backpressure, returning the last frame and sample count."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise AsrError("decode_failed", "找不到 ffmpeg")
    compressed = encoding in {"flac", "ogg_opus"}
    pcm_format = {"flac": "s24le", "ogg_opus": "s16le"}.get(encoding, encoding)
    if pcm_format not in {"f32le", "s24le", "s16le"}:
        raise AsrError("unsupported_encoding", f"SDK 不支持编码 {encoding}")
    sample_bytes = {"f32le": 4, "s24le": 3, "s16le": 2}[pcm_format]
    pcm_options = ["-ar", str(_RAW_SAMPLE_RATE), "-ac", "1"]
    loop = asyncio.get_running_loop()
    children = []
    workers = []

    async def check_exit(transport, protocol) -> None:
        tail = bytearray()
        while data := await protocol.stderr.read(4096):
            tail.extend(data)
            del tail[:-4096]
        await asyncio.shield(protocol.exited)
        if code := transport.get_returncode():
            detail = tail.decode("utf-8", errors="replace").strip()
            raise AsrError("decode_failed", detail or f"ffmpeg 退出码 {code}")

    async def start(*args: str, with_stdin: bool = False) -> _FFmpegProtocol:
        async def spawn():
            transport, protocol = await loop.subprocess_exec(
                lambda: _FFmpegProtocol(loop),
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                *args, "pipe:1",
                stdin=asyncio.subprocess.PIPE if with_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            children.append((transport, protocol))
            workers.append(asyncio.create_task(check_exit(transport, protocol)))
            return protocol

        # Cancellation during startup must not lose ownership of the new child.
        spawning = asyncio.create_task(spawn())
        try:
            return await asyncio.shield(spawning)
        except asyncio.CancelledError:
            await asyncio.gather(spawning, return_exceptions=True)
            raise

    def count_samples(byte_count: int) -> int:
        samples, remainder = divmod(byte_count, sample_bytes)
        if remainder:
            raise AsrError("decode_failed", f"ffmpeg 输出的 {pcm_format} 数据未按样本对齐")
        return samples

    async def feed_encoder(pcm, stdin) -> int:
        byte_count = 0
        while chunk := await pcm.read(_CHUNK_BYTES):
            byte_count += len(chunk)
            stdin.write(chunk)
            await stdin.drain()
        samples = count_samples(byte_count)
        if encoding == "ogg_opus":
            if not samples:
                raise AsrError("decode_failed", "没有可编码的 Opus 音频样本")
            # A full Opus packet avoids losing samples on the server's 48 → 16 kHz
            # resampler flush when the input is shorter than the resampler delay.
            if samples < 64:
                stdin.write(b"\0" * (sample_bytes * (320 - samples)))
                samples = 320
        stdin.close()
        await stdin.wait_closed()
        return samples

    async def read_frames(stdout) -> tuple[bytes, int]:
        frame_bytes = _CHUNK_BYTES if compressed else (
            _RAW_SAMPLE_RATE * _RAW_FRAME_SECONDS * sample_bytes
        )
        byte_count = 0
        remainder = b""
        while data := await stdout.read(frame_bytes - len(remainder)):
            byte_count += len(data)
            chunk = remainder + data
            split = len(chunk) if compressed else len(chunk) // sample_bytes * sample_bytes
            remainder = chunk[split:]
            # Send immediately unless EOF is already known. Otherwise the final
            # marker may carry no audio; PCM frames still contain whole samples.
            if stdout.at_eof():
                return chunk[:split], byte_count
            if split:
                await send_chunk(chunk[:split])
        return b"", byte_count

    try:
        decoder = await start("-i", str(path), "-map", "0:a:0", *pcm_options, "-f", pcm_format)
        output = decoder.stdout
        if compressed:
            codec = (
                ["-c:a", "libopus", "-b:a", "32k", "-f", "ogg"]
                if encoding == "ogg_opus" else ["-f", "flac"]
            )
            encoder = await start(
                "-f", pcm_format, *pcm_options, "-i", "pipe:0", *codec, with_stdin=True
            )
            feed = asyncio.create_task(feed_encoder(decoder.stdout, encoder.stdin))
            workers.append(feed)
            output = encoder.stdout
        frames = asyncio.create_task(read_frames(output))
        workers.append(frames)
        done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_EXCEPTION)
        for worker in workers:
            if worker in done:
                worker.result()
        tail, byte_count = frames.result()
        return tail, feed.result() if compressed else count_samples(byte_count)
    except OSError as exc:
        raise AsrError("decode_failed", f"ffmpeg 音频管道失败: {exc}") from exc
    finally:
        # Closing the transports kills any live child and releases paused pipes.
        for transport, _ in children:
            transport.close()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await asyncio.gather(*(protocol.exited for _, protocol in children))


def _health_url(url: str) -> str:
    parts = urlsplit(url)
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme)
    if scheme is None:
        raise AsrError("connection_lost", f"不支持的服务端 URL 协议: {parts.scheme}")
    path = parts.path.rstrip("/") + "/health"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


async def _get_health(url: str) -> tuple[int, bytes]:
    """异步读取 /health：可取消，不在默认执行器留阻塞线程（issue #137）。

    follow_redirects=True 对齐 base 的 urllib 默认行为：反代把 /health 重定向到
    实际端点时取最终响应做校验，不把首跳 3xx 误判为 server_too_old。
    """
    async with httpx.AsyncClient(
        timeout=10.0, follow_redirects=True, trust_env=False
    ) as client:
        response = await client.get(url)
    return response.status_code, response.content


async def _check_server(url: str, encoding: str, model: str | None = None) -> None:
    try:
        status, body = await _get_health(_health_url(url))
    except httpx.TimeoutException as exc:
        raise AsrError("timeout", "读取服务端 /health 超时") from exc
    except httpx.HTTPError as exc:
        raise AsrError("connection_lost", f"无法读取服务端 /health: {exc}") from exc
    if status in {502, 503, 504}:
        raise AsrError(
            "connection_lost",
            f"服务端 /health 暂时不可用，返回 HTTP {status}",
            retryable=True,
        )
    if status != 200:
        raise AsrError("server_too_old", f"服务端 /health 返回 HTTP {status}，需要协议 v2")
    try:
        health = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AsrError("server_too_old", "服务端 /health 不是有效 JSON") from exc
    version = health.get("protocol_version") if isinstance(health, dict) else None
    if isinstance(version, bool) or not isinstance(version, int) or version < 2:
        raise AsrError("server_too_old", "服务端协议版本低于 v2")
    encodings = health.get("encodings", [])
    if not isinstance(encodings, list) or encoding not in encodings:
        raise AsrError("unsupported_encoding", f"服务端不支持编码 {encoding}")
    if model is not None and health.get("role") == "server" and health.get("model") != model:
        raise AsrError("bad_request", f"请求模型 {model!r} 与服务端模型 {health.get('model')!r} 不符")


def _audio_frame(
    data: bytes,
    *,
    task_id: str,
    time_start: float,
    samples_total: int | None,
    encoding: str,
    seg_duration: float,
    seg_overlap: float,
    language: str | None,
    context: str | None,
    model: str | None,
) -> str:
    frame = {
        "task_id": task_id,
        "source": "file",
        "data": base64.b64encode(data).decode("ascii"),
        "is_final": samples_total is not None,
        "time_start": time_start,
        "seg_duration": seg_duration,
        "seg_overlap": seg_overlap,
        "encoding": encoding,
    }
    if samples_total is not None:
        frame["samples_total"] = samples_total
    if language is not None:
        frame["language"] = language
    if context is not None:
        frame["context"] = context
    if model is not None:
        frame["model"] = model
    return json.dumps(frame, ensure_ascii=False)


def _transcript(result: dict) -> Transcript:
    return Transcript(
        text=result["text"],
        tokens=result.get("tokens", []),
        timestamps=result.get("timestamps", []),
        duration=float(result.get("duration", 0.0)),
        raw=result,
        task_id=result.get("task_id"),
        is_final=result.get("is_final", True),
        time_start=result.get("time_start"),
        time_submit=result.get("time_submit"),
        time_complete=result.get("time_complete"),
        text_accu=result.get("text_accu"),
    )


async def _receive(
    ws,
    *,
    task_id: str,
    on_progress,
    idle_messages: asyncio.Queue,
    mark_progress: Callable[..., None],
) -> Transcript:
    while True:
        try:
            message = await ws.recv()
        except (OSError, websockets.exceptions.WebSocketException) as exc:
            raise AsrError("connection_lost", f"服务端关闭连接且未发送错误帧: {exc}") from exc
        result = json.loads(message)
        kind = result.get("type")
        # 协议只定义了 result / error 两种服务端消息（core/protocol.py），且两者都必带
        # task_id。未知 type 与陌生 task_id 一律忽略，且**不**刷新 idle：否则只发垃圾帧的
        # 服务端能把停滞一路藏到绝对墙钟总预算才暴露，而不是在 idle 上暴露。
        if kind not in {"result", "error"} or result.get("task_id") != task_id:
            continue
        # 匹配消息本身就是进展：idle 计时与诊断快照读同一个 last_at，不另建镜像状态。
        mark_progress(is_result=kind == "result" and not result.get("is_final", False))
        if kind == "error":
            raise AsrError(
                result["code"],
                result.get("message", "服务端转录失败"),
                result.get("retryable", False),
            )
        if result.get("is_final", False):
            return _transcript(result)
        if on_progress is not None:
            on_progress(result)


async def _transcribe_connected(
    url: str,
    path: Path,
    *,
    encoding: str,
    set_deadline: Callable[[float | None], None],
    language: str | None,
    context: str | None,
    model: str | None,
    seg_duration: float,
    seg_overlap: float,
    idle_timeout: float,
    on_progress: Callable[[dict], object] | None,
) -> Transcript:
    connect_options = {"ping_interval": None, "max_size": None, "max_queue": None}
    if "proxy" in inspect.signature(websockets.connect).parameters:
        connect_options["proxy"] = None
    task_id = str(uuid.uuid4())
    time_start = time.time()
    idle_messages: asyncio.Queue = asyncio.Queue(maxsize=1)
    # 进展快照：只放 SDK 自己掌握的事实（阶段/已发帧/中间结果条数/最近进展时刻）。
    # 超时消息按这些事实措辞，不据此推断网络状况或服务端责任。
    # 生产者：upload 每成功发出一帧、_receive 每收到一条匹配本任务的已知消息，都经
    # mark_progress 写入；消费者：idle_watch 读令牌计时，stall_error 读这些字段出文案。
    progress = {
        "stage": "上传",
        "frames_sent": 0,
        "frames_total": None,
        "results": 0,
        "last_at": time.monotonic(),
    }

    def mark_progress(*, is_result: bool = False) -> None:
        """记一次真实进展：刷新最近进展时刻并唤醒 idle 监视。"""
        progress["last_at"] = time.monotonic()
        if is_result:
            progress["results"] += 1
        if not idle_messages.full():
            idle_messages.put_nowait(None)

    def stall_error() -> AsrError:
        total = progress['frames_total']
        frame_count = f"{progress['frames_sent']}/{total if total is not None else '未知'}"
        return AsrError(
            "timeout",
            f"{progress['stage']}连续 {idle_timeout:.0f} 秒没有进展："
            f"已发送 {frame_count} 帧，"
            f"收到中间结果 {progress['results']} 条，"
            f"距最近进展 {time.monotonic() - progress['last_at']:.0f} 秒",
        )

    # 不用 `async with`：异常路径上对端可能已经停止读取（正常背压或挂死），而
    # websockets 的 close() 会先 send_data()+drain()，drain() 等的是一个永远不来的
    # TCP 写窗口 —— 证据见 docs/sessions/261006-issue-root-fixes/progress/
    # sdk-progress-progress.md 探针 E：那一次 idle 失败就卡死在这里，调用永不返回。
    # 所以自己接管进入/退出：成功路径仍走优雅关闭，异常/取消路径直接中止传输。
    # Only a final result accompanied by a successful upload permits graceful close.
    completed = False
    connection = websockets.connect(url, **connect_options)
    ws = await connection.__aenter__()
    try:
        async def send(chunk: bytes, samples_total: int | None = None) -> None:
            frame = _audio_frame(
                chunk,
                task_id=task_id,
                time_start=time_start,
                samples_total=samples_total,
                encoding=encoding,
                seg_duration=seg_duration,
                seg_overlap=seg_overlap,
                language=language,
                context=context,
                model=model,
            )
            # The idle watchdog, not an individual send, adjudicates backpressure.
            try:
                await ws.send(frame)
            except OSError as exc:
                raise AsrError("connection_lost", f"无法发送音频帧: {exc}") from exc
            progress["frames_sent"] += 1
            mark_progress()

        async def send_chunk(chunk: bytes) -> None:
            if progress["frames_sent"] == 0:
                set_deadline(None)
            await send(chunk)

        async def upload() -> None:
            tail, samples_total = await _stream_audio(path, encoding, send_chunk)
            progress["frames_total"] = progress["frames_sent"] + 1
            set_deadline(samples_total / _RAW_SAMPLE_RATE)
            await send(tail, samples_total)
            progress["stage"] = "等待结果"

        async def idle_watch() -> None:
            # 从连接建立就监视，覆盖上传阶段：上传中同样可能双向静默。
            while True:
                # 用 asyncio.wait 而不是 asyncio.wait_for：后者在 Python ≤3.11 上会在
                # 「令牌到达与 task.cancel() 落在同一 tick」时吞掉取消
                # （asyncio/tasks.py：except CancelledError: if fut.done(): return fut.result()），
                # 于是本协程吞掉这一轮取消后又进入下一轮全新等待，而那次取消已被消费，
                # 永远等不到新的取消 —— finally 里的 gather 便永久挂起（issue #65）。
                # asyncio.wait 的内部 _wait 没有这个分支，取消一定向上抛。
                getter = asyncio.ensure_future(idle_messages.get())
                try:
                    done, _ = await asyncio.wait({getter}, timeout=idle_timeout)
                    if not done:
                        raise stall_error()
                finally:
                    # 实测：只 cancel 不 await 在本代码结构下也不会留下可观测的 pending
                    # getter（外层 finally 的 gather 会把事件循环驱动到它收尾），因此不额外
                    # 加一次 await；证据见 docs/sessions/261004-sdk65/root-cause.md 第 4 节。
                    getter.cancel()

        upload_task = asyncio.create_task(upload())
        receive_task = asyncio.create_task(
            _receive(
                ws,
                task_id=task_id,
                on_progress=on_progress,
                idle_messages=idle_messages,
                mark_progress=mark_progress,
            )
        )
        idle_task = asyncio.create_task(idle_watch())
        # ordered 决定多个任务同时完成时的上抛顺序；tasks 只交给 asyncio.wait。
        ordered = (upload_task, receive_task, idle_task)
        tasks = set(ordered)
        try:
            while True:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                # 同时完成时的裁决：任一已完成的子任务带异常，就先按 upload → receive → idle
                # 的固定顺序上抛。上传失败/idle 超时不能因为同轮收到了 final 就被改判成成功；
                # set 的遍历顺序不定，用 ordered 消掉这个不确定性。
                for task in ordered:
                    if task not in done:
                        continue
                    if task.cancelled():
                        raise asyncio.CancelledError
                    error = task.exception()
                    if error is not None:
                        raise error
                if receive_task in done and progress["frames_total"] is None:
                    raise AsrError("bad_request", "服务端在 SDK 发送音频末帧前返回最终结果")
                tasks.difference_update(done)
                # A valid peer may reply while the final send is still draining.
                # Never report success until that send has finished successfully.
                if upload_task not in tasks and receive_task not in tasks:
                    result = receive_task.result()
                    break
        finally:
            for task in tasks:
                task.cancel()
            cleanup = asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        completed = True
        return result
    finally:
        # 中止传输覆盖整个连接生命周期，不只是连接主体：
        # · 异常/停滞/取消（completed 为假）先中止，否则 close() 会卡在 drain 上等一个
        #   永远不来的写窗口（progress 存档探针 E）。
        # · 成功路径的优雅 close 若被绝对截止或取消打断（首审 P2-1：final 已真实收到、
        #   close 已开始，但 transport 仍停在 CLOSING、对端会话仍存活），收尾再补一次中止，
        #   保证连接一定被回收。abort 对已关闭的传输是空操作，不是第二次 close。
        if not completed:
            ws.transport.abort()
        try:
            await connection.__aexit__(None, None, None)
        finally:
            ws.transport.abort()


def _auto_budget(duration: float) -> float:
    """远端转录阶段的自动预算（秒）。

    这是 **watchdog**（挂死检测），不是识别时限 SLA：它唯一的职责是在服务端不再推进
    时把调用救回来，正常识别远快于它，所以必须按实测耗时留足余量。93 秒音频的一次
    真实识别约需 306 秒（~3.3× 实时因子），旧公式 ``max(120, 时长 + 60)`` 给到的
    153 秒会在识别仍在跑时就误杀（issue #69），故改为时长 4 倍 + 120 秒。

    ``+ 120`` 同时覆盖了旧公式 ``max(120, …)`` 的下限语义：时长为 0 或短音频时
    仍不低于 120 秒，无需双分支。
    """
    return duration * 4 + 120


async def _operation(
    path: Path,
    url: str,
    *,
    encoding: str,
    language: str | None,
    context: str | None,
    model: str | None,
    seg_duration: float,
    seg_overlap: float,
    idle_timeout: float,
    on_progress: Callable[[dict], object] | None,
    set_deadline,
) -> Transcript:
    if not path.is_file():
        raise AsrError("decode_failed", f"音频文件不存在: {path}")
    await _check_server(url, encoding, model)
    try:
        return await _transcribe_connected(
            url,
            path,
            encoding=encoding,
            set_deadline=set_deadline,
            language=language,
            context=context,
            model=model,
            seg_duration=seg_duration,
            seg_overlap=seg_overlap,
            idle_timeout=idle_timeout,
            on_progress=on_progress,
        )
    except (OSError, websockets.exceptions.WebSocketException) as exc:
        raise AsrError("connection_lost", f"无法连接服务端 WebSocket: {exc}") from exc


async def transcribe_file(
    path,
    url,
    *,
    encoding="flac",
    language=None,
    context=None,
    seg_duration=15.0,
    seg_overlap=2.0,
    deadline_total=None,
    idle_timeout=300.0,
    on_progress=None,
    model=None,
) -> Transcript:
    """转录音频文件；不会降级或自动重试。"""
    started = time.monotonic()
    deadline = {"at": started + (120.0 if deadline_total is None else deadline_total)}
    deadline_changed = asyncio.Event()
    stage = {"name": "本地准备"}
    budget = {
        "seconds": 120.0 if deadline_total is None else float(deadline_total),
        "duration": None,
    }

    def set_deadline(duration: float | None) -> None:
        now = time.monotonic()
        if now >= deadline["at"]:
            raise timeout_error()
        stage["name"] = "远端转录" if duration is not None else "流式上传"
        budget["duration"] = duration
        if deadline_total is None:
            # After startup, the idle watchdog covers upload until the exact
            # duration is known. No estimate from container metadata is needed.
            if duration is None:
                deadline["at"] = float("inf")
            else:
                budget["seconds"] = _auto_budget(duration)
                deadline["at"] = now + budget["seconds"]
            deadline_changed.set()

    def timeout_error() -> AsrError:
        # 默认路径下调用方从未传过 deadline_total，被超过的是自动预算；写错名字会让人
        # 误以为自己把预算设太紧了。
        name = "自动预算" if deadline_total is None else "deadline_total"
        detail = f"{budget['seconds']:.0f} 秒"
        if budget["duration"] is not None:
            detail += f"（音频 {budget['duration']:.1f} 秒）"
        return AsrError("timeout", f"转录超过{name} {detail}：{stage['name']}阶段超时")

    async def operation() -> Transcript:
        return await _operation(
            Path(path),
            url,
            encoding=encoding,
            language=language,
            context=context,
            seg_duration=seg_duration,
            seg_overlap=seg_overlap,
            idle_timeout=idle_timeout,
            on_progress=on_progress,
            model=model,
            set_deadline=set_deadline,
        )

    async def deadline_watch() -> None:
        while True:
            remaining = deadline["at"] - time.monotonic()
            if remaining <= 0:
                raise timeout_error()
            # 用 asyncio.wait 而不是 asyncio.wait_for：后者在 Python ≤3.11 上会在
            # 「deadline_changed.set() 与 task.cancel() 落在同一 tick」时吞掉取消，
            # 本协程吞掉这一轮取消后又进入下一轮全新等待，而那次取消已被消费，
            # transcribe_file 的 finally 里的 gather 便永久挂起（issue #67）。
            waiter = asyncio.ensure_future(deadline_changed.wait())
            try:
                timeout = None if remaining == float("inf") else remaining
                done, _ = await asyncio.wait({waiter}, timeout=timeout)
                if waiter in done:
                    deadline_changed.clear()
                    continue
                # 等待超时：只有确实越过预算才上抛，计时器与 set_deadline 同 tick 时
                # 以真实时钟为准（asyncio.wait 的计时器精度不保证先于事件投递）。
                if deadline["at"] <= time.monotonic():
                    raise timeout_error()
            finally:
                waiter.cancel()

    operation_task = asyncio.create_task(operation())
    timer_task = asyncio.create_task(deadline_watch())
    try:
        done, _ = await asyncio.wait(
            {operation_task, timer_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if timer_task in done:
            timer_task.result()
        if time.monotonic() >= deadline["at"]:
            raise timeout_error()
        return operation_task.result()
    finally:
        for task in (operation_task, timer_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(operation_task, timer_task, return_exceptions=True)


def transcribe_file_sync(
    path,
    url,
    *,
    encoding="flac",
    language=None,
    context=None,
    seg_duration=15.0,
    seg_overlap=2.0,
    deadline_total=None,
    idle_timeout=300.0,
    on_progress=None,
    model=None,
) -> Transcript:
    """同步入口，适用于非 asyncio 调用方。"""
    return asyncio.run(
        transcribe_file(
            path,
            url,
            encoding=encoding,
            language=language,
            context=context,
            seg_duration=seg_duration,
            seg_overlap=seg_overlap,
            deadline_total=deadline_total,
            idle_timeout=idle_timeout,
            on_progress=on_progress,
            model=model,
        )
    )
