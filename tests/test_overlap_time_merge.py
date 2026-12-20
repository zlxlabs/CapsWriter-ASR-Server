import asyncio
import json
from collections import Counter
from queue import Queue
from random import Random
from types import SimpleNamespace

import pytest

from core.server.connection.ws_send import ws_send
from core.server.merger import logger as merge_logger
from core.server.merger.overlap_merge import merge_overlapping_tokens
from core.server.schema import Task
from core.server.state import ServerState, TaskLifecycle, task_key_from_result
from core.server.worker import pipeline as pipeline_module
from sdk.capswriter_asr.client import _transcript
from sdk.capswriter_asr.outputs import write_srt
from tests.harness.fake_engine import ProgrammableFakeEngine


def _tagged(sides):
    return [
        [((side, index, text), t) for index, (text, t) in enumerate(tokens)]
        for side, tokens in enumerate(sides)
    ]


def test_window_exterior_is_conserved_with_multiplicity_and_order():
    rng = Random(156157)
    for trial in range(500):
        start = rng.randrange(-10, 11)
        end = start + (0 if trial % 4 == 0 else rng.randrange(1, 9))
        segments = []
        for side in range(2):
            tokens = [(rng.choice("abc"), rng.randrange(-12, 22)) for _ in range(rng.randrange(25))]
            tokens += [("s", start), ("e", end)]
            if trial % 4 == side + 1:
                tokens = []
            segments.append(sorted(tokens, key=lambda item: item[1]))
        left, right = _tagged(segments)
        merged = merge_overlapping_tokens(left, right, start, end, content_key=lambda token: token[2])
        assert Counter(merged) <= Counter(left + right)
        for side, original in enumerate((left, right)):
            assert [item for item in merged if item[0][0] == side and not start <= item[1] < end] == [
                item for item in original if not start <= item[1] < end
            ]
        if start == end or not left or not right:
            assert merged == left + right
        elif trial % 4 == 3:
            assert sum(token[2] == "s" for token, _ in merged) == 1


def test_unmatched_english_handoff_adds_space_to_token_stream():
    merged = merge_overlapping_tokens(
        [("end", 0.0)], [("and", 1.0)], 0.0, 0.0
    )
    assert [token for token, _ in merged] == ["end ", "and"]
    assert len(merged) == 2
    assert "".join(token for token, _ in merged) == "end and"


def test_unmatched_english_handoff_in_overlap_window_adds_space():
    merged = merge_overlapping_tokens(
        [("end", 1.0)], [("and", 1.1)], 0.0, 2.0
    )
    tokens, timestamps = zip(*merged)
    assert list(tokens) == ["end ", "and"]
    assert len(tokens) == len(timestamps)
    assert "".join(tokens) == "end and"
    assert merge_overlapping_tokens([("结束", 1.0)], [("然后", 1.1)], 0.0, 2.0) == [
        ("结束", 1.0), ("然后", 1.1)
    ]



def test_unmatched_repeated_english_word_keeps_word_boundary_space():
    merged = merge_overlapping_tokens(
        [("no", 1.0)], [("no", 1.3)], 0.0, 2.0
    )
    assert "".join(token for token, _ in merged) == "no no"


def test_sentence_punctuation_before_english_word_gets_space():
    merged = merge_overlapping_tokens(
        [("end.", 1.0)], [("and", 1.1)], 0.0, 2.0
    )


def test_window_merge_keeps_at_least_one_side_of_each_content():
    rng = Random(158)
    for _ in range(500):
        left, right = (
            sorted([(rng.choice("abcdef"), rng.randrange(-5, 25) / 10)
                    for _ in range(rng.randrange(12))], key=lambda item: item[1])
            for _ in range(2)
        )
        # 每份保留副本至多抵消一个对侧 token，因此计数不能低于任一侧。
        required = Counter(text for text, _ in left) | Counter(text for text, _ in right)
        actual = Counter(text.rstrip() for text, _ in merge_overlapping_tokens(left, right, 0, 2))
        assert required <= actual


def test_each_deleted_character_has_a_distinct_retained_witness_in_order():
    rng = Random(15602)
    for _ in range(200):
        a, b, c = rng.sample("abcdefgh", 3)
        start = rng.uniform(1, 1.25)
        pieces = [
            [(a, start), (b, start + 0.04), (" ", start + 0.08), (c * 2, start + 0.12)],
            [(b, start), (a, start + 0.04), ("\t", start + 0.08), (c, start + 0.12), (c, start + 0.16)],
        ]
        sides = _tagged(pieces)
        merged = merge_overlapping_tokens(*sides, 0, 3, content_key=lambda token: token[2])
        assert Counter(merged) <= Counter(sides[0] + sides[1])
        for side, original in enumerate(sides):
            kept = [item for item in merged if item[0][0] == side]
            assert kept == [item for item in original if item in merged]
            witnesses = iter("".join(token[2] for token, _ in merged if token[0] != side and token[2].strip()))
            for token, t in original:
                if (token, t) not in merged:
                    chars = "".join(token[2].split())
                    assert chars and all(char in witnesses for char in chars), "Missing ordered retained witness"
        assert sum(token[2].count(c) for token, _ in merged) == 2


def test_random_different_token_boundaries_keep_one_copy():
    rng = Random(15603)
    for _ in range(200):
        text = "".join(rng.sample("abcdefghijklmnop", rng.randrange(4, 17)))
        cuts = list(range(1, len(text)))
        left_cuts = set(rng.sample(cuts, rng.randrange(len(cuts) + 1)))
        right_cuts = left_cuts ^ set(rng.sample(cuts, rng.randrange(1, len(cuts) + 1)))
        sides = []
        for breaks, start in ((left_cuts, 3.0), (right_cuts, rng.uniform(3.0, 3.24))):
            edges = [0, *sorted(breaks), len(text)]
            sides.append([(text[i:j], start + i * 0.01) for i, j in zip(edges, edges[1:])])
        merged = merge_overlapping_tokens(*sides, 3, 4)
        assert "".join(token for token, _ in merged) == text, "Different cuts changed the copy count"
        assert Counter(merged) <= Counter(sides[0] + sides[1])


def test_both_unmatched_sides_stay_before_and_after_the_common_anchor():
    rng = Random(15604)
    for _ in range(200):
        a, b, c, d, anchor = rng.sample("abcdefgh", 5)
        t = rng.uniform(1.4, 1.6)
        left = [(a, t - 0.3), (anchor, t), (c, t + 0.05)]
        right = [(b, t + 0.1), (anchor, t + 0.2), (d, t + 0.3)]
        assert merge_overlapping_tokens(left, right, 0, 4) == [
            left[0], right[0], left[1], left[2], right[2],
        ]


def test_random_repeats_keep_ambiguous_occurrences_but_merge_unique_alignment():
    rng = Random(15605)
    for symbol in "哈!?":
        for _ in range(100):
            n = rng.randrange(3, 8)
            t = rng.uniform(0.9, 1.1)
            for extra in (0, rng.randrange(1, 4)):
                left = [("a", t - 0.3), *[(symbol, t + i * 0.01) for i in range(n)], ("b", t + 0.4)]
                right = [("a", t - 0.3), *[(symbol, t + 0.003 + i * 0.01) for i in range(n + extra)],
                         ("b", t + 0.4)]
                merged = merge_overlapping_tokens(left, right, 0, 4)
                expected = sorted(left[1:-1] + right[1:-1], key=lambda item: item[1]) if extra else left[1:-1]
                assert merged == [left[0], *expected, left[-1]], "Wrong unique or ambiguous repeat alignment"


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
    # 起点都在窗内；后续 token 距离远不是本 token 跨窗的证据。
    ([("wide", 4), ("after", 9)], [("wide", 4), ("new", 8)],
     (3, 7), [("wide", 4), ("new", 8), ("after", 9)]),
    # 同内容但相隔太远，不能确认是同一个词。
     ([('a', 5.2)], [('a', 5.8)], (3, 7), [('a ', 5.2), ('a', 5.8)]),
    # 近一些不打破等分竞争；两个左侧位置都能匹配右侧位置。
     ([("a", 5.6), ("a", 5.8)], [("a", 5.8)], (3, 7), [("a", 5.6), ("a ", 5.8), ("a", 5.8)]),
    # 目标是字符数而非块数：四字块胜过与之交叉的两个单字块。
    ([("abcd", 1), ("x", 1.05), ("y", 1.06)], [("x", 0.95), ("y", 0.96), ("abcd", 1)],
     (0, 2), [("x", 0.95), ("y", 0.96), ("abcd", 1), ("x", 1.05), ("y", 1.06)]),
    # 250 毫秒只约束块首，不能按后续 token 起点另加限制。
    ([("ab", 1), ("c", 1.65)], [("a", 1.25), ("bc", 1.3)], (1, 2), [("ab", 1), ("c", 1.65)]),
    # 不能借用末端窗外的字来凑出窗内块，也不能跨过独立的空白 token。
    ([("ab", 3.09)], [("a", 3.08), ("b", 3.11)], (3, 3.11), [("a", 3.08), ("ab", 3.09), ("b", 3.11)]),
    ([("ab", 3)], [("a", 3), (" ", 3.01), ("b", 3.02)],
     (3, 4), [("ab", 3), ("a", 3), (" ", 3.01), ("b", 3.02)]),
    # 一次合并后的序列可以有时间戳倒序；再合并也不能跳过中间的窗外 token。
    ([("a", 3), ("x", 4), ("b", 3.1)], [("ab", 3.1)],
     (3, 4), [("a", 3), ("ab", 3.1), ("x", 4), ("b", 3.1)]),
    # 即使对侧有邻近同词，窗外的 token 也不能参与配对。
    ([("a", 6.95)], [("other", 3), ("a", 7)], (3, 7), [("other", 3), ("a", 6.95), ("a", 7)]),
], ids=["nearest-common-gap", "no-matching-token", "short-tail", "different-token",
        "long-gap-is-not-duration", "far-apart", "ambiguous-one-to-one", "weighted-crossing",
        "block-start-tolerance", "split-at-window-end", "blank-is-a-barrier", "unsorted-window-barrier",
        "outside-not-a-pair"])
def test_time_handoff_keeps_whole_tokens(left, right, window, expected):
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


def test_file_final_preserves_the_only_space_before_next_word(monkeypatch):
    pieces = [(["we ", "go"], [15.1, 15.4]), (["go ", "home"], [0.5, 2.1])]
    result = _process_segments(monkeypatch, pieces, "file")

    assert result.is_final is True
    assert result.text == result.text_accu == "we go home"
    assert result.tokens == ["we ", "go ", "home"]
    assert result.timestamps == [15.1, 15.5, 17.1]


@pytest.mark.asyncio
async def test_file_final_websocket_payload_exports_positive_srt_cues(monkeypatch, tmp_path):
    pieces = [(["甲", "。", "后句"], [16.02, 16.04, 16.06]), (["甲", "。", "续"], [1.19, 1.22, 2.2])]
    result = _process_segments(monkeypatch, pieces, "file")
    state = ServerState(queue_out=Queue())
    state.tasks[task_key_from_result(result)] = TaskLifecycle(status="RUNNING")
    state.sockets["socket"] = object()
    outbound = state.out_queues["socket"] = asyncio.Queue()
    state.queue_out.put_nowait(result)
    state.queue_out.put_nowait(None)
    await asyncio.wait_for(ws_send(SimpleNamespace(state=state)), timeout=2)
    payload = json.loads(outbound.get_nowait())
    assert payload["type"] == "result" and payload["task_id"] == "overlap"
    assert payload["is_final"] is True
    assert payload["text"] == payload["text_accu"] == "甲。后句续"
    assert payload["tokens"] == ["甲", "。", "后句", "续"]
    assert payload["timestamps"] == [16.19, 16.22, 16.06, 17.2]

    target = tmp_path / "final.srt"
    write_srt(_transcript(payload), target)
    assert target.read_bytes().decode("utf-8") == (
        "1\n00:00:16,190 --> 00:00:16,220\n甲。\n\n"
        "2\n00:00:16,220 --> 00:00:17,700\n后句续\n"
    )


def test_sdk_srt_preserves_millisecond_positive_duration_after_rounding(tmp_path):
    transcript = _transcript({"text": "先。再续", "tokens": ["先", "。", "再", "续"],
                              "timestamps": [1.2346, 1.2348, 1.2349, 2.6789]})
    target = tmp_path / "same-millisecond.srt"
    write_srt(transcript, target)
    assert target.read_text(encoding="utf-8") == (
        "1\n00:00:01,235 --> 00:00:01,236\n先。\n\n"
        "2\n00:00:01,236 --> 00:00:03,179\n再续\n"
    )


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
