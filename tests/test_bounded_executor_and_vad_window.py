# coding: utf-8
"""有界默认执行器与切点搜索窗字节切片的单元测试（卡 cw-261207-card4）。

覆盖两件事：
1. PcmSegmenter 切点吸附只向 cut_finder.find() 投递搜索窗字节片
   （起点 4.0s 网格向下对齐并预留 WARMUP_SEC 预热，终点帧对齐
   min(hi, total_sec)），且切点秒数与 confident 标志和全量缓冲调用
   逐位一致；覆盖 lo > WARMUP_SEC 与 lo ≤ WARMUP_SEC（起点钳到 0）
   两种边界。
2. SocketManager.start() 给事件循环挂载的默认执行器是有界
   ThreadPoolExecutor（thread_name_prefix="cw-io"，max_workers ≤ 8，
   不再是无界 SimpleDaemonExecutor），run_in_executor 实际落在 cw-io
   线程上，start() 退出后执行器已 shutdown。
"""
from __future__ import annotations

import asyncio
import os
import queue
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from concurrent.futures import ThreadPoolExecutor

from config_server import ServerConfig as Config
from core.constants import AudioFormat
from core.server.connection.segmenter import FRAME_SEC, FRAME_SAMPLES, WARMUP_SEC, CutFinder
from core.server.connection.server_manager import SocketManager
from core.server.segmenter import PcmSegmenter

SR = AudioFormat.SAMPLE_RATE
BPS = AudioFormat.BYTES_PER_SECOND
# 与 core/server/segmenter.py 一致：搜索窗起点向下对齐的 4.0s 网格
WINDOW_ALIGN_SAMPLES = FRAME_SAMPLES * 125


# ------------------------------------------------------- 切点搜索窗字节切片

def _synth_buffer(seconds: int) -> bytes:
    """合成 16k float32 PCM：4s 噪声"语音"与 1s 静音交替，含 ≥0.4s 可信静音段。"""
    rng = np.random.default_rng(7)
    out = np.zeros(seconds * SR, dtype='<f4')
    t = 0
    while t < seconds:
        speech = min(4, seconds - t)
        if speech:
            s = t * SR
            out[s:s + speech * SR] = rng.standard_normal(speech * SR).astype('<f4') * 0.3
            t += speech
        t += min(1, seconds - t)  # 1s 静音保持 0
    return out.tobytes()


class RecordingCutFinder:
    """记录 find() 收到的实参与返回值，再委托真实 CutFinder 打分。"""

    def __init__(self):
        self.real = CutFinder()
        self.calls = []

    def find(self, chunks, lo, hi, nominal):
        result = self.real.find(chunks, lo, hi, nominal)
        self.calls.append((chunks, lo, hi, nominal, result))
        return result


def _expected_window_bytes(buf_len: int, lo: float, hi: float, total: float):
    """复算搜索窗字节边界：起点 4.0s 网格向下对齐（覆盖 lo-WARMUP 预热），
    终点向上帧对齐 min(hi, total)。"""
    start_samples = (
        int(max(0.0, lo - WARMUP_SEC) * SR) // WINDOW_ALIGN_SAMPLES
    ) * WINDOW_ALIGN_SAMPLES
    end_samples = min(
        buf_len // AudioFormat.BYTES_PER_SAMPLE,
        -(-int(min(hi, total) * SR) // FRAME_SAMPLES) * FRAME_SAMPLES,
    )
    return start_samples * AudioFormat.BYTES_PER_SAMPLE, end_samples * AudioFormat.BYTES_PER_SAMPLE


@pytest.mark.parametrize(
    "nominal, search_before",
    [
        (10.0, 5.0),  # lo=5.0 > WARMUP_SEC，窗口起点落在缓冲中部
        (5.0, 4.0),   # lo=1.0 == WARMUP_SEC，起点被钳到 0（前缀切片）
    ],
)
def test_segmenter_slices_window_bytes_and_keeps_cut_identical(
    monkeypatch, nominal, search_before,
):
    monkeypatch.setattr(Config, "seg_vad_threshold", 0.15)
    monkeypatch.setattr(Config, "seg_min_quiet", 0.4)

    full = _synth_buffer(60)
    finder = RecordingCutFinder()
    seg = PcmSegmenter()
    seg.chunks = full
    seg.configure(
        cut_finder=finder,
        engine_segment_limit=None,
        cut_snap=True,
        search_before=search_before,
        search_after=5.0,
        max_cut=72.0,
    )

    segments = asyncio.run(
        seg.drain_ready(source="ws", nominal=nominal, overlap=1.0, is_final=False)
    )

    lo = max(nominal - search_before, min(nominal, 1.0))
    hi = nominal + 5.0
    # 60s 缓冲够长，drain 循环会连续下刀：每次 find 都以当前缓冲原点为
    # 坐标零点，逐次迭代均与全量缓冲语义等价；这里对首次调用（完整缓冲、
    # 原始坐标）做窗口与等价断言。
    assert len(finder.calls) == len(segments) >= 1
    chunks, lo_in, hi_in, nominal_in, (win_cut, win_confident) = finder.calls[0]

    start_byte, end_byte = _expected_window_bytes(len(full), lo, hi, 60.0)
    slice_start = start_byte / BPS
    # 投递的是缓冲 [start, end) 字节片而非整块：位置、内容、体量三重断言
    assert chunks == full[start_byte:end_byte]
    assert len(chunks) < len(full) // 2
    # find() 收到的是减去切片起点的局部坐标
    assert (lo_in, hi_in, nominal_in) == (
        lo - slice_start, hi - slice_start, nominal - slice_start,
    )
    # 切点与 confident 与全量缓冲直接调用真实 find() 语义等价：帧序号一致
    # （4.0s = 125 帧整数倍）、采样级下刀位置一致（_cut 按 round(cut*SR) 取样，
    # 加回起点的 ≤1ulp 浮点舍入差不影响）；浮点值本身允许帧内的平移舍入差。
    ref_cut, ref_confident = finder.real.find(full, lo, hi, nominal)
    assert win_confident == ref_confident
    assert round(win_cut / FRAME_SEC) == (
        round(ref_cut / FRAME_SEC) - round(slice_start / FRAME_SEC)
    )
    assert round((win_cut + slice_start) * SR) == round(ref_cut * SR)
    assert abs((win_cut + slice_start) - ref_cut) < FRAME_SEC / 2
    # 分段器实际下刀位置（段长反推采样点）与全量缓冲语义逐位一致
    stride_samples = len(segments[0].data) // AudioFormat.BYTES_PER_SAMPLE - round(1.0 * SR)
    assert stride_samples == round(ref_cut * SR)


# ------------------------------------------------- 有界默认执行器生命周期

def test_socket_manager_mounts_bounded_executor_and_shuts_down(monkeypatch):
    monkeypatch.setattr(Config, "addr", "127.0.0.1")
    monkeypatch.setattr(Config, "port", 0)

    async def main():
        loop = asyncio.get_running_loop()
        seen = []

        async def monitor():
            await loop.run_in_executor(
                None, lambda: seen.append(threading.current_thread().name)
            )

        # queue_out 留空：ws_send 卡在首欠 get(True, 1) 的 1s 超时轮询上，
        # monitor 的执行器探测（毫秒级）必然先完成 —— 消除竞态，确定性验出
        # 默认执行器上的真实落点。
        q = queue.Queue()
        app = SimpleNamespace(
            loop=loop,
            state=SimpleNamespace(queue_out=q),
            process_manager=SimpleNamespace(monitor=monitor),
        )
        manager = SocketManager(app)
        await manager.start()
        return manager, seen

    manager, seen = asyncio.run(main())
    executor = manager._executor
    # 精确类型断言：SimpleDaemonExecutor 是子类，type() 相等才证明换掉了它
    assert type(executor) is ThreadPoolExecutor
    assert executor._max_workers == min(8, (os.cpu_count() or 4) + 2)
    assert executor._max_workers <= 8
    # run_in_executor(None) 确实落在 cw-io 常驻线程上（默认执行器挂载生效）
    assert seen and all(name.startswith("cw-io") for name in seen)
    # start() 退出后在 finally 中已 shutdown
    assert executor._shutdown
