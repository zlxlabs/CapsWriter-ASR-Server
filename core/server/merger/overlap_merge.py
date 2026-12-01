"""两个片段的时间交接，不以文本相似度决定删到哪里。"""

from collections.abc import Sequence
from operator import itemgetter
from typing import TypeVar


Token = TypeVar("Token")


def _spans(tokens: Sequence[tuple[Token, float]]) -> list[tuple[Token, float, float]]:
    # 两个消费者都只提供起点。用下一不同起点作保守跨度，末组只有点时间。
    spans = []
    end = next_start = tokens[-1][1]
    for token, start in reversed(tokens):
        if start != next_start:
            end = max(start, next_start)
        spans.append((token, start, end))
        next_start = start
    return spans[::-1]


def merge_overlapping_tokens(
    previous: Sequence[tuple[Token, float]],
    current: Sequence[tuple[Token, float]],
    overlap_start: float,
    overlap_end: float,
) -> list[tuple[Token, float]]:
    """合并全局起点已排序的 token；仅允许删除落在半开重叠窗内的完整 token。"""
    if overlap_end <= overlap_start or not previous or not current:
        return [*previous, *current]

    def in_window(start: float) -> bool:
        return overlap_start <= start < overlap_end

    if not all(any(in_window(start) for _, start in side) for side in (previous, current)):
        # 任侧没有窗口内的识别证据，不替另一侧删字。
        return sorted([*previous, *current], key=itemgetter(1))

    left, right = _spans(previous), _spans(current)
    occupied: list[tuple[float, float]] = []
    for start, end in sorted(
        (start, end) for _, start, end in left + right
        if start < min(end, overlap_end) and end > overlap_start
    ):
        # 相接而不相交的跨度之间允许交接。
        if occupied and start < occupied[-1][1]:
            occupied[-1] = (occupied[-1][0], max(end, occupied[-1][1]))
        else:
            occupied.append((start, end))

    midpoint = (overlap_start + overlap_end) / 2
    cut = midpoint
    for start, end in occupied:
        if start < midpoint < end:
            cut = min(
                (edge for edge in (start, end) if overlap_start <= edge <= overlap_end),
                key=lambda edge: abs(edge - midpoint), default=midpoint,
            )
            break

    retained = []
    for is_left, side in ((True, left), (False, right)):
        for token, start, end in side:
            center = (start + end) / 2
            if (not in_window(start) or end > overlap_end or start < cut < end
                    or (center < cut) == is_left):
                retained.append((token, start))
    # 窗外和跨边界 token 可能来自两侧；同起点保留输入顺序，不重写时间戳。
    return sorted(retained, key=itemgetter(1))
