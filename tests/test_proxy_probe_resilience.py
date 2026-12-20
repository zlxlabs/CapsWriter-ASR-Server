# coding: utf-8

import asyncio
import contextlib
import http.client
import logging
from types import SimpleNamespace

import pytest

from core.proxy.backend import BackendState
from core.proxy.proxy_server import ProxyServer
from core.proxy.router import TaskRouter

PROBE_HTTP_EXCEPTION_WARNING = "后端探活 HTTP 协议异常"
PROBE_LOOP_EXIT_ERROR = "探活循环意外结束"


class _ProbeBackendWebSocket:
    async def close(self):
        return None


class _ProbeTask:
    def done(self):
        return False

    def cancel(self):
        return None


class _ProbeClientWebSocket:
    def __init__(self, fail_send=False):
        self.fail_send = fail_send
        self.sent = []

    async def send(self, payload):
        if self.fail_send:
            raise RuntimeError("client disconnected")
        self.sent.append(payload)


def _add_probe_session(router, task_id, backend, client_ws):
    current = _ProbeTask()
    backend.acquire_task()
    router.task_sessions[task_id] = SimpleNamespace(
        backend=backend,
        backend_ws=_ProbeBackendWebSocket(),
        outbound_queue=asyncio.Queue(),
        client_ws=client_ws,
        client_to_backend_task=current,
        backend_to_client_task=current,
        start_time=0.0,
    )


@pytest.mark.asyncio
async def test_probe_notification_failure_does_not_stop_probe_loop(monkeypatch):
    backend = BackendState(id="a", url="ws://a")
    proxy = ProxyServer("127.0.0.1", 0, [backend], probe_interval=0.001)
    router = TaskRouter([backend])
    _add_probe_session(router, "lost", backend, _ProbeClientWebSocket(fail_send=True))
    proxy._routers.add(router)
    probe_calls = 0
    progressed = asyncio.Event()

    async def probe_once():
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            await proxy._mark_backend_unhealthy(backend)
        else:
            progressed.set()

    monkeypatch.setattr(proxy, "_probe_backends", probe_once)
    task = asyncio.create_task(proxy._health_probe_loop())
    try:
        await asyncio.wait_for(progressed.wait(), timeout=1)
        assert backend.active_tasks == 0
        assert task.done() is False
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_probe_reclaims_sessions_on_already_unhealthy_backend():
    unhealthy = BackendState(id="unhealthy", url="ws://unhealthy", max_connect_failures=1)
    healthy = BackendState(id="healthy", url="ws://healthy")
    proxy = ProxyServer("127.0.0.1", 0, [unhealthy, healthy])
    router = TaskRouter([unhealthy, healthy])
    unhealthy_client = _ProbeClientWebSocket()
    healthy_client = _ProbeClientWebSocket()
    _add_probe_session(router, "unhealthy-task", unhealthy, unhealthy_client)
    _add_probe_session(router, "healthy-task", healthy, healthy_client)
    unhealthy.record_connect_failure()
    proxy._routers.add(router)

    await proxy._mark_backend_unhealthy(unhealthy)

    assert unhealthy.healthy is False
    assert unhealthy.active_tasks == 0
    assert healthy.healthy is True
    assert healthy.active_tasks == 1
    assert len(unhealthy_client.sent) == 1
    assert healthy_client.sent == []


@pytest.mark.asyncio
async def test_incomplete_read_counts_as_backend_failure_and_keeps_probe_loop_running(
    monkeypatch, caplog
):
    """截断的 /health 响应只记该后端失败，探活循环必须继续下一轮。"""
    caplog.set_level(logging.WARNING)
    backend_a = BackendState(id="a", url="ws://a")
    backend_b = BackendState(id="b", url="ws://b")
    proxy = ProxyServer(
        "127.0.0.1",
        0,
        [backend_a, backend_b],
        probe_interval=0.05,
    )
    probe_calls = []

    def fake_read(url):
        probe_calls.append(url)
        if url == "ws://a":
            raise http.client.IncompleteRead(b"{")
        return 200, b'{"protocol_version": 2, "encodings": ["pcm"]}'

    monkeypatch.setattr("core.proxy.proxy_server._read_backend_health", fake_read)

    task = asyncio.create_task(proxy._health_probe_loop())
    try:
        for _ in range(40):
            await asyncio.sleep(0.05)
            if probe_calls.count("ws://a") >= 2:
                break
            if task.done():
                break
        loop_exc = task.exception() if task.done() and not task.cancelled() else None
        assert probe_calls.count("ws://a") >= 2, (
            f"下一轮探活未执行: calls={probe_calls!r} task_exc={loop_exc!r}"
        )
        assert backend_a.health_probe_failed is True
        assert backend_a.healthy is False
        warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert any(PROBE_HTTP_EXCEPTION_WARNING in message for message in warnings), warnings
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        else:
            task.exception()


@pytest.mark.asyncio
async def test_unexpected_probe_error_logs_and_reraises(monkeypatch, caplog):
    """探活循环若仍因意外异常结束，必须留下可 grep 的 error 日志并上抛。"""
    caplog.set_level(logging.ERROR)
    backend = BackendState(id="a", url="ws://a")
    proxy = ProxyServer("127.0.0.1", 0, [backend], probe_interval=0.05)

    def fake_read(_url):
        raise RuntimeError("synthetic probe bug")

    monkeypatch.setattr("core.proxy.proxy_server._read_backend_health", fake_read)

    with pytest.raises(RuntimeError, match="synthetic probe bug"):
        await asyncio.wait_for(proxy._health_probe_loop(), timeout=2)
    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert any(PROBE_LOOP_EXIT_ERROR in message for message in errors), errors
