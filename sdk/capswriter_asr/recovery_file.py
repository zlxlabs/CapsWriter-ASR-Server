"""恢复凭据的独占创建、原子更新和路径身份判断。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .client import AsrError


def same_location(left: Path, right: Path) -> bool:
    """检测规范路径相同或现存文件指向同一 inode。"""
    if left.resolve() == right.resolve():
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def recovery_exists(path: Path) -> AsrError:
    return AsrError("recovery_exists", "恢复文件已存在，请使用 resume_file_http", recovery_path=path)


def _write_failed(path: Path) -> AsrError:
    return AsrError("recovery_write_failed", "无法可靠写入恢复文件", recovery_path=path)


def _write_payload(fd: int, payload: dict) -> None:
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def create_recovery(path: Path, payload: dict) -> None:
    """先独占路径，再持久化首份凭据；已有路径不得打开或替换。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise recovery_exists(path) from exc
        _write_payload(fd, payload)
        _sync_directory(path.parent)
    except (OSError, TypeError, ValueError) as exc:
        raise _write_failed(path) from exc


def replace_recovery(path: Path, payload: dict) -> None:
    """已拥有凭据后，以同目录临时文件原子更新。"""
    directory = path.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)
        temporary = Path(temporary_name)
        try:
            _write_payload(fd, payload)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            _sync_directory(directory)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError) as exc:
        raise _write_failed(path) from exc
