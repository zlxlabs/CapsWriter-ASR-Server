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


def test_merge_keeps_space_when_cut_splits_multi_character_token():
    prev_tokens = [
        "hairpiece", "?", " ", "Wait", ",", " ", "does", " ",
        "he", " ", "eat", " ", "chalk", "?",
    ]
    new_tokens = [
        "Wait", ",", " ", "does", " ", "he", " ", "eat", " ",
        "chalk", "? ", "Just", " ", "'", "cause", " ", "I", " ",
        "don", "'", "t",
    ]
    prev_timestamps = [float(i) for i in range(len(prev_tokens))]
    new_timestamps = [i * 0.1 for i in range(len(new_tokens))]

    tokens, _ = merge_tokens_by_sequence_matcher(
        prev_tokens, prev_timestamps, new_tokens, new_timestamps,
        offset=60.0, overlap=4.0,
    )

    merged_text = "".join(tokens)
    assert "chalk? Just" in merged_text
    assert tokens.count("chalk") == 1
