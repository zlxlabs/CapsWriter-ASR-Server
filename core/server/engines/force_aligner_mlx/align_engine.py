# coding: utf-8
"""原生 MLX 版 Qwen3-ForcedAligner 适配层。

推理委托给第三方 PyPI 包 mlx-qwen3-asr 的 ForcedAligner API，本层只做
「numpy 音频 + 原始文本 → 调 MLX 对齐 → 标点还原 → ForcedAlignResult」这一段，
其余（文件任务门控、tokens/timestamps 长度契约）由 ModelLoader / TaskPipeline
处理，与 GGUF / CUDA 对齐器共用同一套上游消费接口。

与 force_aligner_gguf / force_aligner_cuda 的关键差异：
  - 数据结构与标点还原由共享模块 aligner_reconcile 提供（本模块原样再导出，
    既有引用 100% 向后兼容，跨平台 CI 可单测）
  - 库的 align() 会剥掉标点只返回词/字时间戳；reconcile_aligned_items 按
    原始文本逐字符扫回标点与空白间隙，保证 "".join(tokens) == text_accu 契约
  - items 为空时直接返回空结果，让 TaskPipeline 按「对齐器未返回时间戳」
    显式 fail-fast（绝不伪造 0.0 假时间戳）
  - 构造期即完成模型加载与量化（_ensure_loaded + quantize_model + mx.eval），
    启动预检失败立即可见，不拖到首次请求

设计约束（与 qwen_asr_mlx 引擎一致）：
  - mlx / mlx-qwen3-asr 仅 Apple Silicon → 延迟导入，放在 __init__ 内
  - 加载期转换权重会暂存临时缓冲，构造末尾 mx.eval + mx.clear_cache 还回去
"""
import sys
from dataclasses import dataclass
from typing import Optional

import numpy as np

from ..base import BaseAlignEngine
from ..language import get_language, ENGINE_ALIGNER
from ..aligner_reconcile import (
    ForcedAlignItem,
    ForcedAlignResult,
    _is_kept_char,
    _find_token_indices,
    clamp_aligned_items,
    reconcile_aligned_items,
)

__all__ = [
    "ForcedAlignItem",
    "ForcedAlignResult",
    "MLXAlignerConfig",
    "MLXForceAligner",
    "_is_kept_char",
    "_find_token_indices",
    "clamp_aligned_items",
    "reconcile_aligned_items",
]


@dataclass
class MLXAlignerConfig:
    """原生 MLX 对齐引擎配置。字段名须与 config_server.ForceAlignerMLXArgs 公开属性一致。"""
    model: str = "Qwen/Qwen3-ForcedAligner-0.6B"   # HF repo id 或本地模型目录
    dtype: Optional[str] = None                    # 'float16' / 'bfloat16' / None=库默认
    bits: int = 4                                  # 量化位数：4/8；0 = FP16 不量化


class MLXForceAligner(BaseAlignEngine):
    """
    原生 MLX Force-Aligner 适配器（仅 Apple Silicon）。

    负责包装 mlx-qwen3-asr 的 ForcedAligner：补全精确时间戳、还原原始文本
    标点。构造期即完成加载与量化，启动预检失败立即可见。
    """

    def __init__(self, config: MLXAlignerConfig):
        super().__init__(config)
        # 量化位数必须在加载模型前就报错，不能拖到推理阶段
        if config.bits not in (0, 4, 8):
            raise ValueError(f"MLX 对齐器 bits 必须是 0、4 或 8，当前值: {config.bits}")

        # 延迟导入：mlx-qwen3-asr 仅 Apple Silicon 可用，
        # 绝不能在模块顶层 import，否则污染跨平台打包链。
        try:
            from mlx_qwen3_asr.forced_aligner import ForcedAligner
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "无法导入 mlx_qwen3_asr.forced_aligner。原生 MLX 对齐引擎仅支持 "
                "Apple Silicon (arm64 macOS)，且需安装依赖：pip install mlx mlx-qwen3-asr"
                "（见 requirements-server-macos.txt）。"
                f"\n原始错误：{e}"
            ) from e

        kwargs = {"model_path": config.model}
        # dtype 规范化（去首尾空白 + 小写）：编程直传 MLXAlignerConfig(dtype=" Float16 ")
        # 这类变体与 config_server 解析语义对齐；纯空白等同未设置（库默认）。
        normalized_dtype = (config.dtype or "").strip().lower()
        if normalized_dtype:
            # 权重 dtype 白名单：int32/bool_ 等非浮点 dtype 也能通过
            # hasattr(mx, ...)，但直到推理阶段才炸，必须在启动预检期拒绝。
            if normalized_dtype not in {'float16', 'bfloat16'}:
                raise RuntimeError(
                    f"无效的 dtype '{config.dtype}'，仅允许 float16 / bfloat16"
                )
            # ForcedAligner 期望 mx.Dtype 对象（与 QwenASRMLXEngine 同一套映射），
            # 用规范化后的名字映射，避免 " Float16 " 这类变体在 hasattr 处漏网。
            import mlx.core as mx
            if not hasattr(mx, normalized_dtype):
                raise RuntimeError(
                    f"无效的 dtype '{config.dtype}'，应为 mlx.core 支持的 dtype 名（如 float16 / bfloat16）"
                )
            kwargs["dtype"] = getattr(mx, normalized_dtype)

        self._aligner = ForcedAligner(**kwargs)
        # 启动预检即完成加载：懒加载的库若拖到首次请求才失败，故障会晚几十分钟才暴露
        self._aligner._ensure_loaded()

        backend = getattr(self._aligner, '_backend', None)
        model = getattr(backend, 'model', None)
        if model is not None:
            import mlx.core as mx
            if config.bits in (4, 8):
                from mlx_qwen3_asr.convert import quantize_model
                quantize_model(model, bits=config.bits, group_size=64)
            # 量化/加载期转换都会暂存临时缓冲；eval 落图 + 清缓存把显存还回去
            mx.eval(model.parameters())
            mx.clear_cache()

    def align(
        self,
        audio: np.ndarray,
        text: str,
        language: Optional[str] = None,
        offset_sec: float = 0.0,
        **kwargs
    ) -> ForcedAlignResult:
        """执行强制对齐，返回还原标点后的时间戳序列。"""
        if not text or not text.strip():
            return ForcedAlignResult(items=[])

        # 语言映射：统一代码 → Aligner 英文明称，默认中文
        mapped = get_language(ENGINE_ALIGNER, language) if language else None

        raw_items = self._aligner.align(audio.astype(np.float32), text, mapped or "Chinese")
        if not raw_items:
            # 上游按「对齐器未返回时间戳」显式 fail-fast，这里绝不造假时间戳
            return ForcedAlignResult(items=[])

        # 底层用 5000 类（0..400s）分类头预测时间戳，不受本段音频时长约束；
        # 密集/重复文本下会吐出远超分段时长的时间戳，直接叠加 offset_sec 会
        # 越界并在 overlap_merge 归并时把本段文字交错插入后续段。先按本段
        # 音频时长（相对时间）硬裁，再叠加 offset_sec。与 CUDA 后端同一套裁剪。
        seg_duration = len(audio) / 16000.0
        raw_converted = [
            ForcedAlignItem(
                text=it.text,
                start_time=float(it.start_time),
                end_time=float(it.end_time),
            )
            for it in raw_items
        ]
        shifted = [
            ForcedAlignItem(
                text=it.text,
                start_time=it.start_time + offset_sec,
                end_time=it.end_time + offset_sec,
            )
            for it in clamp_aligned_items(raw_converted, max_duration=seg_duration)
        ]
        return ForcedAlignResult(items=reconcile_aligned_items(text, shifted))

    def cleanup(self):
        """释放资源"""
        self._aligner = None
        if 'mlx.core' in sys.modules:
            sys.modules['mlx.core'].clear_cache()
