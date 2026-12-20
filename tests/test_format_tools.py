# coding: utf-8
"""文本格式化中的碎片合并边界测试。"""

import pytest

from core.tools.format_tools import adjust_space


@pytest.mark.parametrize("text", ["18 19", "3 2", "15 16", "20 30"])
def test_parallel_pure_numbers_keep_spaces(text):
    assert adjust_space(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("C O M F Y", "COMFY"),
        ("F P 32", "FP32"),
        ("F P16", "FP16"),
        ("100 %", "100%"),
        ("# 1", "#1"),
        ("3 . 1 4", "3.14"),
    ],
)
def test_letter_and_symbol_fragments_still_merge(text, expected):
    assert adjust_space(text) == expected
