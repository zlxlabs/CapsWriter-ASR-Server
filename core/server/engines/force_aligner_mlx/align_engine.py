# coding: utf-8
"""原生 MLX 版 Qwen3-ForcedAligner 适配层。

推理委托给第三方 PyPI 包 mlx-qwen3-asr 的 ForcedAligner API，本层只做
「numpy 音频 + 原始文本 → 调 MLX 对齐 → 标点还原 → ForcedAlignResult」这一段，
其余（文件任务门控、tokens/timestamps 长度契约）由 ModelLoader / TaskPipeline
处理，与 GGUF 对齐器共用同一套上游消费接口。

与 force_aligner_gguf 的关键差异：
  - 数据结构独立定义（不导入 GGUF 包 / onnxruntime / llama，跨平台 CI 可单测）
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
import unicodedata
from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from ..base import BaseAlignEngine
from ..language import get_language, ENGINE_ALIGNER


@dataclass(frozen=True)
class ForcedAlignItem:
    """单个词/字符的对齐结果"""
    text: str
    start_time: float        # 单位：秒
    end_time: float          # 单位：秒


@dataclass
class ForcedAlignResult:
    """对齐结果标准化集合（与 TaskPipeline 消费接口一致）"""
    items: List[ForcedAlignItem]
    performance: Optional[dict] = None

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, idx) -> ForcedAlignItem:
        return self.items[idx]


@dataclass
class MLXAlignerConfig:
    """原生 MLX 对齐引擎配置。字段名须与 config_server.ForceAlignerMLXArgs 公开属性一致。"""
    model: str = "Qwen/Qwen3-ForcedAligner-0.6B"   # HF repo id 或本地模型目录
    dtype: Optional[str] = None                    # 'float16' / 'bfloat16' / None=库默认
    bits: int = 4                                  # 量化位数：4/8；0 = FP16 不量化


def _is_kept_char(ch: str) -> bool:
    """对齐器会保留的字符：字母/数字与撇号（其余视为标点/空白间隙）。"""
    if ch == "'":
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("L") or cat.startswith("N")


def _find_token_indices(text: str, target: str, start_index: int):
    """寻找包含 target 的最小区间，允许穿插标点/空白等非保留字符。"""
    target_len = len(target)
    if target_len == 0:
        return -1, -1

    txt_len = len(text)
    t_ptr = 0
    first_match = -1

    i = start_index
    while i < txt_len:
        ch = text[i]
        if ch == target[t_ptr]:
            if t_ptr == 0:
                first_match = i
            t_ptr += 1
            if t_ptr == target_len:
                return first_match, i + 1
        elif _is_kept_char(ch):
            if first_match != -1:
                # 发生了回退：当前字符破坏了部分匹配，从首匹配位重新开始
                i = first_match
                first_match = -1
                t_ptr = 0
        i += 1

    return -1, -1


def reconcile_aligned_items(original_text: str, items: List[ForcedAlignItem]) -> List[ForcedAlignItem]:
    """根据原始文本和干净的对齐项，重组包含标点/空白的时间戳序列。

    库的 align() 会剥掉标点只返回词/字时间戳；本函数按 original_text 逐字符
    扫回标点与空白间隙：前置标点/空白间隙挂 last_ts（首个字之前挂
    items[0].start_time，字间挂上一字的 end_time），末尾残余标点挂最后一个字
    的 end_time。正常情况下 "".join(text) == original_text 且时间戳单调非降。

    空 original_text 返回 []；items 为空时也返回 []（绝不伪造 0.0 假时间戳，
    让上游 TaskPipeline 按「对齐器未返回时间戳」显式 fail-fast）。
    """
    if not original_text:
        return []
    if not items:
        return []

    reconciled = []
    curr_ptr = 0
    last_ts = items[0].start_time

    for idx, item in enumerate(items):
        # 搜索当前 item.text 在 original_text 中的位置（跳过非保留字符）
        start_pos, end_pos = _find_token_indices(original_text, item.text, curr_ptr)

        if start_pos != -1:
            # 1. 处理间隙项（标点/空格），对齐到左侧字的结束
            if start_pos > curr_ptr:
                gap_text = original_text[curr_ptr:start_pos]
                # 间隙只允许标点/空白：出现保留字符（字母/数字/撤号）说明对齐器
                # 漏掉了正文，若打零时长时间戳会静默产出错误字幕，必须 fail-fast。
                if any(_is_kept_char(ch) for ch in gap_text):
                    raise RuntimeError(
                        f"对齐器漏掉原文中的正文字符（间隙含保留字符）: "
                        f"gap_text='{gap_text}', item='{item.text}', idx={idx}, "
                        f"curr_ptr={curr_ptr}, start_pos={start_pos}"
                    )
                reconciled.append(ForcedAlignItem(
                    text=gap_text,
                    start_time=last_ts,
                    end_time=last_ts,
                ))

            # 2. 对齐项使用原始文本中的形态（保留撇号等被 clean 掉的字符）
            matched_text = original_text[start_pos:end_pos]
            reconciled.append(ForcedAlignItem(
                text=matched_text,
                start_time=item.start_time,
                end_time=item.end_time,
            ))

            curr_ptr = end_pos
            last_ts = item.end_time
        else:
            # 严格 fail-fast：无法定位的 token 若静默保持原样，curr_ptr 不推进，
            # 末尾残余补齐会把未消费的原文整段重复拼进去，输出文本重复、
            # 静默破坏 "".join(tokens) == original_text 契约。上抛给
            # TaskPipeline/TaskHandler 按 inference_failed 显式处理。
            raise RuntimeError(
                f"对齐 token 无法在原文中定位: token='{item.text}', "
                f"index={idx}, curr_ptr={curr_ptr}, original_text='{original_text}'"
            )

    # 3. 处理末尾残余（标点/空格），挂最后一个字的 end_time；
    #    残余含保留字符说明对齐器漏掉了末尾正文，同样 fail-fast 拒绝。
    if curr_ptr < len(original_text):
        tail_text = original_text[curr_ptr:]
        if any(_is_kept_char(ch) for ch in tail_text):
            raise RuntimeError(
                f"对齐器漏掉原文末尾的正文字符（残余含保留字符）: "
                f"tail_text='{tail_text}', curr_ptr={curr_ptr}"
            )
        reconciled.append(ForcedAlignItem(
            text=tail_text,
            start_time=last_ts,
            end_time=last_ts,
        ))

    return reconciled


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

        converted = [
            ForcedAlignItem(
                text=it.text,
                start_time=float(it.start_time) + offset_sec,
                end_time=float(it.end_time) + offset_sec,
            )
            for it in raw_items
        ]
        return ForcedAlignResult(items=reconcile_aligned_items(text, converted))

    def cleanup(self):
        """释放资源"""
        self._aligner = None
        if 'mlx.core' in sys.modules:
            sys.modules['mlx.core'].clear_cache()
