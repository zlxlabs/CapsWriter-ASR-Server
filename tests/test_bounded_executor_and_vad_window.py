# coding: utf-8
"""有界默认执行器与切点搜索会话锚点的单元测试（卡 cw-261207-card4，
卡 cw-261209-cardB 起整窗字节片改为增量会话）。

覆盖两件事：
1. PcmSegmenter 切点吸附的搜索会话锚定在与旧实现相同的切片起点
   （4.0s 网格向下对齐并预留 WARMUP_SEC 预热），且下刀位置与全量缓冲
   调用逐位一致；覆盖 lo > WARMUP_SEC 与 lo ≤ WARMUP_SEC（起点钳到 0）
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


class RecordingCutFinder(CutFinder):
    """记录每次 open_search 的锚点，打分委托真实 CutFinder。

    卡 B 起分段器不再整窗调用 find()，会话起点就是原来的切片起点。
    """

    def __init__(self):
        super().__init__()
        self.real = self
        self.opened = []

    def open_search(self, start_sample, mode):
        self.opened.append((start_sample, mode))
        return super().open_search(start_sample, mode)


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
    # 60s 缓冲够长，drain 循环会连续下刀：每段一个会话，首段的会话锚在
    # 完整缓冲的原始坐标上。
    assert len(finder.opened) == len(segments) >= 1
    start_sample, mode = finder.opened[0]

    start_byte, end_byte = _expected_window_bytes(len(full), lo, hi, 60.0)
    slice_start = start_byte / BPS
    # 会话起点与旧实现的切片起点一致，且只覆盖搜索窗而非整块缓冲
    assert start_sample * AudioFormat.BYTES_PER_SAMPLE == start_byte
    assert end_byte < len(full) // 2
    assert mode == 'vad'
    # 下刀位置与全量缓冲直接调用 find() 逐位一致（_cut 按 round(cut*SR) 取样）
    ref_cut, ref_confident = CutFinder.find(finder, full, lo, hi, nominal)
    assert ref_confident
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
            q.put(None)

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
