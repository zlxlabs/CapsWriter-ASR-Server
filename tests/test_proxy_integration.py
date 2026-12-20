# coding: utf-8

import asyncio
import json
import urllib.request

import pytest

websockets = pytest.importorskip("websockets")

from core.proxy import router as router_module
from core.proxy.backend import BackendState
from core.proxy.proxy_server import ProxyServer


def make_audio(task_id: str, is_final: bool = False) -> str:
    return json.dumps(
        {
            "task_id": task_id,
            "source": "file",
            "data": "",
            "is_final": is_final,
            "time_start": 1.0,
        }
    )


def make_recognition(task_id: str, is_final: bool = True) -> str:
    return json.dumps(
        {
            "task_id": task_id,
            "is_final": is_final,
            "duration": 1.0,
            "time_start": 1.0,
            "time_submit": 2.0,
            "time_complete": 3.0,
            "text": f"done:{task_id}",
        }
    )


async def fetch_status(proxy_port: int, query: str = ""):
    def _fetch():
        with urllib.request.urlopen(f"http://127.0.0.1:{proxy_port}/status{query}", timeout=5) as response:
            return response.status, response.headers, response.read()

    return await asyncio.to_thread(_fetch)


@pytest.mark.asyncio
async def test_proxy_health_flip_fails_inflight_task_and_releases_backend(monkeypatch):
    backend_started = asyncio.Event()
    release_backend = asyncio.Event()
    health_status = 200

    def fake_read_backend_health(_url):
        return health_status, b'{"protocol_version": 2, "encodings": ["pcm"]}'

    monkeypatch.setattr(
        "core.proxy.proxy_server._read_backend_health",
        fake_read_backend_health,
    )

    async def backend_handler(ws):
        await ws.recv()
        backend_started.set()
        await release_backend.wait()

    async with websockets.serve(backend_handler, "127.0.0.1", 0, max_size=None) as backend_server:
        backend_port = backend_server.sockets[0].getsockname()[1]
        backend = BackendState(id="backend", url=f"ws://127.0.0.1:{backend_port}")
        proxy = ProxyServer("127.0.0.1", 0, [backend], probe_interval=60)
        async with proxy.serve() as proxy_server:
            proxy_port = proxy_server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{proxy_port}") as client:
                await client.send(make_audio("silent-loss"))
                await asyncio.wait_for(backend_started.wait(), timeout=3)
                assert backend.active_tasks == 1

                health_status = 503
                await proxy._probe_backend(backend)

                assert json.loads(await asyncio.wait_for(client.recv(), timeout=3)) == {
                    "type": "error",
                    "task_id": "silent-loss",
                    "code": "inference_failed",
                    "message": "识别后端在最终结果前断开",
                    "retryable": True,
                }
                assert backend.active_tasks == 0
                assert proxy.task_history[-1]["status"] == "failed"
                release_backend.set()


@pytest.mark.asyncio
async def test_proxy_routes_different_tasks_to_least_loaded_backends():
    backend_hits = {"a": [], "b": []}
    release_backend_a = asyncio.Event()

    async def backend_a_handler(ws):
        raw = await ws.recv()
        data = json.loads(raw)
        backend_hits["a"].append(data["task_id"])
        await release_backend_a.wait()
        await ws.send(make_recognition(data["task_id"]))

    async def backend_b_handler(ws):
        raw = await ws.recv()
        data = json.loads(raw)
        backend_hits["b"].append(data["task_id"])
        await ws.send(make_recognition(data["task_id"]))

    async with websockets.serve(backend_a_handler, "127.0.0.1", 0, max_size=None) as server_a:
        async with websockets.serve(backend_b_handler, "127.0.0.1", 0, max_size=None) as server_b:
            port_a = server_a.sockets[0].getsockname()[1]
            port_b = server_b.sockets[0].getsockname()[1]
            proxy = ProxyServer(
                "127.0.0.1",
                0,
                [
                    BackendState(id="backend-0", url=f"ws://127.0.0.1:{port_a}"),
                    BackendState(id="backend-1", url=f"ws://127.0.0.1:{port_b}"),
                ],
            )
            async with proxy.serve() as proxy_ws_server:
                proxy_port = proxy_ws_server.sockets[0].getsockname()[1]
                async with websockets.connect(f"ws://127.0.0.1:{proxy_port}", max_size=None) as client:
                    await client.send(make_audio("task-a"))
                    await asyncio.sleep(0.05)
                    await client.send(make_audio("task-b"))
                    result_b = json.loads(await client.recv())
                    release_backend_a.set()
                    result_a = json.loads(await client.recv())

    assert backend_hits == {"a": ["task-a"], "b": ["task-b"]}
    assert {result_a["task_id"], result_b["task_id"]} == {"task-a", "task-b"}


@pytest.mark.asyncio
async def test_proxy_first_result_belongs_to_the_client_task():
    async def backend_handler(ws):
        audio = json.loads(await ws.recv())
        await ws.send(make_recognition("foreign"))
        await ws.send(make_recognition(audio["task_id"]))

    async with websockets.serve(backend_handler, "127.0.0.1", 0) as backend_server:
        port = backend_server.sockets[0].getsockname()[1]
        backend = BackendState(id="backend", url=f"ws://127.0.0.1:{port}")
        proxy = ProxyServer("127.0.0.1", 0, [backend])
        async with proxy.serve() as proxy_server:
            url = f"ws://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}"
            async with websockets.connect(url) as client:
                await client.send(make_audio("own", True))
                assert json.loads(await asyncio.wait_for(client.recv(), timeout=3)) == json.loads(
                    make_recognition("own")
                )


@pytest.mark.asyncio
async def test_proxy_handshake_deadline_returns_no_backend_without_closing_client(monkeypatch):
    monkeypatch.setattr(router_module, "_BACKEND_CONNECT_TIMEOUT_SECONDS", 0.5, raising=False)
    parallel_started = asyncio.Event()
    handshake_started = asyncio.Event()
    release_handshake = asyncio.Event()

    async def hold_handshake(_connection, request):
        if request.path == "/" and parallel_started.is_set():
            handshake_started.set()
            await release_handshake.wait()

    async def backend_handler(ws):
        async for raw in ws:
            audio = json.loads(raw)
            assert audio["task_id"] == "parallel"
            if audio["is_final"]:
                await ws.send(make_recognition("parallel"))
                return
            parallel_started.set()

    async with websockets.serve(
        backend_handler, "127.0.0.1", 0, process_request=hold_handshake,
    ) as backend_server:
        port = backend_server.sockets[0].getsockname()[1]
        backend = BackendState(id="backend", url=f"ws://127.0.0.1:{port}")
        proxy = ProxyServer("127.0.0.1", 0, [backend])
        async with proxy.serve() as proxy_server:
            url = f"ws://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}"
            async with websockets.connect(url) as client:
                await client.send(make_audio("parallel"))
                await asyncio.wait_for(parallel_started.wait(), timeout=3)
                before_connect = backend.active_tasks
                assert before_connect == 1

                try:
                    await client.send(make_audio("hung", True))
                    await asyncio.wait_for(handshake_started.wait(), timeout=3)
                    assert backend.active_tasks == before_connect + 1
                    assert json.loads(await asyncio.wait_for(client.recv(), timeout=3)) == {
                        "type": "error",
                        "task_id": "hung",
                        "code": "no_backend",
                        "message": "连接识别后端超时",
                        "retryable": True,
                    }
                    assert backend.active_tasks == before_connect
                finally:
                    release_handshake.set()

                await client.send(make_audio("parallel", True))
                assert json.loads(await asyncio.wait_for(client.recv(), timeout=3)) == json.loads(
                    make_recognition("parallel")
                )
                assert backend.active_tasks == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [1000, 1011, "invalid-json"])
async def test_proxy_backend_close_errors_only_the_owning_task(failure):
    upgrades = []
    parallel_started = asyncio.Event()

    def track_upgrade(_connection, request):
        if request.path == "/":
            upgrades.append(request.path)

    async def backend_handler(ws):
        async for raw in ws:
            audio = json.loads(raw)
            task_id = audio["task_id"]
            if task_id == "lost" and not audio["is_final"]:
                if failure == "invalid-json":
                    await ws.send("不是 JSON")
                    await ws.wait_closed()
                else:
                    await ws.close(code=failure)
                return
            if audio["is_final"]:
                await ws.send(make_recognition(task_id))
                return
            assert task_id == "parallel"
            parallel_started.set()

    async with websockets.serve(
        backend_handler, "127.0.0.1", 0, process_request=track_upgrade,
    ) as backend_server:
        port = backend_server.sockets[0].getsockname()[1]
        backend = BackendState(id="backend", url=f"ws://127.0.0.1:{port}")
        proxy = ProxyServer("127.0.0.1", 0, [backend])
        async with proxy.serve() as proxy_server:
            url = f"ws://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}"
            async with websockets.connect(url) as client, websockets.connect(url) as other:
                await client.send(make_audio("parallel"))
                await asyncio.wait_for(parallel_started.wait(), timeout=3)
                await client.send(make_audio("lost"))
                error = json.loads(await asyncio.wait_for(client.recv(), timeout=3))
                assert error == {
                    "type": "error",
                    "task_id": "lost",
                    "code": "inference_failed",
                    "message": "识别后端在最终结果前断开",
                    "retryable": True,
                }
                assert backend.active_tasks == 1

                # 另一条客户端连接使用同一 ID，仍可拿到自己的 final。
                await other.send(make_audio("lost", True))
                assert json.loads(await asyncio.wait_for(other.recv(), timeout=3)) == json.loads(
                    make_recognition("lost")
                )
                await client.send(make_audio("lost", True))
                await client.send(make_audio("parallel", True))
                assert json.loads(await asyncio.wait_for(client.recv(), timeout=3)) == json.loads(
                    make_recognition("parallel")
                )
                # 同连接按顺序处理上行；收到 parallel 的 final 时，重开若发生必已握手。
                assert len(upgrades) == 3

    assert backend.active_tasks == 0


@pytest.mark.asyncio
async def test_status_endpoint_returns_backend_info():
    proxy = ProxyServer(
        "127.0.0.1",
        0,
        [
            BackendState(id="backend-0", url="ws://127.0.0.1:6017", active_tasks=2),
            BackendState(
                id="backend-1",
                url="ws://127.0.0.1:6018",
                healthy=False,
                avg_latency=1.23,
                latency_samples=4,
                weight=2.0,
                consecutive_failures=3,
                last_failure_time=123.0,
            ),
        ],
    )
    async def skip_health_probe():
        return None

    proxy._probe_backends = skip_health_probe

    async with proxy.serve() as proxy_ws_server:
        proxy_port = proxy_ws_server.sockets[0].getsockname()[1]
        status, headers, body = await fetch_status(proxy_port)

    payload = json.loads(body)

    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert payload["active_tasks_total"] == 2
    assert payload["task_history"]["total"] == 0
    assert len(payload["backends"]) == 2
    assert payload["backends"][0] == {
        "id": "backend-0",
        "url": "ws://127.0.0.1:6017",
        "healthy": True,
        "protocol_version": 1,
        "git_sha": None,
        "active_tasks": 2,
        "avg_latency": 0.0,
        "latency_samples": 0,
        "weight": 1.0,
        "consecutive_failures": 0,
        "last_failure_time": 0.0,
    }
    assert payload["backends"][1] == {
        "id": "backend-1",
        "url": "ws://127.0.0.1:6018",
        "healthy": False,
        "protocol_version": 1,
        "git_sha": None,
        "active_tasks": 0,
        "avg_latency": 1.23,
        "latency_samples": 4,
        "weight": 2.0,
        "consecutive_failures": 3,
        "last_failure_time": 123.0,
    }


@pytest.mark.asyncio
async def test_task_completion_recorded_in_history():
    async def backend_handler(ws):
        raw = await ws.recv()
        data = json.loads(raw)
        await ws.send(make_recognition(data["task_id"]))

    async with websockets.serve(backend_handler, "127.0.0.1", 0, max_size=None) as backend_server:
        backend_port = backend_server.sockets[0].getsockname()[1]
        proxy = ProxyServer(
            "127.0.0.1",
            0,
            [BackendState(id="backend-0", url=f"ws://127.0.0.1:{backend_port}")],
        )
        async with proxy.serve() as proxy_ws_server:
            proxy_port = proxy_ws_server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{proxy_port}", max_size=None) as client:
                await client.send(make_audio("task-history"))
                result = json.loads(await client.recv())

            _, _, body = await fetch_status(proxy_port)

    payload = json.loads(body)

    assert result["task_id"] == "task-history"
    assert payload["task_history"]["total"] >= 1
    assert payload["task_history"]["completed"] >= 1
    assert payload["task_history"]["recent"][-1]["task_id"] == "task-history"
    assert payload["task_history"]["recent"][-1]["backend_id"] == "backend-0"
    assert payload["task_history"]["recent"][-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_client_disconnect_records_failed_task_history():
    backend_started = asyncio.Event()
    release_backend = asyncio.Event()

    async def backend_handler(ws):
        await ws.recv()
        backend_started.set()
        await release_backend.wait()

    async with websockets.serve(backend_handler, "127.0.0.1", 0, max_size=None) as backend_server:
        backend_port = backend_server.sockets[0].getsockname()[1]
        proxy = ProxyServer(
            "127.0.0.1",
            0,
            [BackendState(id="backend-0", url=f"ws://127.0.0.1:{backend_port}")],
        )
        async with proxy.serve() as proxy_ws_server:
            proxy_port = proxy_ws_server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{proxy_port}", max_size=None) as client:
                await client.send(make_audio("task-disconnect"))
                await asyncio.wait_for(backend_started.wait(), timeout=5)

            _, _, body = await fetch_status(proxy_port)
            release_backend.set()

    payload = json.loads(body)

    assert payload["task_history"]["failed"] >= 1
    assert payload["task_history"]["recent"][-1]["task_id"] == "task-disconnect"
    assert payload["task_history"]["recent"][-1]["status"] == "failed"


@pytest.mark.asyncio
async def test_health_probe_recognizes_legacy_backend_http_426():
    """An old server's ordinary HTTP 426 response marks it as a healthy v1 backend."""

    async def backend_handler(ws):
        await ws.recv()

    backends = [
        BackendState(id="good", url="ws://127.0.0.1:1"),
        BackendState(id="down", url="ws://127.0.0.1:2", healthy=False),
    ]
    backends[1].consecutive_failures = 3
    proxy = ProxyServer("127.0.0.1", 0, backends, probe_interval=0.1)

    assert backends[1].healthy is False

    async with websockets.serve(backend_handler, "127.0.0.1", 0, max_size=None) as legacy_server:
        port = legacy_server.sockets[0].getsockname()[1]
        backends[1].url = f"ws://127.0.0.1:{port}"

        async with proxy.serve():
            await asyncio.sleep(0.3)

    assert backends[1].healthy is True
    assert backends[1].protocol_version == 1
    assert backends[1].consecutive_failures == 0
