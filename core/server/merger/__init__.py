# coding: utf-8
"""
文本与 Token 拼接算法子包

提供不同策略的识别结果合并功能。
"""

from core.logger import get_logger

logger = get_logger('server')

from .text_merger import merge_by_text
from .token_merger import merge_tokens_by_sequence_matcher
from .utils import (
    process_tokens_safely,
    tokens_to_text
)

__all__ = [
    'merge_by_text',
    'merge_tokens_by_sequence_matcher',
    'process_tokens_safely',
    'tokens_to_text',
]
