"""在已知重叠窗内对齐完整 token 块，只删除没有位置歧义的副本。"""

from collections.abc import Callable, Iterator, Sequence
from typing import TypeVar


Token = TypeVar("Token")
# 容差只约束块首的实测起点，不推算 token 内的字符时间。
_MAX_START_DELTA = 0.25


def _matching_block(left: list[str], right: list[str], i: int, j: int) -> tuple[int, int, int] | None:
    """在首次共同边界返回两侧排他终点和字符数；空键是障碍。"""
    a = b = size = 0
    while i < len(left) and j < len(right) and left[i] and right[j]:
        count = min(len(left[i]) - a, len(right[j]) - b)
        if left[i][a:a + count] != right[j][b:b + count]:
            break
        size += count
        a += count
        b += count
        left_boundary = a == len(left[i])
        right_boundary = b == len(right[j])
        if left_boundary and right_boundary:
            return i + 1, j + 1, size
        if left_boundary:
            i, a = i + 1, 0
        if right_boundary:
            j, b = j + 1, 0
    return None


def _common_blocks(left: list[tuple[str, float]], right: list[tuple[str, float]]) -> Iterator[tuple[int, int, int, int]]:
    """找出所有最大字符覆盖的对齐都采用的块（按原位置）。"""
    n, m = len(left), len(right)
    left_keys = [key for key, _ in left]
    right_keys = [key for key, _ in right]
    blocks = {}
    for i, (key, t) in enumerate(left):
        for j, (other_key, u) in enumerate(right):
            if key and other_key and abs(t - u) <= _MAX_START_DELTA:
                block = _matching_block(left_keys, right_keys, i, j)
                if block is not None:
                    blocks[i, j] = block
    if not blocks:
        return

    # 网格边：跳过任一侧 token，或同步走完一个候选块。先算每点的最优后缀：分数和路径数。
    score = [[0] * (m + 1) for _ in range(n + 1)]
    suffixes = [[1] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            edges = [(i + 1, j, 0), (i, j + 1, 0)]
            if (i, j) in blocks:
                edges.append(blocks[i, j])
            best = max(size + score[p][q] for p, q, size in edges)
            score[i][j] = best
            suffixes[i][j] = sum(suffixes[p][q] for p, q, size in edges if size + score[p][q] == best)

    # 只沿最优边传播前缀数。经过某块的完整路径数 = 前缀数 × 后缀数。
    # 同一组块可能有多种跳过次序，但每条路径是否经过某块只取决于块的位置。
    prefixes = [[0] * (m + 1) for _ in range(n + 1)]
    prefixes[0][0] = 1
    total = suffixes[0][0]
    for i in range(n):
        for j in range(m):
            count = prefixes[i][j]
            if not count:
                continue
            best = score[i][j]
            if best == score[i + 1][j]:
                prefixes[i + 1][j] += count
            if best == score[i][j + 1]:
                prefixes[i][j + 1] += count
            if (i, j) in blocks:
                p, q, size = blocks[i, j]
                if best == size + score[p][q]:
                    prefixes[p][q] += count
                    if count * suffixes[p][q] == total:
                        yield i, j, p, q


def _handoff(previous: Sequence[tuple[Token, float]], current: Sequence[tuple[Token, float]],
             start: float, end: float) -> float:
    # 相邻起点只用于估计共同间隙，不作为 token 的结束时间或裁切依据。
    spans = []
    for side in (previous, current):
        times = sorted({t for _, t in side})
        spans.extend((a, b) for a, b in zip(times, times[1:]) if a < end and b > start)
    occupied: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        # 相接而不相交的跨度之间允许交接。
        if occupied and a < occupied[-1][1]:
            occupied[-1] = (occupied[-1][0], max(b, occupied[-1][1]))
        else:
            occupied.append((a, b))

    midpoint = (start + end) / 2
    for a, b in occupied:
        if a < midpoint < b:
            # 两个边界等距时取后者，让前片在同样接近中点时保留原表示。
            return min((t for t in (a, b) if start <= t <= end),
                       key=lambda t: (abs(t - midpoint), -t), default=midpoint)
    return midpoint


def needs_word_space(left: str, right: str) -> bool:
    """判断两个片段的边界是否需要补 ASCII 词间空格。"""
    left = left.rstrip()
    right = right.lstrip()
    return bool(
        left and right
        and (
            (left[-1].isascii() and left[-1].isalnum())
            or left[-1] in ".!?,;:"
        )
        and right[0].isascii() and right[0].isalnum()
    )


def _append_word_boundary_space(
    previous: Sequence[tuple[Token, float]],
    current: Sequence[tuple[Token, float]],
    content_key: Callable[[Token], str],
) -> list[tuple[Token, float]]:
    """在无共同块的片段交接处把词间空格写入前片 token。"""
    result = list(previous)
    if not result or not current:
        return result
    left_token, left_time = result[-1]
    right_token, _ = current[0]
    left_text = content_key(left_token)
    right_text = content_key(right_token)
    if (
        not needs_word_space(left_text, right_text)
        or not isinstance(left_token, str)
    ):
        return result
    result[-1] = (left_token.rstrip() + " ", left_time)
    return result


def _merge_unmatched(
    previous: Sequence[tuple[Token, float]],
    current: Sequence[tuple[Token, float]],
    content_key: Callable[[Token], str],
) -> list[tuple[Token, float]]:
    merged: list[tuple[Token, float]] = []
    sides: list[tuple[str, int]] = []
    i = j = 0
    while i < len(previous) and j < len(current):
        if previous[i][1] <= current[j][1]:
            merged.append(previous[i])
            sides.append(("left", i))
            i += 1
        else:
            merged.append(current[j])
            sides.append(("right", j))
            j += 1
    while i < len(previous):
        merged.append(previous[i])
        sides.append(("left", i))
        i += 1
    while j < len(current):
        merged.append(current[j])
        sides.append(("right", j))
        j += 1

    for index, ((left_token, left_time), (right_token, _)) in enumerate(
        zip(merged, merged[1:])
    ):
        if (
            sides[index] != ("left", len(previous) - 1)
            or sides[index + 1] != ("right", 0)
            or left_time >= merged[index + 1][1]
        ):
            continue
        left_text = content_key(left_token)
        right_text = content_key(right_token)
        if (
            not needs_word_space(left_text, right_text)
            or not isinstance(left_token, str)
        ):
            return merged
        merged[index] = (left_token.rstrip() + " ", left_time)
        return merged
    return merged


def _merge_gap(left: Sequence[tuple[Token, float]], right: Sequence[tuple[Token, float]]) -> Iterator[tuple[Token, float]]:
    """按队首时间归并；即使某侧有时间倒序，也不改变其内部顺序。"""
    i = j = 0
    while i < len(left) and j < len(right):
        if left[i][1] <= right[j][1]:
            yield left[i]
            i += 1
        else:
            yield right[j]
            j += 1
    yield from left[i:]
    yield from right[j:]


def _select_blocks(
    chunks: list[tuple[Sequence[tuple[Token, float]], ...]],
    content_key: Callable[[Token], str],
) -> list[tuple[Token, float]]:
    # 相邻匹配块的择边互相影响。只对输出边界做线性后缀评分：
    # 先保住更多实际分隔，再尽量沿用交接择边（各组选项 0）。
    next_starts = [""]
    next_scores = [(0, 0)]
    decisions = []
    for options in reversed(chunks):
        starts, scores, choices = [], [], []
        for side, block in enumerate(options):
            starts.append(content_key(block[0][0])[:1])
            last = content_key(block[-1][0])[-1:]
            candidates = [
                (spaces + bool(last and first and (last.isspace() or first.isspace())),
                 handoffs + (side == 0))
                for first, (spaces, handoffs) in zip(next_starts, next_scores)
            ]
            choice = max(range(len(candidates)), key=candidates.__getitem__)
            scores.append(candidates[choice])
            choices.append(choice)
        decisions.append(choices)
        next_starts, next_scores = starts, scores

    result = []
    side = max(range(len(next_scores)), key=next_scores.__getitem__)
    for options, choices in zip(chunks, reversed(decisions)):
        result.extend(options[side])
        side = choices[side]
    return result


def merge_overlapping_tokens(
    previous: Sequence[tuple[Token, float]],
    current: Sequence[tuple[Token, float]],
    overlap_start: float,
    overlap_end: float,
    *,
    content_key: Callable[[Token], str] = str,
) -> list[tuple[Token, float]]:
    """按片内顺序合并全局时间 token；只有半开重叠窗内的共同块可去重。"""
    if (
        previous and current
        and isinstance(previous[-1][0], str)
        and content_key(previous[-1][0]) == content_key(current[0][0])
        and needs_word_space(
            content_key(previous[-1][0]), content_key(current[0][0])
        )
    ):
        return _append_word_boundary_space(previous, current, content_key) + list(current)
    if overlap_end <= overlap_start or not previous or not current:
        merged = list(previous) + list(current)
        if previous and current:
            spaced = _append_word_boundary_space(previous, current, content_key)
            merged = spaced + list(current)
        return merged

    def window(side: Sequence[tuple[Token, float]]) -> tuple[int, list[tuple[str, float]]]:
        indices = [i for i, (_, t) in enumerate(side) if overlap_start <= t < overlap_end]
        if not indices:
            return 0, []
        first, last = indices[0], indices[-1]
        # 已合并的片内可能有时间倒序；中间遇到窗外 token 时必须中断比较。
        keys = [("".join(content_key(token).split()) if overlap_start <= t < overlap_end else "", t)
                for token, t in side[first:last + 1]]
        return first, keys

    left_offset, left_keys = window(previous)
    right_offset, right_keys = window(current)
    cut = _handoff(previous, current, overlap_start, overlap_end)
    chunks: list[tuple[Sequence[tuple[Token, float]], ...]] = []
    p = q = 0
    has_common_block = False
    for i, j, i_end, j_end in _common_blocks(left_keys, right_keys):
        has_common_block = True
        i, i_end = i + left_offset, i_end + left_offset
        j, j_end = j + right_offset, j_end + right_offset
        gap = list(_merge_gap(previous[p:i], current[q:j]))
        if gap:
            chunks.append((gap,))
        # 用块首尾实测起点的中心选择交接优先侧；偏好冲突时保留前片。
        left_center = (previous[i][1] + previous[i_end - 1][1]) / 2
        right_center = (current[j][1] + current[j_end - 1][1]) / 2
        left, right = previous[i:i_end], current[j:j_end]
        chunks.append((right, left) if left_center >= cut and right_center >= cut else (left, right))
        p, q = i_end, j_end
    if not has_common_block:
        return _merge_unmatched(previous, current, content_key)
    tail = list(_merge_gap(previous[p:], current[q:]))
    if tail:
        chunks.append((tail,))
    return _select_blocks(chunks, content_key)
