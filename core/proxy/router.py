# coding: utf-8
"""Task-aware routing and backend WebSocket lifecycle management."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from time import monotonic
from typing import Awaitable, Callable, Deque, Dict, Iterable, Optional

from websockets.exceptions import ConnectionClosed

from core.logger import get_logger
from core.protocol import AudioMessage, ErrorMessage, RecognitionMessage

from .backend import BackendState

logger = get_logger("proxy")
_BACKEND_CONNECT_TIMEOUT_SECONDS = 10.0


class NoHealthyBackendError(RuntimeError):
    """Raised when no backend can accept a new task."""


class NoCompatibleBackendError(NoHealthyBackendError):
    """Raised when no healthy v2 backend supports the requested encoding."""

    def __init__(self, task_id: str | None, encoding, model: str | None = None):
        self.task_id = task_id
        self.encoding = encoding
        self.model = model
        details = f"编码 {encoding!r} 的 v2 后端"
        if model is not None:
            details += f"（model={model!r}）"
        super().__init__(f"没有健康且支持{details}")


def parse_audio_message(raw_message: str) -> AudioMessage:
    """Parse client AudioMessage JSON and validate the CapsWriter protocol."""
    data = json.loads(raw_message)
    return AudioMessage.from_dict(data)


def is_final_recognition_message(raw_message: str) -> bool:
    """Return True when a backend RecognitionMessage is the final result."""
    data = json.loads(raw_message)
    return bool(data.get("is_final", False))


ConnectFunc = Callable[[str], Awaitable[object]]


@dataclass
class TaskSession:
    task_id: str
    backend: BackendState
    backend_ws: object
    outbound_queue: asyncio.Queue
    client_to_backend_task: asyncio.Task
    backend_to_client_task: asyncio.Task
    client_ws: object
    start_time: float = 0.0


class TaskRouter:
    """Routes each task_id to one short-lived backend WebSocket connection."""

    def __init__(
        self,
        backends: Iterable[BackendState],
        connect_func: Optional[ConnectFunc] = None,
        latency_ttl_seconds: int = 300,
        task_history: Optional[Deque[dict]] = None,
    ):
        self.backends = list(backends)
        # None 保留失败任务的 ID，直到此客户端连接结束；缺键才代表新任务。
        self.task_sessions: Dict[str, TaskSession | None] = {}
        self._connect_func = connect_func
        self.latency_ttl_seconds = latency_ttl_seconds
        self.task_history = task_history

    def select_backend(
        self,
        encoding=None,
        require_v2: bool = False,
        task_id: str | None = None,
        model: str | None = None,
        tried: Optional[set] = None,
    ) -> BackendState:
        if not self.backends:
            if require_v2 or model is not None:
                raise NoCompatibleBackendError(task_id, encoding, model)
            raise NoHealthyBackendError("No ASR backend is configured")

        healthy_backends = [backend for backend in self.backends if backend.healthy]
        if require_v2:
            healthy_backends = [
                backend
                for backend in healthy_backends
                if backend.protocol_version >= 2
                and (encoding is None or encoding in backend.encodings)
            ]
        if model is not None:
            healthy_backends = [backend for backend in healthy_backends if backend.model == model]
        if (require_v2 or model is not None) and not healthy_backends:
            raise NoCompatibleBackendError(task_id, encoding, model)
        if not healthy_backends:
            raise NoHealthyBackendError("所有后端均不健康，等待探活恢复")
        if tried:
            untried = [backend for backend in healthy_backends if backend.id not in tried]
            if not untried:
                raise NoHealthyBackendError(
                    f"所有后端连接失败: task_id={task_id} tried={tried}"
                )
            healthy_backends = untried

        best_score = min(self.backend_score(b) for b in healthy_backends)
        tied = [b for b in healthy_backends if self.backend_score(b) == best_score]
        selected = min(tied, key=lambda b: b._last_selected)
        selected.mark_selected()
        logger.info(
            "后端选择: backend=%s active_tasks=%s weight=%.3f avg_latency=%.3f latency_samples=%s score=%.6f",
            selected.id,
            selected.active_tasks,
            selected.weight,
            selected.avg_latency,
            selected.latency_samples,
            self.backend_score(selected),
        )
        logger.debug(
            "后端诊断延迟(仅日志): %s",
            ", ".join(
                f"{backend.id}:avg_latency={backend.avg_latency:.3f},samples={backend.latency_samples}"
                for backend in self.backends
            ),
        )
        return selected

    def backend_score(self, backend: BackendState) -> float:
        return (backend.active_tasks + 1) / backend.weight

    def get_backend_for_task(self, task_id: str) -> Optional[BackendState]:
        session = self.task_sessions.get(task_id)
        return session.backend if session else None

    async def route_client_message(self, raw_message: str, client_ws) -> None:
        data = json.loads(raw_message)
        msg = AudioMessage.from_dict(data)
        if msg.task_id in self.task_sessions:
            session = self.task_sessions[msg.task_id]
            if session is None:
                return
        else:
            try:
                session = await self._open_task_session(
                    msg.task_id,
                    client_ws,
                    encoding=data.get("encoding"),
                    require_v2="encoding" in data or msg.model is not None,
                    model=msg.model,
                )
            except TimeoutError:
                self.task_sessions[msg.task_id] = None
                await client_ws.send(ErrorMessage(
                    msg.task_id, "no_backend", "连接识别后端超时", retryable=True,
                ).to_json())
                return
        await session.outbound_queue.put(raw_message)

    async def close_all(self) -> None:
        task_ids = [task_id for task_id, session in self.task_sessions.items() if session is not None]
        await asyncio.gather(
            *(self.close_session(task_id, status="failed") for task_id in task_ids),
            return_exceptions=True,
        )

    async def close_session(
        self,
        task_id: str,
        status: Optional[str] = None,
        audio_duration: float = 0.0,
        inference_latency: float = 0.0,
    ) -> bool:
        session = self.task_sessions.get(task_id)
        if session is None:
            return False
        if status == "failed":
            self.task_sessions[task_id] = None
        else:
            del self.task_sessions[task_id]

        session.backend.release_task()
        if status is not None:
            self._record_task_history(
                task_id=task_id,
                backend_id=session.backend.id,
                status=status,
                duration=monotonic() - session.start_time,
                audio_duration=audio_duration,
                inference_latency=inference_latency,
            )
        while not session.outbound_queue.empty():
            session.outbound_queue.get_nowait()

        current = asyncio.current_task()
        for task in (session.client_to_backend_task, session.backend_to_client_task):
            if task is not current and not task.done():
                task.cancel()

        try:
            await session.backend_ws.close()
        except Exception:
            logger.debug("后端连接关闭时出现异常，任务ID: %s", task_id, exc_info=True)

        logger.info(
            "任务连接已释放: task_id=%s backend=%s active_tasks=%s",
            task_id,
            session.backend.id,
            session.backend.active_tasks,
        )
        return True

    async def fail_backend_sessions(self, backend: BackendState) -> None:
        """Fail active sessions attached to a backend that lost health."""
        sessions = [
            (task_id, session.client_ws)
            for task_id, session in self.task_sessions.items()
            if session is not None and session.backend is backend
        ]
        results = await asyncio.gather(
            *(self._report_backend_loss(task_id, client_ws) for task_id, client_ws in sessions),
            return_exceptions=True,
        )
        for (task_id, _), result in zip(sessions, results):
            if isinstance(result, Exception):
                logger.warning(
                    "在途任务回收失败: task_id=%s backend=%s error=%s",
                    task_id,
                    backend.id,
                    result,
                    exc_info=(type(result), result, result.__traceback__),
                )

    async def _open_task_session(
        self,
        task_id: str,
        client_ws,
        encoding=None,
        require_v2: bool = False,
        model: str | None = None,
    ) -> TaskSession:
        start_time = monotonic()
        deadline = asyncio.get_running_loop().time() + _BACKEND_CONNECT_TIMEOUT_SECONDS
        tried = set()
        while True:
            backend = self.select_backend(
                encoding=encoding,
                require_v2=require_v2,
                task_id=task_id,
                model=model,
                tried=tried,
            )
            tried.add(backend.id)
            backend.acquire_task()
            try:
                async with asyncio.timeout_at(deadline):
                    backend_ws = await self._connect_backend(backend.url)
            except asyncio.CancelledError:
                backend.release_task()
                self._record_task_history(
                    task_id=task_id,
                    backend_id=backend.id,
                    status="cancelled",
                    duration=monotonic() - start_time,
                )
                raise
            except Exception as exc:
                backend.release_task()
                backend.record_connect_failure()
                timed_out = isinstance(exc, TimeoutError)
                logger.warning(
                    "后端连接失败: backend=%s url=%s failures=%s healthy=%s timeout=%s",
                    backend.id,
                    backend.url,
                    backend.consecutive_failures,
                    backend.healthy,
                    timed_out,
                    exc_info=True,
                )
                if timed_out:
                    self._record_task_history(
                        task_id=task_id,
                        backend_id=backend.id,
                        status="failed",
                        duration=monotonic() - start_time,
                    )
                    raise
                continue
            break

        backend.record_connect_success()
        outbound_queue = asyncio.Queue(maxsize=8)
        session = TaskSession(
            task_id=task_id,
            backend=backend,
            backend_ws=backend_ws,
            outbound_queue=outbound_queue,
            client_to_backend_task=asyncio.create_task(
                self._client_to_backend(task_id, backend_ws, outbound_queue, client_ws)
            ),
            backend_to_client_task=asyncio.create_task(
                self._backend_to_client(task_id, backend_ws, client_ws)
            ),
            client_ws=client_ws,
            start_time=start_time,
        )
        self.task_sessions[task_id] = session
        logger.info(
            "新任务路由: task_id=%s backend=%s url=%s active_tasks=%s score=%.6f",
            task_id,
            backend.id,
            backend.url,
            backend.active_tasks,
            self.backend_score(backend),
        )
        return session

    async def _connect_backend(self, url: str):
        if self._connect_func is not None:
            return await self._connect_func(url)

        import websockets

        kwargs = {
            "uri": url,
            "max_size": None,
            "ping_interval": None,
            "open_timeout": None,  # 统一由 Router 的截止时间控制。
        }
        version_parts = tuple(int(part) for part in websockets.__version__.split(".")[:2])
        if version_parts >= (14, 0):
            kwargs["proxy"] = None
        return await websockets.connect(**kwargs)

    async def _client_to_backend(self, task_id: str, backend_ws, outbound_queue: asyncio.Queue, client_ws) -> None:
        try:
            while True:
                raw_message = await outbound_queue.get()
                await backend_ws.send(raw_message)
        except ConnectionClosed:
            # 读端可能还有已到达的 final，由读端决定任务结果。
            return
        except Exception:
            logger.warning("客户端到后端转发失败: task_id=%s", task_id, exc_info=True)
            await self._report_backend_loss(task_id, client_ws)
            raise

    async def _backend_to_client(self, task_id: str, backend_ws, client_ws) -> None:
        try:
            messages = aiter(backend_ws)
            while True:
                try:
                    raw_message = await anext(messages, None)
                    if raw_message is None:
                        break
                    payload = json.loads(raw_message)
                except ConnectionClosed:
                    break
                except Exception:
                    logger.warning("后端帧读取或解析失败: task_id=%s", task_id, exc_info=True)
                    break
                session = self.task_sessions.get(task_id)
                if session is None:
                    return
                if not isinstance(payload, dict) or "task_id" not in payload or payload["task_id"] != task_id:
                    continue
                if payload.get("type") == "error":
                    await self.close_session(task_id, status="failed")
                    await client_ws.send(raw_message)
                    return
                session.backend.record_result()
                self._record_backend_latency(session.backend, raw_message)
                if payload.get("type", "result") == "result" and payload.get("is_final"):
                    try:
                        msg = RecognitionMessage.from_dict(payload)
                        inference_latency = float(msg.time_complete) - float(msg.time_submit)
                        audio_duration = float(msg.duration)
                    except Exception:
                        inference_latency = float("nan")
                        audio_duration = 0.0
                    end_to_end = monotonic() - session.start_time
                    logger.info(
                        "任务完成: task_id=%s backend=%s inference_latency=%.3f end_to_end=%.3f active_tasks=%s",
                        task_id,
                        session.backend.id,
                        inference_latency,
                        end_to_end,
                        session.backend.active_tasks,
                    )
                    await self.close_session(
                        task_id,
                        status="completed",
                        audio_duration=audio_duration,
                        inference_latency=inference_latency,
                    )
                    await client_ws.send(raw_message)
                    return
                await client_ws.send(raw_message)
        except Exception:
            logger.warning("后端到客户端转发失败: task_id=%s", task_id, exc_info=True)
            await self.close_session(task_id, status="failed")
            raise
        await self._report_backend_loss(task_id, client_ws)

    async def _report_backend_loss(self, task_id: str, client_ws) -> None:
        logger.warning("backend-closed-before-final: task_id=%s", task_id)
        closed = await self.close_session(task_id, status="failed")
        if not closed:
            return
        if client_ws is not None:
            try:
                await asyncio.wait_for(client_ws.send(ErrorMessage(
                    task_id, "inference_failed", "识别后端在最终结果前断开", retryable=True,
                ).to_json()), timeout=2.0)
            except Exception:
                logger.warning(
                    "后端失联错误通知发送失败: task_id=%s",
                    task_id,
                    exc_info=True,
                )

    def _record_backend_latency(self, backend: BackendState, raw_message: str) -> None:
        try:
            latency = self._processing_latency(raw_message)
            backend.record_processing_latency(latency, latency_ttl_seconds=self.latency_ttl_seconds)
        except Exception:
            logger.debug("无法解析后端 RecognitionMessage，跳过延迟统计: backend=%s", backend.id, exc_info=True)
            return

    def _processing_latency(self, raw_message: str) -> float:
        message = RecognitionMessage.from_dict(json.loads(raw_message))
        return float(message.time_complete) - float(message.time_submit)

    def _record_task_history(
        self,
        task_id: str,
        backend_id: str,
        status: str,
        duration: float,
        audio_duration: float = 0.0,
        inference_latency: float = 0.0,
    ) -> None:
        if self.task_history is None:
            return
        record: dict = {
            "task_id": task_id,
            "backend_id": backend_id,
            "status": status,
            "duration": duration,
            "timestamp": time.time(),
        }
        if audio_duration > 0:
            record["audio_duration"] = audio_duration
            record["inference_latency"] = inference_latency
            record["rtf"] = inference_latency / audio_duration if audio_duration > 0 else 0.0
            record["network_latency"] = duration - inference_latency
        self.task_history.append(record)
