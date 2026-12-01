from collections import Counter
from random import Random

import pytest

from core.server.merger import logger as merge_logger
from core.server.schema import Task
from core.server.worker import pipeline as pipeline_module
from tests.harness.fake_engine import ProgrammableFakeEngine


def test_window_exterior_is_conserved_with_multiplicity_and_order():
    from core.server.merger.overlap_merge import merge_overlapping_tokens

    rng = Random(156157)
    for _ in range(500):
        start = rng.randrange(-10, 11)
        end = start + rng.randrange(9)
        segments = [
            [(rng.choice("abc"), rng.randrange(-12, 22)) for _ in range(rng.randrange(25))]
            for _ in range(2)
        ]
        left, right = (sorted(segment, key=lambda item: item[1]) for segment in segments)
        merged = merge_overlapping_tokens(left, right, start, end)
        outside = [item for item in left + right if not start <= item[1] < end]
        assert Counter(item for item in merged if not start <= item[1] < end) == Counter(outside)
        assert Counter(merged) <= Counter(left + right)
        if start == end or not left or not right:
            assert merged == left + right
        else:
            assert merged == sorted(merged, key=lambda item: item[1])


def test_window_merge_keeps_at_least_one_side_of_each_content():
    from core.server.merger.overlap_merge import merge_overlapping_tokens

    rng = Random(158)
    for _ in range(500):
        left, right = (
            sorted([(rng.choice("abcdef"), rng.randrange(-5, 25) / 10)
                    for _ in range(rng.randrange(12))], key=lambda item: item[1])
            for _ in range(2)
        )
        # 每份保留副本至多抵消一个对侧 token，因此计数不能低于任一侧。
        required = Counter(text for text, _ in left) | Counter(text for text, _ in right)
        actual = Counter(text for text, _ in merge_overlapping_tokens(left, right, 0, 2))
        assert required <= actual


@pytest.mark.parametrize("left,right,window,expected", [
    # 5s 的中点落在 token 内；最近共同边界在 6s，而不是 2s。
    ([("a", 2), ("b", 6), ("left", 8)], [("other", 2), ("b", 6), ("right", 8)],
     (1, 9), [("a", 2), ("other", 2), ("b", 6), ("left", 8), ("right", 8)]),
    # 两个跨度都跨过中点且无共同边界，两个完整 token 都保留。
    ([("left", 1), ("crosses-cut", 4), ("still-left", 6), ("after", 8)],
     [("right", 2), ("still-right", 5.5), ("tail", 9)], (3, 7),
     [("left", 1), ("right", 2), ("crosses-cut", 4), ("still-right", 5.5),
      ("still-left", 6), ("after", 8), ("tail", 9)]),
    # 末段只覆盖 [10, 11)：11s（含）以后的前段不能被裁掉。
    ([("a", 10.25), ("after", 11), ("tail", 12)], [("a", 10.25)],
     (10, 11), [("a", 10.25), ("after", 11), ("tail", 12)]),
    # 不裁开横跨重叠区末端的 token，即便它的起点在重叠区内。
    ([("wide", 4), ("after", 9)], [("a", 4), ("new", 8)],
     (3, 7), [("wide", 4), ("a", 4), ("new", 8), ("after", 9)]),
    # 两个可配对的副本都跨越窗末端，仍保留两份。
    ([("wide", 4), ("after", 9)], [("wide", 4), ("new", 8)],
     (3, 7), [("wide", 4), ("wide", 4), ("new", 8), ("after", 9)]),
    # 同内容但相隔太远，不能确认是同一个词。
    ([("a", 5.2)], [("a", 5.8)], (3, 7), [("a", 5.2), ("a", 5.8)]),
    # 一个右侧副本只能配对一个左侧 token；先配对时间最接近的。
    ([("a", 5.6), ("a", 5.8)], [("a", 5.8)], (3, 7), [("a", 5.6), ("a", 5.8)]),
    # 即使对侧有邻近同词，窗外的 token 也不能参与配对。
    ([("a", 6.95)], [("other", 3), ("a", 7)], (3, 7), [("other", 3), ("a", 6.95), ("a", 7)]),
], ids=["nearest-common-gap", "ambiguous-midpoint", "short-tail", "straddles-window",
        "both-straddle-window", "far-apart", "nearest-one-to-one", "outside-not-a-pair"])
def test_time_handoff_keeps_whole_tokens(left, right, window, expected):
    from core.server.merger.overlap_merge import merge_overlapping_tokens

    assert merge_overlapping_tokens(left, right, *window) == expected


def _process_segments(monkeypatch, pieces, task_type, second_offset=15):
    recognizer = ProgrammableFakeEngine(supports_timestamps=task_type == "file")
    pipeline = pipeline_module.TaskPipeline(recognizer)
    monkeypatch.setattr(pipeline.formatter, "format", lambda text: text)
    monkeypatch.setattr(pipeline_module.console, "print", lambda *args, **kwargs: None)
    offsets = (0, second_offset)
    durations = (second_offset + 2, 6)
    for index, ((tokens, times), offset, duration) in enumerate(zip(pieces, offsets, durations, strict=True)):
        recognizer.result_text = "".join(tokens)
        recognizer.result_tokens = list(tokens) if times else []
        recognizer.result_timestamps = times
        result = pipeline.process(Task(
            task_type, bytes(round(duration * 16_000) * 4), offset, 2, "overlap", "socket",
            index == 1, 0, 0,
        ))
    assert result.is_final
    return result


def test_file_final_keeps_old_sentence_before_the_overlap(monkeypatch):
    left = "会议开始请大家记住预算已经通过。今天到此结束。"
    right = "预算已经通过。接下来要讲场地布置。"
    left_times = [12 + i / 10 for i in range(len(left))]
    right_times = [i / 3 for i in range(len(right))]
    result = _process_segments(monkeypatch, [(left, left_times), (right, right_times)], "file")

    assert result.text == result.text_accu == left + right, "Final lost text outside overlap"
    assert result.tokens == list(left + right)
    assert result.timestamps == left_times + [15 + t for t in right_times]


@pytest.mark.parametrize("offset,left_start,right_start", [
    (15, 16.12, 15.88),
    (3.5, 4.56, 4.44),
], ids=["cut-at-16", "cut-at-4_5"])
def test_file_final_keeps_one_copy_when_duplicate_starts_cross_cut(
    monkeypatch, offset, left_start, right_start,
):
    word = "确认"
    pieces = [([word], [left_start]), ([word], [right_start - offset])]
    result = _process_segments(monkeypatch, pieces, "file", second_offset=offset)

    assert result.text, "File final was empty even though both segments recognized the word"
    assert result.text == result.text_accu == word
    assert result.tokens == [word]
    assert result.timestamps in ([left_start], [right_start])


@pytest.mark.parametrize("left,right", [
    ("prior details to recall budget. end.", "budget. venue layout and next steps."),
    ("prior abcdefghijk", "abcdefghijk next"),
    ("prior ab", "ab next"),
], ids=["interior-match", "over-budget", "too-short"])
def test_untimed_merge_preserves_unanchored_text_and_logs(monkeypatch, caplog, left, right):
    monkeypatch.setattr(merge_logger, "propagate", True)
    caplog.set_level("DEBUG", logger=merge_logger.name)
    result = _process_segments(monkeypatch, [(left, []), (right, [])], "mic")

    assert result.text == result.text_accu == left + right
    assert any(record.getMessage() == "overlap-merge-unanchored" for record in caplog.records)
