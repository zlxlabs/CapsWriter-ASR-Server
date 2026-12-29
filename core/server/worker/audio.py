# coding: utf-8
"""
音频预处理模块

负责将原始音轨数据 (bytes) 转换为模型可用的采样数组 (numpy.float32)，
并处理时长累加等与信号处理相关的逻辑。
"""

import numpy as np
from typing import Optional
from core.server.schema import Task, Result


def decode_segment_samples(task: Task) -> tuple[Optional[np.ndarray], float]:
    """
    解码单段音频并计算本段时长增量（无状态，不读结果累计对象）

    Args:
        task: 识别任务对象

    Returns:
        (samples, duration_delta)：
        samples 为 float32 采样数组，空音频（少于 1600 采样点，约 0.1s @16kHz）
        时为 None；duration_delta 是本段对总时长的增量贡献（秒），最终片段的
        重叠部分也计入总时长。
    """
    # 1. 转换字节流为 float32 采样数组
    samples = np.frombuffer(task.data, dtype=np.float32)

    # 空音频防御：少于 1600 采样点（约 0.1s @16kHz）直接跳过
    if len(samples) < 1600:
        return None, 0.0

    # 2. 计算此片段的时长贡献（秒）
    # 公式：片段时长 - 重叠部分。如果是最终片段，重叠部分也计入总时长。
    duration = len(samples) / task.samplerate
    trailing = task.overlap if task.trailing_overlap is None else task.trailing_overlap
    delta = duration if task.is_final else duration - trailing
    return samples, delta


def process_audio_task(task: Task, result: Result) -> Optional[np.ndarray]:
    """
    处理音频片段任务并更新结果中的时长信息（既有累计入口，委托 decode_segment_samples）
    
    Args:
        task: 识别任务对象
        result: 识别结果对象
        
    Returns:
        samples: 转换后的 numpy 数组 (float32)，空音频时返回 None
    """
    samples, delta = decode_segment_samples(task)
    if samples is None:
        return None
    # 更新累积时长
    result.duration += delta
    return samples
