# coding: utf-8
"""Validate formatting defaults and the removed ITN switch in a clean process."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_config_probe(tmp_path: Path, legacy_value: str | None) -> str:
    env = os.environ.copy()
    env.pop("CW_FORMAT_NUM", None)
    if legacy_value is not None:
        env["CW_FORMAT_NUM"] = legacy_value
    env.update({
        "CW_MODEL_TYPE": "qwen_asr_vllm",
        "CW_VLLM_BASE_URL": "http://127.0.0.1:8012",
        "CW_LOG_LEVEL": "WARNING",
        "PYTHONIOENCODING": "utf-8",
    })
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from config_server import ServerConfig
from core.logger import setup_logger
from core.server.formatter.text_formatter import TextFormatter
from core.server.worker.check_model import check_model

setup_logger('server', log_dir=sys.argv[1], log_filename='probe', level='WARNING')
check_model()
assert ServerConfig.format_spell is False
formatter = TextFormatter()
for text in ('万一下雨', '下午三点二十开会', '反正一样', '用Python写'):
    assert formatter.format(text) == text
""",
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        timeout=15,
    )
    return (tmp_path / "probe_latest.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("legacy_value", [None, "0"])
def test_formatting_default_preserves_text_without_legacy_warning(tmp_path, legacy_value):
    assert "CW_FORMAT_NUM" not in _run_config_probe(tmp_path, legacy_value)


@pytest.mark.parametrize("legacy_value", ["1", "true", " YES ", "on"])
def test_legacy_format_num_is_ignored_with_startup_warning(tmp_path, legacy_value):
    logs = _run_config_probe(tmp_path, legacy_value)
    warnings = [line for line in logs.splitlines() if "CW_FORMAT_NUM" in line]
    assert len(warnings) == 1
    assert "WARNING" in warnings[0] and "ITN) 已移除" in warnings[0]
