import pytest

from core.server.merger.overlap_merge import merge_overlapping_tokens
from core.server.merger.token_merger import merge_tokens_by_sequence_matcher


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
