# coding: utf-8
"""CUDA 原生 PyTorch 版 Qwen3-ForcedAligner 适配层。

推理委托给官方 PyPI 包 qwen-asr 的 Qwen3ForcedAligner API，本层只做
「numpy 音频 + 原始文本 → 调 CUDA 对齐 → 标点还原 → ForcedAlignResult」这一段，
其余（文件任务门控、tokens/timestamps 长度契约）由 ModelLoader / TaskPipeline
处理，与 GGUF / MLX 对齐器共用同一套上游消费接口。

与 force_aligner_mlx 共享同一套数据结构与标点还原（aligner_reconcile）：
  - 库的 align() 会剥掉标点只返回词/字时间戳；reconcile_aligned_items 按
    原始文本逐字符扫回标点与空白间隙，保证 "".join(tokens) == text_accu 契约
  - items 为空时直接返回空结果，让 TaskPipeline 按「对齐器未返回时间戳」
    显式 fail-fast（绝不伪造 0.0 假时间戳）
  - 构造期即完成模型加载（from_pretrained），启动预检失败立即可见，
    不拖到首次请求

批量调用纪律（实测约束，非可调参数）：
  - 官方 qwen-asr 包的 Qwen3ForcedAligner.align() 在 bs>=4 变长批处理下实测
    产生 2.2s~4.4s 时间戳漂移；本适配器固定按 bs=1 单段调用，对外不暴露
    批大小开关。bs=1 已达 193× 实时（RTX 3060 12GB，277 段 15s+2s 素材
    1 小时仅 18.65s）且时间戳 0.0ms 偏差，吞吐完全够用。

设计约束（与 qwen_asr_mlx 引擎一致）：
  - torch / qwen-asr 仅 CUDA 部署需要 → 延迟导入，放在 __init__ 内，
    绝不在模块顶层导入，避免污染跨平台 CI 与其他平台的打包链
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
    clamp_aligned_items,
    reconcile_aligned_items,
)


@dataclass
class CUDAAlignerConfig:
    """CUDA 原生对齐引擎配置。字段名须与 config_server.ForceAlignerCUDAArgs 公开属性一致。"""
    model: str = "Qwen/Qwen3-ForcedAligner-0.6B"   # HF repo id 或本地模型目录
    dtype: str = "bfloat16"                        # 'bfloat16' / 'float16'
    device: str = "cuda:0"                         # torch device 字符串


class CUDAForceAligner(BaseAlignEngine):
    """
    CUDA 原生 Force-Aligner 适配器（NVIDIA GPU）。

    负责包装 qwen-asr 的 Qwen3ForcedAligner：补全精确时间戳、还原原始文本
    标点。构造期即完成加载，启动预检失败立即可见。
    """

    def __init__(self, config: CUDAAlignerConfig):
        super().__init__(config)
        # 严格配置校验必须在导入 torch 之前：非法配置立即报错，
        # 不依赖已装 torch，也不拖到模型加载/推理阶段才炸
        if not isinstance(config.model, str) or not config.model.strip():
            raise RuntimeError(
                f"cuda-aligner-invalid-config: model 必须是非空白字符串，当前值: {config.model!r}"
            )
        normalized_dtype = (config.dtype or "").strip().lower()
        # 权重 dtype 白名单：int32 等非权重浮点 dtype 也能通过 hasattr(torch, ...)，
        # 但直到推理阶段才炸，必须在启动预检期拒绝；空串同样拒绝，不静默放行
        if normalized_dtype not in {'bfloat16', 'float16'}:
            raise RuntimeError(
                f"cuda-aligner-invalid-config: dtype 必须是 bfloat16 或 float16，"
                f"当前值: {config.dtype!r}"
            )
        if not isinstance(config.device, str) or not config.device.strip():
            raise RuntimeError(
                f"cuda-aligner-invalid-config: device 必须是非空白字符串，当前值: {config.device!r}"
            )

        # 延迟导入：torch / qwen-asr 仅 CUDA 部署可用，绝不能在模块顶层 import，
        # 否则污染跨平台 CI 与其他平台的打包链。
        try:
            import torch
            from qwen_asr import Qwen3ForcedAligner
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "cuda-aligner-import-failed: 无法导入 torch / qwen_asr。"
                "CUDA 原生对齐引擎需要 NVIDIA GPU 环境，"
                "且需安装依赖：pip install torch qwen-asr accelerate。"
                f"\n原始错误：{e}"
            ) from e

        # hasattr 校验 + getattr 取 dtype（与 MLX 对齐器同一套白名单映射手法），
        # 用规范化后的名字，避免 " BF16 " 这类变体在 hasattr 处漏网
        if not hasattr(torch, normalized_dtype):
            raise RuntimeError(
                f"cuda-aligner-invalid-config: 当前 torch 无 dtype 属性 '{normalized_dtype}'"
            )
        torch_dtype = getattr(torch, normalized_dtype)

        # 构造期即完成加载：懒加载的库若拖到首次请求才失败，故障会晚几十分钟才暴露
        self._aligner = Qwen3ForcedAligner.from_pretrained(
            config.model, dtype=torch_dtype, device_map=config.device,
        )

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

        # 固定单段 bs=1 调用：官方包在 bs>=4 变长批处理下实测有 2.2s~4.4s
        # 时间戳漂移；bs=1 已达 193× 实时且时间戳 0ms 偏差，绝不批处理。
        batch_res = self._aligner.align(
            audio=[(np.asarray(audio, dtype=np.float32), 16000)],
            text=[text],
            language=[mapped or "Chinese"],
        )
        if not batch_res or not batch_res[0]:
            # 上游按「对齐器未返回时间戳」显式 fail-fast，这里绝不造假时间戳
            return ForcedAlignResult(items=[])

        # 底层用 5000 类（0..400s）分类头预测时间戳，不受本段音频时长约束；
        # 密集/重复文本下会吐出远超分段时长的时间戳，直接叠加 offset_sec 会
        # 越界并在 overlap_merge 归并时把本段文字交错插入后续段。先按本段
        # 音频时长（相对时间）硬裁，再叠加 offset_sec。
        seg_duration = len(audio) / 16000.0
        raw_converted = [
            ForcedAlignItem(
                text=it.text,
                start_time=float(it.start_time),
                end_time=float(it.end_time),
            )
            for it in batch_res[0]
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
        if 'torch' in sys.modules:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
