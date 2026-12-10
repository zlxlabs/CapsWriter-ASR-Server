"""服务端 token 合并：把分片相对时间转换为共享算法使用的全局时间。"""

import difflib

from core.constants import Punctuation

from .overlap_merge import merge_overlapping_tokens

# 边界窗口按重叠时长放大（每秒 10 个 token），至少 20 个以覆盖整句重复词。
_WINDOW_TOKENS_PER_SECOND = 10
_MIN_BOUNDARY_WINDOW = 20
# 锚点两侧允许残留的字符数：超出即视为远离切点的巧合重词。
_MAX_BOUNDARY_RESIDUE = 6


def _normalized_boundary(tokens: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """提取非标点非空白字符，并记录每个字符的 (token 下标, token 内下标)。"""
    chars: list[str] = []
    positions: list[tuple[int, int]] = []
    for i, token in enumerate(tokens):
        for j, char in enumerate(token):
            if char in Punctuation.ALL or char.isspace():
                continue
            chars.append(char)
            positions.append((i, j))
    return "".join(chars), positions


def _clamp_monotonic(timestamps: list[float], floor: float) -> list[float]:
    """下界钳制：floor 起，保证追加后的时间戳序列全局非降。"""
    clamped: list[float] = []
    for t in timestamps:
        floor = max(floor, t)
        clamped.append(floor)
    return clamped


def _find_boundary_anchor(prev_chars: str, new_chars: str) -> tuple[int, int, int] | None:
    """在切点两侧选文本重叠锚点 (前段起点, 后段起点, 字符数)；无合格锚点返回 None。

    锚点必须贴近切点（前段锚点后、后段锚点前的残留字符各不超过
    ``_MAX_BOUNDARY_RESIDUE``），且共享字符足够长，避免远处巧合重词删掉正文。
    """
    best: tuple[tuple[int, int], int, int, int] | None = None
    matcher = difflib.SequenceMatcher(None, prev_chars, new_chars, autojunk=False)
    for a, b, size in matcher.get_matching_blocks():
        prev_after = len(prev_chars) - (a + size)
        if not size or prev_after > _MAX_BOUNDARY_RESIDUE or b > _MAX_BOUNDARY_RESIDUE:
            continue
        if size < (2 if prev_after + b <= 2 else 3):
            continue
        score = (size, -(prev_after + b))
        if best is None or score > best[0]:
            best = (score, a, b, size)
    return None if best is None else best[1:]


def merge_tokens_by_text_overlap(
    prev_tokens: list[str],
    prev_timestamps: list[float],
    new_tokens: list[str],
    new_timestamps: list[float],
    offset: float,
    overlap: float,
) -> tuple[list[str], list[float]]:
    """近似时间戳下的合并：只在边界窗口内按文本重叠去重，绝不按时间戳交错归并。

    ``prev_timestamps`` 是全局时间，``new_timestamps`` 是段内相对时间（加 offset
    转全局）。窗口内找不到合格锚点（如静音切点）时直接拼接两段：宁可重复也
    不把前后段字符逐字交错。返回的 tokens/timestamps 等长且时间戳单调非降。
    """
    previous = list(zip(prev_tokens, prev_timestamps, strict=True))
    current = [(token, offset + t) for token, t in zip(new_tokens, new_timestamps, strict=True)]
    head, head_ts = [token for token, _ in previous], [t for _, t in previous]
    tail_tokens = [token for token, _ in current]
    if not previous or not current or overlap <= 0:
        floor = head_ts[-1] if head_ts else float('-inf')
        return head + tail_tokens, head_ts + _clamp_monotonic([t for _, t in current], floor)

    window = max(int(overlap * _WINDOW_TOKENS_PER_SECOND), _MIN_BOUNDARY_WINDOW)
    prev_window_start = max(len(previous) - window, 0)
    prev_chars, prev_positions = _normalized_boundary(prev_tokens[prev_window_start:])
    new_chars, new_positions = _normalized_boundary(new_tokens[:window])
    anchor = _find_boundary_anchor(prev_chars, new_chars) if prev_chars and new_chars else None
    if anchor is None:
        return head + tail_tokens, head_ts + _clamp_monotonic([t for _, t in current], head_ts[-1])

    a, b, size = anchor
    prev_token, prev_char = prev_positions[a + size - 1]
    new_token, new_char = new_positions[b + size - 1]
    prev_token += prev_window_start

    # 前段保留到锚点末字符，裁去锚点后的残尾（通常是段末标点）。
    tokens = head[:prev_token] + [prev_tokens[prev_token][:prev_char + 1]]
    timestamps = head_ts[:prev_token] + [previous[prev_token][1]]

    # 后段从锚点末字符之后续接，保留紧随其后的标点与正文。
    kept_tokens, kept_timestamps = [], []
    remainder = new_tokens[new_token][new_char + 1:]
    if remainder:
        kept_tokens.append(remainder)
        kept_timestamps.append(new_timestamps[new_token])
    kept_tokens.extend(new_tokens[new_token + 1:])
    kept_timestamps.extend(new_timestamps[new_token + 1:])
    return tokens + kept_tokens, timestamps + _clamp_monotonic(
        [offset + t for t in kept_timestamps], timestamps[-1],
    )


def merge_tokens_by_sequence_matcher(
    prev_tokens: list[str],
    prev_timestamps: list[float],
    new_tokens: list[str],
    new_timestamps: list[float],
    offset: float,
    overlap: float,
    is_first_segment: bool = False,
    approximate_timestamps: bool = False,
) -> tuple[list[str], list[float]]:
    """沿用导出名称；按重叠窗内无歧义的完整 token 块去重。

    ``approximate_timestamps=True`` 用于时间戳只有 ±1~2s 精度的后端（线性插值
    对齐）：此时精确块对齐找不到共同块会退化到按时间戳交错归并，改为纯文本
    边界重叠去重。默认 False 保持既有精确时间戳路径不变。
    """
    previous = list(zip(prev_tokens, prev_timestamps, strict=True))
    current = [(token, offset + t) for token, t in zip(new_tokens, new_timestamps, strict=True)]
    if approximate_timestamps and not is_first_segment:
        return merge_tokens_by_text_overlap(
            prev_tokens, prev_timestamps, new_tokens, new_timestamps, offset, overlap,
        )
    merged = current if is_first_segment else merge_overlapping_tokens(
        previous, current, offset, offset + overlap,
    )
    return [token for token, _ in merged], [start for _, start in merged]
