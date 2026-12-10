# coding: utf-8
"""段内线性插值对齐器：零推理开销的段级时间定位后端（CW_ALIGNER_BACKEND=interpolate）。

适用场景：下游只需要段落级时间定位（例如把 tokens/timestamps 聚合成 80~300 字的
大段落并渲染成视频字幕索引），不需要字级精度。这时串行 ForcedAligner 是长音频
端到端耗时的主要瓶颈，本后端用「按段内音频时长对字符线性插值」替代模型推理，
耗时归零。

契约（与 MLX / CUDA 推理后端对外输出结构完全一致）：

  - ``"".join(it.text for it in res.items) == text``：按字符切分，标点、空格与原样保留的
    纯空白也在内，不剥字、不重排，下游 ``"".join(tokens) == text_accu`` 校验逐字成立。
  - ``len(res.items) == len(text)``：每个字符一项，与 timestamps 长度天然相等。
  - 时间戳单调非降，且全部落在 ``[offset_sec, offset_sec + 本段音频时长]`` 内。
  - 只有空串返回空 items；非空文本（含纯空白）一律逐字符插值，绝不静默丢弃字符。

精度：≤30s 段内线性插值，字级时间误差约 ±1~2s；每个切点都按本段实际音频重新
计算，误差不跨段累积漂移（切点归零）。需要字级精度的场景请用 gguf/mlx/cuda。

依赖：仅标准库 + numpy（仅用于类型标注，不参与计算），无模型、无 GPU、无
llama.cpp 动态库，Linux/macOS/Windows 均可直接运行。
"""
from typing import Any, Optional

import numpy as np

from .aligner_reconcile import ForcedAlignItem, ForcedAlignResult
from .base import BaseAlignEngine

# 段内音频采样率：全链路固定 16kHz 单声道（见 docs/development/data-flow.md）
SAMPLE_RATE = 16000.0


class InterpolateAligner(BaseAlignEngine):
    """按段内音频时长做线性插值的对齐器（无状态、无外部资源）。"""

    def __init__(self, config: Any = None):
        super().__init__(config)

    def align(
        self,
        audio: np.ndarray,
        text: str,
        language: Optional[str] = None,
        offset_sec: float = 0.0,
        **kwargs
    ) -> ForcedAlignResult:
        """按字符线性分配段内时间戳，返回与推理后端同构的 ForcedAlignResult。

        仅空串返回空 items；非空文本（包括纯空白）逐字符插值，保证
        ``"".join(tokens) == text`` 逐字成立，不静默丢弃字符。

        language / kwargs 仅为保持与 BaseAlignEngine 子类签名一致：插值不依赖
        语种，也不读额外参数。
        """
        if not text:
            return ForcedAlignResult(items=[])

        # 本段音频时长；audio 缺失或长度为 0 时时长按 0 处理，所有时间戳即 offset_sec
        duration = (
            len(audio) / SAMPLE_RATE
            if (audio is not None and len(audio) > 0)
            else 0.0
        )
        chars = list(text)
        n = len(chars)
        items = [
            ForcedAlignItem(
                text=ch,
                start_time=offset_sec + duration * (i / n),
                end_time=offset_sec + duration * ((i + 1) / n),
            )
            for i, ch in enumerate(chars)
        ]
        return ForcedAlignResult(items=items)

    def cleanup(self):
        """释放资源：本后端不持有模型/显存/文件句柄，幂等空操作。"""
