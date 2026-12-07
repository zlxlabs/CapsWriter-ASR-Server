# coding: utf-8
"""
全进程 faulthandler 启用行为测试

覆盖三类进程入口（服务端主进程 / 识别 Worker / Proxy）的接线，以及
enable_faulthandler 本身的目标流优先级、降级与幂等语义：
1. 真实子进程触发 faulthandler._sigsegv()，CW_FAULT_LOG 与 stderr 两条
   目标流都能拿到 "Fatal Python error" 与调用栈；
2. sys.__stderr__ = None（pythonw / 计划任务）时降级到 logs/{role}_fault.log
   独立追加文件并返回 True；
3. CW_FAULT_LOG 打不开时 fail-open：返回 False 且留 faulthandler-init-degraded
   可 grep 降级日志；
4. 重复调用幂等：不抛异常、不泄露文件描述符；
5. 三类进程入口源码均已接线，Worker 的启用早于模型加载。
"""

import inspect
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from core.logger import enable_faulthandler

REPO_ROOT = Path(__file__).resolve().parents[1]

# 真实子进程脚本：启用 faulthandler 后立刻触发原生 SIGSEGV，
# 验证崩溃栈确实落到了目标流（spawn 语义下这是唯一真实的验证方式）。
_CHILD_SIGSEGV_SCRIPT = """
import faulthandler
import sys

from core.logger import enable_faulthandler

enable_faulthandler(sys.argv[1])
faulthandler._sigsegv()
"""

_FATAL_MARKERS = ("Fatal Python error", "Current thread")


def _child_env(**overrides) -> dict:
    """子进程环境：仓库根入 PYTHONPATH，其余继承（CW_* 覆盖项按用例传入）。"""
    env = {**os.environ}
    env['PYTHONPATH'] = str(REPO_ROOT) + os.pathsep + env.get('PYTHONPATH', '')
    env.update(overrides)
    return env


def _run_sigsegv_child(role: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _CHILD_SIGSEGV_SCRIPT, role],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )


@pytest.fixture
def fresh_faulthandler_state(monkeypatch):
    """重置 core.logger 的模块级幂等闸，让进程内用例各自从零初始化。"""
    import core.logger as logger_mod

    monkeypatch.setattr(logger_mod, "_faulthandler_file", None)
    monkeypatch.setattr(logger_mod, "_faulthandler_done", False)
    monkeypatch.setattr(logger_mod, "_faulthandler_result", True)
    return logger_mod


def test_subprocess_sigsegv_dumps_to_cw_fault_log(tmp_path):
    """真实子进程：CW_FAULT_LOG 指定的文件收到 Fatal Python error 与调用栈。"""
    fault_log = tmp_path / "worker_fault.log"
    result = _run_sigsegv_child("worker", _child_env(CW_FAULT_LOG=str(fault_log)))

    assert result.returncode != 0, f"子进程应因 SIGSEGV 非零退出: {result}"
    assert fault_log.exists(), "CW_FAULT_LOG 文件未被创建"
    content = fault_log.read_text(encoding="utf-8")
    for marker in _FATAL_MARKERS:
        assert marker in content, f"崩溃转储缺少 {marker!r}:\n{content}"
    # 调用栈帧：崩溃发生在子进程脚本的 <module> 层
    assert "<module>" in content, f"崩溃转储缺少调用栈帧:\n{content}"


def test_subprocess_sigsegv_dumps_to_stderr(tmp_path):
    """真实子进程：无 CW_FAULT_LOG 时走原始 stderr，崩溃栈进入 stderr 管道。"""
    env = _child_env()
    env.pop("CW_FAULT_LOG", None)
    result = _run_sigsegv_child("worker", env)

    assert result.returncode != 0, f"子进程应因 SIGSEGV 非零退出: {result}"
    stderr_text = result.stderr.decode("utf-8", errors="replace")
    for marker in _FATAL_MARKERS:
        assert marker in stderr_text, f"stderr 崩溃转储缺少 {marker!r}:\n{stderr_text}"


def test_stderr_none_falls_back_to_role_file(tmp_path, fresh_faulthandler_state, monkeypatch):
    """sys.__stderr__ = None（pythonw / 计划任务）时降级到独立追加文件并返回 True。"""
    monkeypatch.setattr(sys, "__stderr__", None)
    fault_log = tmp_path / "tester_fault.log"
    fault_log.write_text("pre-existing line\n", encoding="utf-8")

    assert enable_faulthandler("tester", log_dir=str(tmp_path)) is True

    content = fault_log.read_text(encoding="utf-8")
    # 追加而非覆盖：旧内容仍在
    assert "pre-existing line" in content
    # 启动头包含 role / pid / 时间戳
    assert f"role=tester pid={os.getpid()}" in content
    assert re.search(r"time=\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", content)


def test_open_failure_fails_open_with_marker(tmp_path, fresh_faulthandler_state, monkeypatch, caplog):
    """CW_FAULT_LOG 打不开时 fail-open：返回 False 并记录可 grep 降级日志。"""
    monkeypatch.setattr(sys, "__stderr__", None)
    monkeypatch.setenv("CW_FAULT_LOG", str(tmp_path / "missing-dir" / "fault.log"))

    with caplog.at_level(logging.WARNING):
        assert enable_faulthandler("worker", log_dir=str(tmp_path)) is False

    assert "faulthandler-init-degraded" in caplog.text
    # 降级路径不得隐式落一个默认崩溃文件：显式目标失败就明说失败
    assert not (tmp_path / "worker_fault.log").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="fd 计数依赖 POSIX /proc")
def test_idempotent_repeated_calls_no_fd_leak(tmp_path, fresh_faulthandler_state, monkeypatch):
    """重复调用幂等：不抛异常、返回值稳定、不泄露文件描述符。"""
    monkeypatch.setenv("CW_FAULT_LOG", str(tmp_path / "worker_fault.log"))

    assert enable_faulthandler("worker") is True
    fd_names = lambda: sorted(os.listdir("/proc/self/fd"))  # noqa: E731
    fds_after_first = fd_names()

    for _ in range(3):
        assert enable_faulthandler("worker") is True

    assert fd_names() == fds_after_first, "重复调用不应打开新的文件描述符"


def test_entrypoints_wired():
    """三类进程入口（主进程 / Worker / Proxy）均已调用 enable_faulthandler。"""
    from core.proxy.proxy_server import run_proxy
    from core.server.app import CapsWriterServer
    from core.server.worker import RecognizerWorker, start_worker

    assert "enable_faulthandler" in inspect.getsource(CapsWriterServer.start)
    assert "enable_faulthandler" in inspect.getsource(start_worker)
    assert "enable_faulthandler" in inspect.getsource(RecognizerWorker._setup_environment)
    assert "enable_faulthandler" in inspect.getsource(run_proxy)

    # Worker 的 faulthandler 启用必须早于模型加载，原生层加载崩溃才有栈可看
    worker_cls_src = inspect.getsource(RecognizerWorker)
    assert worker_cls_src.index("enable_faulthandler") < worker_cls_src.index("self.loader.load(")

    # start_server.py 的 __main__ 入口（freeze_support 之后）也接线
    start_server_src = (REPO_ROOT / "start_server.py").read_text(encoding="utf-8")
    assert "enable_faulthandler('server')" in start_server_src
