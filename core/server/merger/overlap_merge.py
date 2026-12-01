"""在已知重叠窗内配对完整 token，再按时间交接去重。"""

from collections.abc import Callable, Sequence
from operator import itemgetter
from typing import TypeVar


Token = TypeVar("Token")
# 仅把起点相差至多 250 毫秒的同内容 token 视作候选副本。
_MAX_START_DELTA = 0.25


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
    *,
    content_key: Callable[[Token], object] = lambda token: token,
) -> list[tuple[Token, float]]:
    """合并全局起点已排序的 token；仅删除半开重叠窗内已配对的副本。"""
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

    left_window, right_window = (
        [(i, content_key(token), start) for i, (token, start, _) in enumerate(side)
         if in_window(start)]
        for side in (left, right)
    )
    candidates = []
    for i, text, start in left_window:
        for j, other, other_start in right_window:
            delta = abs(start - other_start)
            if delta <= _MAX_START_DELTA and text == other:
                candidates.append((delta, i, j))

    def can_drop(start: float, end: float) -> bool:
        return end <= overlap_end and not start < cut < end

    paired_left, paired_right = set(), set()
    drop_left, drop_right = set(), set()
    # 最近起点优先，每个副本最多参与一对，不能用一个副本抵消多个 token。
    for _, i, j in sorted(candidates):
        if i in paired_left or j in paired_right:
            continue
        paired_left.add(i)
        paired_right.add(j)
        _, left_start, left_end = left[i]
        _, right_start, right_end = right[j]
        left_can_drop = can_drop(left_start, left_end)
        right_can_drop = can_drop(right_start, right_end)
        left_prefers_keep = (left_start + left_end) / 2 < cut
        right_prefers_keep = (right_start + right_end) / 2 >= cut
        # 跨界副本不能删；其余按交接点偏好。两边偏好相同则留前片，避免双删。
        if left_can_drop and (not right_can_drop or (right_prefers_keep and not left_prefers_keep)):
            drop_left.add(i)
        elif right_can_drop:
            drop_right.add(j)

    retained = [item for i, item in enumerate(previous) if i not in drop_left]
    retained.extend(item for j, item in enumerate(current) if j not in drop_right)
    # 同起点保留输入顺序，不重写时间戳。
    return sorted(retained, key=itemgetter(1))
