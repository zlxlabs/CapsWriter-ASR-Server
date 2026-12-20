# coding: utf-8
"""文本格式化配置与中英空格边界测试。"""

import os
import subprocess
import sys

import pytest

from core.tools.format_tools import adjust_space


@pytest.mark.parametrize("text", ["18 19", "3 2", "15 16", "20 30"])
def test_parallel_pure_numbers_keep_spaces(text):
    assert adjust_space(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [("C O M F Y", "COMFY"), ("F P 32", "FP32"), ("F P16", "FP16")],
)
def test_letter_fragments_still_merge(text, expected):
    assert adjust_space(text) == expected


def test_format_num_defaults_to_disabled():
    from config_server import ServerConfig

    assert ServerConfig.format_num is False


def test_format_num_can_be_enabled_by_environment():
    env = os.environ.copy()
    env["CW_FORMAT_NUM"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", "from config_server import ServerConfig; print(ServerConfig.format_num)"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout.strip() == "True"
