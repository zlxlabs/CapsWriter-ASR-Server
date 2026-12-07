# coding: utf-8
"""对齐器共享适配层：数据结构 + 标点还原（纯标准库，零第三方依赖）。

Qwen3-ForcedAligner 各推理后端（force_aligner_mlx / force_aligner_cuda）的
库级 align() 都会剥掉标点、只返回词/字时间戳；本模块提供两个后端共用的：

  - ForcedAlignItem / ForcedAlignResult：与 TaskPipeline 消费接口一致的数据结构
  - reconcile_aligned_items：按原始文本逐字符扫回标点与空白间隙，保证
    "".join(tokens) == text_accu 契约（含严格 fail-fast 的间隙/尾部保留字符校验）

纯标准库实现（dataclasses + unicodedata + typing），不导入任何推理后端，
跨平台 CI 可直接单测。
"""
import math
import unicodedata
from dataclasses import dataclass
from typing import List, Optional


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


def clamp_aligned_items(items: List[ForcedAlignItem], max_duration: float) -> List[ForcedAlignItem]:
    """把对齐项时间戳硬裁进 [0.0, max_duration]，返回新列表。

    背景：Qwen3-ForcedAligner 用 5000 类（0..400s，80ms 步长）分类头预测时间戳，
    不受输入分段音频时长约束；密集/重复文本下底层 align() 会吐出远超分段时长的
    时间戳。若直接叠加 offset_sec，越界时间戳既违反总时长契约，又会在
    overlap_merge 按时间归并时把本段文字交错插入后续数段正文。因此两个推理
    后端（CUDA / MLX）都在叠加 offset_sec 之前按当前分段音频时长裁剪。

    fail-fast 契约：max_duration 收到 bool、非数值、NaN/inf 或负数一律立即抛
    ValueError，绝不静默截断或回落默认值；items 内部数值由 float() 强转，
    非数值同样自然抛 ValueError 上抛。
    """
    if isinstance(max_duration, bool) or not isinstance(max_duration, (int, float)):
        raise ValueError(
            f"max_duration 必须是数值，当前值: {max_duration!r}"
        )
    limit = float(max_duration)
    if not math.isfinite(limit) or limit < 0.0:
        raise ValueError(
            f"max_duration 必须是有限非负数（当前分段音频时长秒数），当前值: {max_duration!r}"
        )
    if not items:
        return []
    clamped = []
    for item in items:
        # 先夹进 [0, limit]，再保证 start <= end：正常项零误差原样保留。
        start = min(max(float(item.start_time), 0.0), limit)
        end = min(max(float(item.end_time), start), limit)
        clamped.append(ForcedAlignItem(text=item.text, start_time=start, end_time=end))
    return clamped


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
