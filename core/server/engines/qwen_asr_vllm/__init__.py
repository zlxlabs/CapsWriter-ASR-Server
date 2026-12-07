# coding: utf-8
"""
qwen_asr_vllm: 通过独立 vLLM OpenAI 兼容 HTTP 侧车做 Qwen3-ASR 批解码。

本进程只发 HTTP，不加载 PyTorch / vLLM / CUDA。字级时间戳仍交外挂对齐器。
"""
from .. import logger  # noqa: F401
