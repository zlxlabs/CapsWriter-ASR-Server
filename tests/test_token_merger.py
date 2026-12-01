import pytest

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
