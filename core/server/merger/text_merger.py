"""没有真实时间戳时，用受重叠时长预算约束的端点匹配拼接。"""

from core.constants import Punctuation
from core.logger import get_logger

logger = get_logger('server')


def merge_by_text(prev_text: str, new_text: str, overlap: float) -> str:
    """只删除后段匹配的前缀，不从前段裁掉任何字符。"""
    if not prev_text or not new_text or overlap <= 0:
        return prev_text + new_text

    budget = int(overlap * 5)  # 无时间戳时，每秒至多估计 5 个字符。
    for trailing in range(3):
        # 前段末尾可容忍最多两个标点，但不删除它们；正文必须贴到两端。
        if trailing and (trailing >= len(prev_text) or prev_text[-trailing] not in Punctuation.ALL):
            break
        end = len(prev_text) - trailing
        for size in range(min(budget - trailing, end, len(new_text)), 2, -1):
            if prev_text[end - size:end] == new_text[:size]:
                return prev_text + new_text[size:]

    logger.debug("overlap-merge-unanchored")
    return prev_text + new_text
