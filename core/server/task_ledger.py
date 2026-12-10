# coding: utf-8
"""服务端任务级 JSONL 台账。

独立于 DEBUG 滚动日志的单一事实源：每个已受理任务在唯一终态收口
``state.transition_terminal`` 处恰好写一条 ``event=task`` 记录，准入拒绝在
``begin_task`` 之前写 ``status=rejected``，节点启动写一条 ``event=node_start``。

口径约束：

* 独立 logger（``propagate=False``，固定 INFO），不受 ``CW_LOG_LEVEL`` /
  ``Config.log_level`` 影响；按天轮转。
* 不存识别文本、不存 RTF 等派生比值；缺失的数值字段写 JSON ``null``。
* 初始化与运行期写入一律 fail-open：初始化失败记一条可 grep 的
  ``task-ledger-init-degraded`` warning，写入异常不得抛回业务路径。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

LEDGER_SCHEMA_VERSION = 1

_LOGGER_NAME = "server.task_ledger"
_DEFAULT_RETENTION_DAYS = 30
_DISABLED_VALUES = frozenset({"0", "false", "off"})

_lock = threading.Lock()
_configured = False
_enabled = False
_retention_days = _DEFAULT_RETENTION_DAYS
_path: Path | None = None
_run_id: str | None = None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _degrade(message: str) -> None:
    """初始化降级唯一出口：可 grep 的 task-ledger-init-degraded warning。"""
    logging.getLogger("server").warning("task-ledger-init-degraded: %s", message)


def _env_enabled() -> bool:
    raw = os.environ.get("CW_TASK_LEDGER_ENABLED", "1").strip().lower()
    return raw not in _DISABLED_VALUES


def _env_retention_days() -> int:
    raw = os.environ.get("CW_TASK_LEDGER_RETENTION_DAYS", "").strip()
    if not raw:
        return _DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        _degrade(
            f"CW_TASK_LEDGER_RETENTION_DAYS={raw!r} 不是整数，"
            f"回退默认 {_DEFAULT_RETENTION_DAYS} 天"
        )
        return _DEFAULT_RETENTION_DAYS
    if days < 1:
        _degrade(
            f"CW_TASK_LEDGER_RETENTION_DAYS={days} 非法，"
            f"回退默认 {_DEFAULT_RETENTION_DAYS} 天"
        )
        return _DEFAULT_RETENTION_DAYS
    return days


def _default_path() -> Path:
    raw = os.environ.get("CW_TASK_LEDGER_PATH", "").strip()
    if raw:
        return Path(raw)
    return _repo_root() / "logs" / "tasks.jsonl"


def reset_task_ledger() -> None:
    """清空进程内台账状态（测试切换路径前调用，生产启动不需要）。"""
    global _configured, _enabled, _retention_days, _path, _run_id
    with _lock:
        logger = logging.getLogger(_LOGGER_NAME)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        _configured = False
        _enabled = False
        _retention_days = _DEFAULT_RETENTION_DAYS
        _path = None
        _run_id = None


def configure_task_ledger(
    path: str | os.PathLike | None = None,
    enabled: bool | None = None,
    retention_days: int | None = None,
) -> bool:
    """按环境变量（或显式参数）装配台账。

    幂等：重复调用先拆掉旧 handler 再按新参数装配。返回是否真正启用写入。
    任何失败都 fail-open：记 ``task-ledger-init-degraded`` 后返回 False，
    不向调用方抛异常。
    """
    global _configured, _enabled, _retention_days, _path
    with _lock:
        logger = logging.getLogger(_LOGGER_NAME)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        _configured = True
        _enabled = False
        _path = None

        use_enabled = _env_enabled() if enabled is None else bool(enabled)
        if retention_days is None:
            _retention_days = _env_retention_days()
        elif isinstance(retention_days, int) and retention_days >= 1:
            _retention_days = retention_days
        else:
            _degrade(
                f"retention_days={retention_days!r} 非法，"
                f"回退默认 {_DEFAULT_RETENTION_DAYS} 天"
            )
            _retention_days = _DEFAULT_RETENTION_DAYS
        if not use_enabled:
            return False

        target = Path(path) if path is not None else _default_path()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handler = TimedRotatingFileHandler(
                target,
                when="midnight",
                backupCount=_retention_days,
                encoding="utf-8",
                utc=True,
                delay=True,
            )
            # 轮转文件名带日期：tasks.jsonl.2026-12-10，读者按目录扫全部文件
            handler.suffix = "%Y-%m-%d"
            handler.namer = lambda name: name
            handler.setLevel(logging.INFO)
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
        except (OSError, ValueError) as exc:
            _degrade(f"台账文件 {target} 无法打开: {exc}")
            return False
        _enabled = True
        _path = target
        return True


def _ensure_configured() -> bool:
    """首次写入前惰性装配；已装配则返回当前是否启用。"""
    if not _configured:
        configure_task_ledger()
    return _enabled


def current_run_id() -> str:
    """本进程台账运行标识：首次取用时生成，重置后重新生成。"""
    global _run_id
    if _run_id is None:
        _run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + f"-{os.getpid()}"
    return _run_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write(record: dict) -> None:
    """运行期写入唯一出口：异常一律吞掉并留 warning，绝不抛回业务路径。"""
    try:
        if not _ensure_configured():
            return
        line = json.dumps(record, ensure_ascii=False, allow_nan=False)
        logging.getLogger(_LOGGER_NAME).info(line)
    except Exception as exc:  # 台账不得影响识别主路径
        logging.getLogger("server").warning(
            "task-ledger-write-failed: %s: %r", type(exc).__name__, exc
        )


def _prune_rotated(path: Path, retention_days: int) -> None:
    """删掉超过保留天数的轮转文件；失败只记降级 warning。"""
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=retention_days)
    try:
        for candidate in path.parent.glob(path.name + ".*"):
            suffix = candidate.name[len(path.name) + 1:]
            try:
                stamped = datetime.strptime(suffix, "%Y-%m-%d").date()
            except ValueError:
                continue
            if stamped < cutoff:
                candidate.unlink()
    except OSError as exc:
        _degrade(f"清理过期台账失败: {exc}")


def emit_node_start(app) -> None:
    """节点启动快照：复用 /health 的身份字段，外加对齐后端等静态配置。"""
    try:
        if not _ensure_configured():
            return
        from config_server import ServerConfig as Config
        from core.server.connection.health import build_health_payload

        state = app.state
        payload = build_health_payload(state, app.process_manager)
        _prune_rotated(_path, _retention_days)
        _write({
            "v": LEDGER_SCHEMA_VERSION,
            "event": "node_start",
            "ts": _utc_now(),
            "run_id": current_run_id(),
            "git_sha": payload["git_sha"],
            "model": payload["model"],
            "llama_build": payload["llama_build"],
            "aligner": payload["aligner"],
            "aligner_backend": Config.aligner_backend,
            "encodings": payload["encodings"],
            "protocol_version": payload["protocol_version"],
        })
    except Exception as exc:
        logging.getLogger("server").warning(
            "task-ledger-write-failed: node_start %s: %r",
            type(exc).__name__, exc,
        )


def emit_task(record: dict) -> None:
    """写一条已受理任务的终态记录（由 transition_terminal 唯一调用）。"""
    payload = dict(record)
    payload["v"] = LEDGER_SCHEMA_VERSION
    payload["event"] = "task"
    payload.setdefault("ts", _utc_now())
    payload.setdefault("run_id", current_run_id())
    _write(payload)


def emit_rejected(
    *,
    owner_kind: str,
    owner: str,
    task_id: str,
    code: str,
    source: str | None = None,
    model: str | None = None,
    git_sha: str | None = None,
) -> None:
    """begin_task 之前被拒绝的请求：没有任务记录，单独一条 status=rejected。

    ``model`` 缺省取 ``Config.model_type``（与终态行同一来源），汇总脚本按
    model 聚合时 rejected 行才归属真实模型而不是空桶；``git_sha`` 由调用方
    按 state 传入。
    """
    if not code:
        raise ValueError("emit_rejected 必须携带非空 code")
    if owner_kind not in {"ws", "http"}:
        raise ValueError(f"未知任务归属类型: {owner_kind!r}")
    if model is None:
        from config_server import ServerConfig as Config

        model = Config.model_type
    _write({
        "v": LEDGER_SCHEMA_VERSION,
        "event": "task",
        "status": "rejected",
        "code": code,
        "ts": _utc_now(),
        "run_id": current_run_id(),
        "git_sha": git_sha,
        "model": model,
        "owner_kind": owner_kind,
        "owner": owner,
        "task_id": task_id,
        "source": source,
    })
