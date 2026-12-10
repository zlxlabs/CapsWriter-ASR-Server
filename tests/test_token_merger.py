import pytest

from core.constants import Punctuation
from core.server.merger.overlap_merge import merge_overlapping_tokens
from core.server.merger.token_merger import (
    merge_tokens_by_sequence_matcher,
    merge_tokens_by_text_overlap,
)


def _assert_contract(tokens, timestamps):
    """tokens/timestamps 等长且时间戳全局单调非降。"""
    assert len(tokens) == len(timestamps)
    assert all(a <= b for a, b in zip(timestamps, timestamps[1:])), timestamps


# 线性插值对齐的时间戳带 ±1.5s 误差：前后段在 2s 重叠区互为副本，但块首时间
# 差远超 0.25s，精确块对齐必然退化到按时间戳交错归并。
_INTERPOLATED_PREV_TOKENS = list("一下子就觉得好轻松。")
_INTERPOLATED_PREV_TS = [22.0, 23.6, 25.1, 26.4, 27.9, 29.3, 30.8, 32.0, 33.6, 35.1]
_INTERPOLATED_NEW_TOKENS = list("觉得好轻松，这种感觉")
_INTERPOLATED_NEW_TS = [0.4, 1.9, 3.2, 4.8, 6.1, 7.5, 9.0, 10.4, 11.9, 13.2]


def test_text_overlap_merge_dedupes_interpolated_boundary():
    """近似时间戳下按文本重叠去重：裁掉前段残尾标点，保留后段标点与正文。"""
    tokens, timestamps = merge_tokens_by_text_overlap(
        _INTERPOLATED_PREV_TOKENS, _INTERPOLATED_PREV_TS,
        _INTERPOLATED_NEW_TOKENS, _INTERPOLATED_NEW_TS,
        offset=23.0, overlap=2.0,
    )

    assert "".join(tokens) == "一下子就觉得好轻松，这种感觉"
    assert tokens == list("一下子就觉得好轻松，这种感觉")
    _assert_contract(tokens, timestamps)
    # 前段保留到锚点末字符（“松”）的原实测时间，后段时间戳不得早于它
    assert timestamps[8] == 33.6
    assert timestamps[-1] == pytest.approx(36.2)


def test_text_overlap_merge_concatenates_at_silence_boundary():
    """重叠区无共同文本（静音切点）时直接拼接，绝不按时间戳交错串字。"""
    tokens, timestamps = merge_tokens_by_text_overlap(
        list("前面一段话。"), [20, 21, 22, 23, 24, 25],
        list("后面另一段。"), [0.1, 0.5, 1.0, 1.4, 1.9, 2.2],
        offset=22.0, overlap=2.0,
    )

    assert tokens == list("前面一段话。后面另一段。")
    _assert_contract(tokens, timestamps)


def test_text_overlap_merge_ignores_far_coincidental_word():
    """切点远侧的巧合重词不得被当成锚点，中间正文一个字都不能删。"""
    prev_tokens = list("我们再把重复词放到很靠前的位置后面还有很多正文内容")
    new_tokens = list("重复词之后是全新内容")
    tokens, timestamps = merge_tokens_by_text_overlap(
        prev_tokens, [i * 0.5 for i in range(len(prev_tokens))],
        new_tokens, [i * 0.5 for i in range(len(new_tokens))],
        offset=20.0, overlap=2.0,
    )

    assert tokens == prev_tokens + new_tokens
    assert "正文内容" in "".join(tokens)
    _assert_contract(tokens, timestamps)


def test_text_overlap_merge_rejects_single_char_boundary_coincidence():
    """边界单字重合达不到最小锚点长度，不得据此删除内容。"""
    tokens, timestamps = merge_tokens_by_text_overlap(
        list("甲乙丙丁"), [7.0, 7.4, 7.9, 8.3],
        list("丁戊己庚辛"), [0.2, 0.6, 1.0, 1.5, 1.9],
        offset=7.0, overlap=2.0,
    )

    assert tokens == list("甲乙丙丁丁戊己庚辛")
    _assert_contract(tokens, timestamps)


def test_text_overlap_merge_clamps_tail_after_zero_overlap():
    """overlap<=0 时后段时间戳不小于前段末时间戳。"""
    tokens, timestamps = merge_tokens_by_text_overlap(
        ["甲", "乙"], [9.0, 9.5], ["丙", "丁"], [0.0, 0.1], offset=8.0, overlap=0.0,
    )

    assert tokens == ["甲", "乙", "丙", "丁"]
    assert timestamps == [9.0, 9.5, 9.5, 9.5]


def test_precise_path_unchanged_without_approximate_timestamps():
    """approximate_timestamps 缺省/False 时仍走既有精确时间戳归并，逐字一致。"""
    expected = merge_overlapping_tokens(
        list(zip(_INTERPOLATED_PREV_TOKENS, _INTERPOLATED_PREV_TS, strict=True)),
        [(token, 23.0 + t) for token, t in zip(_INTERPOLATED_NEW_TOKENS, _INTERPOLATED_NEW_TS, strict=True)],
        23.0, 25.0,
    )
    expected_tokens = [token for token, _ in expected]
    expected_timestamps = [t for _, t in expected]

    for kwargs in ({}, {"approximate_timestamps": False}):
        tokens, timestamps = merge_tokens_by_sequence_matcher(
            _INTERPOLATED_PREV_TOKENS, _INTERPOLATED_PREV_TS,
            _INTERPOLATED_NEW_TOKENS, _INTERPOLATED_NEW_TS,
            offset=23.0, overlap=2.0, **kwargs,
        )
        assert (tokens, timestamps) == (expected_tokens, expected_timestamps), kwargs


def test_approximate_timestamps_switch_selects_text_overlap_path():
    """approximate_timestamps=True 时才改走文本重叠去重（首段仍按原语义整体保留）。"""
    first_tokens, first_ts = merge_tokens_by_sequence_matcher(
        [], [], ["甲", "乙"], [0.1, 0.2],
        offset=5.0, overlap=0.0, is_first_segment=True, approximate_timestamps=True,
    )
    assert (first_tokens, first_ts) == (["甲", "乙"], [5.1, 5.2])

    tokens, timestamps = merge_tokens_by_sequence_matcher(
        _INTERPOLATED_PREV_TOKENS, _INTERPOLATED_PREV_TS,
        _INTERPOLATED_NEW_TOKENS, _INTERPOLATED_NEW_TS,
        offset=23.0, overlap=2.0, approximate_timestamps=True,
    )
    assert "".join(tokens) == "一下子就觉得好轻松，这种感觉"
    _assert_contract(tokens, timestamps)


def test_punctuation_only_window_does_not_create_anchor():
    """窗口内只有标点/空白（无实词）时不做去重，直接拼接。"""
    comma = Punctuation.ALL[0]
    tokens, timestamps = merge_tokens_by_text_overlap(
        ["甲", comma], [3.0, 3.4],
        [comma, " ", "乙"], [0.5, 0.9, 1.4],
        offset=2.0, overlap=1.5,
    )

    assert tokens == ["甲", comma, comma, " ", "乙"]
    _assert_contract(tokens, timestamps)


@pytest.mark.parametrize("new_tokens", [list("继续"), list("完成")], ids=["repeated", "distinct"])
def test_zero_overlap_appends_tokens_even_at_close_boundary(new_tokens):
    prev_tokens = list("继续")
    prev_timestamps = [4.5, 4.95]

    tokens, timestamps = merge_tokens_by_sequence_matcher(
        prev_tokens, prev_timestamps, new_tokens, [0.0, 0.04],
        offset=5.0, overlap=0.0,
    )

    assert tokens == prev_tokens + new_tokens
    assert timestamps == [4.5, 4.95, 5.0, 5.04]


def test_time_handoff_keeps_space_in_whole_multi_character_token():
    prev_tokens = [
        "hairpiece", "?", " ", "Wait", ",", " ", "does", " ",
        "he", " ", "eat", " ", "chalk", "?",
    ]
    new_tokens = [
        "Wait", ",", " ", "does", " ", "he", " ", "eat", " ",
        "chalk", "? ", "Just", " ", "'", "cause", " ", "I", " ",
        "don", "'", "t",
    ]
    prev_timestamps = [58, 58.5, 59, 60, 60, 60, 60.5, 60.5, 61, 61, 61.5, 61.5, 62, 62.5]
    new_timestamps = [t - 60 for t in prev_timestamps[3:]] + [4 + i * 0.1 for i in range(10)]

    tokens, timestamps = merge_tokens_by_sequence_matcher(
        prev_tokens, prev_timestamps, new_tokens, new_timestamps,
        offset=60.0, overlap=4.0,
    )

    # 单独的空白 token 不是匹配证据，原样保留；带尾空格的问号整枚保留。
    assert tokens == [
        "hairpiece", "?", " ", "Wait", ",", " ", " ", "does", " ", " ",
        "he", " ", " ", "eat", " ", " ", "chalk", "? ", *new_tokens[11:],
    ]
    assert timestamps == (
        [58, 58.5, 59] + [60] * 4 + [60.5] * 3 + [61] * 3 + [61.5] * 3
        + [62, 62.5] + [60 + t for t in new_timestamps[11:]]
    )
    assert "chalk? Just" in "".join(tokens)
    assert tokens.count("chalk") == 1


def test_question_mark_keeps_space_on_both_sides_of_cut():
    # 4 秒窗的 cut 为 62，6 秒窗的 cut 为 63.4；问号始终在 62.5。
    for overlap in (4.0, 6.0):
        tokens, timestamps = merge_tokens_by_sequence_matcher(
            ["chalk", "?"], [62.0, 62.5], ["? ", "Just"], [2.5, 3.4],
            offset=60.0, overlap=overlap,
        )
        assert "".join(tokens) == "chalk? Just", f"overlap={overlap}"
        assert tokens == ["chalk", "? ", "Just"]
        assert timestamps == [62.0, 62.5, 63.4]


def test_space_selection_uses_selected_neighbors_and_keeps_cut_on_ties():
    # 只有前片的 b 自带前空格，只有后片的 a 自带尾空格；相邻块不能把对侧的空格算成已输出。
    # c 前后的分隔均需它自己提供；其片内相邻 token 却不是实际输出的相邻 token。
    left = [("a", 2), (" b", 3), (" c ", 4)]
    right = [("zero ", 1), ("a ", 2), ("b", 3), ("extra", 3.5), ("c", 4), ("end", 5)]
    assert merge_overlapping_tokens(left, right, 0, 7) == [
        ("zero ", 1), ("a", 2), (" b", 3), ("extra", 3.5), (" c ", 4), ("end", 5),
    ]

    # 两侧各只能满足一端；相邻文本都没有空格时，仍用 cut 选后片。
    assert merge_overlapping_tokens(
        [("before", 1), (" a", 3)], [("a ", 3), ("after", 4)], 0, 6,
    ) == [("before", 1), ("a ", 3), ("after", 4)]
