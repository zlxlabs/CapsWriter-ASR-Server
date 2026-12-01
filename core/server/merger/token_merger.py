"""服务端 token 合并：把分片相对时间转换为共享算法使用的全局时间。"""

from .overlap_merge import merge_overlapping_tokens


def merge_tokens_by_sequence_matcher(
    prev_tokens: list[str],
    prev_timestamps: list[float],
    new_tokens: list[str],
    new_timestamps: list[float],
    offset: float,
    overlap: float,
    is_first_segment: bool = False,
) -> tuple[list[str], list[float]]:
    """沿用导出名称；仅配对重叠窗内内容相同、起点邻近的整 token。"""
    previous = list(zip(prev_tokens, prev_timestamps, strict=True))
    current = [(token, offset + t) for token, t in zip(new_tokens, new_timestamps, strict=True)]
    merged = current if is_first_segment else merge_overlapping_tokens(
        previous, current, offset, offset + overlap,
    )
    return [token for token, _ in merged], [start for _, start in merged]
