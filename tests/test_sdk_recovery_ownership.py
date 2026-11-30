"""用真实 CLI 进程验证恢复文件的竞争所有权。"""
from __future__ import annotations

import asyncio
import json
import stat

import pytest

from tests.test_http_client import TcpCapture, cli_file_task, response, run_http_cli, start_http_cli


# 两个子进程走真实 CLI，只在构造凭据后加屏障；基线的 exists 检查已在此之前完成。
_RENDEZVOUS_LAUNCHER = """
import http.client
import runpy
import sys
from contextlib import closing
from capswriter_asr import http_client

port = int(sys.argv.pop(1))
local_recovery = http_client._local_recovery

def wait_for_peer(*args, **kwargs):
    payload = local_recovery(*args, **kwargs)
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=10)) as gate:
        gate.request('POST', '/ready')
        reply = gate.getresponse()
        if reply.status != 200:
            raise RuntimeError('屏障未放行')
        reply.read()
    return payload

http_client._local_recovery = wait_for_peer
runpy.run_module('capswriter_asr', run_name='__main__', alter_sys=True)
"""


@pytest.mark.asyncio
async def test_concurrent_cli_submit_has_one_owner(tmp_path, cli_file_task):
    source, server = cli_file_task
    recovery = tmp_path / "resume.json"
    released = asyncio.Event()
    existed_at_barrier = []
    initial_bytes = []
    initial_modes = []
    handle_task = server.handler

    async def join(_request):
        if len(gate.requests) == 2:
            existed_at_barrier.append(recovery.exists())
            released.set()
        await asyncio.wait_for(released.wait(), timeout=10)
        return response(200, b"")

    async def capture(request):
        if (request.method, request.target) == ("POST", "/v1/uploads"):
            initial_bytes.append(recovery.read_bytes())
            initial_modes.append(stat.S_IMODE(recovery.stat().st_mode))
        return await handle_task(request)

    launcher_script = tmp_path / "rendezvous.py"
    launcher_script.write_text(_RENDEZVOUS_LAUNCHER, encoding="utf-8")
    server.handler = capture
    async with server, TcpCapture(join) as gate:
        launcher = (str(launcher_script), gate.url.rsplit(":", 1)[1])
        processes = await asyncio.gather(*(
            start_http_cli(tmp_path, server, recovery, "submit", source.name, launcher=launcher)
            for _ in range(2)
        ))
        outputs = await asyncio.wait_for(asyncio.gather(*(p.communicate() for p in processes)), 15)
        assert [(r.method, r.target) for r in gate.requests] == [("POST", "/ready")] * 2
        assert existed_at_barrier == [False]
        assert sorted(p.returncode for p in processes) == [0, 1], outputs
        loser_stderr = next(stderr for p, (_, stderr) in zip(processes, outputs) if p.returncode)
        assert b"recovery_exists" in loser_stderr
        assert [(r.method, r.target) for r in server.requests] == [
            ("POST", "/v1/uploads"), ("PATCH", "/v1/uploads/upload-1"),
            ("POST", "/v1/uploads/upload-1/commit"),
        ]
        create, patch, _ = server.requests
        initial, = map(json.loads, initial_bytes)
        assert initial_modes == [0o600]
        assert initial["upload_id"] is None and initial["job_id"] is None
        assert initial["create_key"] == create.headers["idempotency-key"]
        assert json.loads(create.body)["sha256"] == initial["sha256"]
        assert patch.body == source.read_bytes()
        before = recovery.read_bytes()
        saved = json.loads(before)
        assert saved["job_id"] == "job-1"
        assert saved["create_key"] == initial["create_key"]
        assert saved["token"] == initial["token"]

        code, _, stderr = await run_http_cli(tmp_path, server, recovery, "submit", source.name)
        assert code == 1 and b"recovery_exists" in stderr
        assert recovery.read_bytes() == before
        assert len(server.requests) == 3
        code, stdout, stderr = await run_http_cli(tmp_path, server, recovery, "status")
        assert code == 0, stderr
        assert b"DONE" in stdout and b"job-1" in stdout
        assert recovery.read_bytes() == before
        assert [(r.method, r.target) for r in server.requests[3:]] == [("GET", "/v1/jobs/job-1")]
        assert all(r.headers["authorization"] == f'Bearer {saved["token"]}' for r in server.requests)
