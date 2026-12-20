# coding: utf-8
"""验证 format_num 的真实默认配置与显式兼容开关。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_config_probe(format_num: str | None) -> str:
    env = os.environ.copy()
    env.pop("CW_FORMAT_NUM", None)
    if format_num is not None:
        env["CW_FORMAT_NUM"] = format_num
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from config_server import ServerConfig
from core.server.formatter.text_formatter import TextFormatter

assert ServerConfig.format_num is EXPECTED_FORMAT_NUM
if not ServerConfig.format_num:
    formatter = TextFormatter(punc_model=None)
    for text in ("万一下雨", "下午三点二十开会", "反正一样"):
        assert formatter.format(text) == text
print("OK")
""".replace(
                "EXPECTED_FORMAT_NUM", "True" if format_num is not None else "False"
            ),
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_format_num_defaults_to_false_and_preserves_chinese_text():
    assert _run_config_probe(None) == "OK"


def test_format_num_can_be_enabled_with_environment_variable():
    assert _run_config_probe("1") == "OK"
