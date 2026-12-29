# coding: utf-8
"""切点搜索增量会话的逐位等价与生命周期测试（卡 cw-261209-cardB，issue #209）。

根因：文件转录找不到静音切点时，旧实现每到约 1 秒新音频就对整个
[lo, hi] 窗口从零重跑 VAD，同一段的分数被重算约 40 次。新实现每段持有一个
搜索会话，只推理新到的帧，每轮在缓存分数上重跑 pick_cut。

本文件锁死四件事：
1. 逐位等价：对同一音频、同一 append 分块序列，新实现与本文件保留的旧实现
   副本（`_legacy_find` / `_LegacySegmenter`，逐字复制自本卡 base 79fb251 的
   `CutFinder.find` 与 `PcmSegmenter._drain_with_cut_snap`）输出的
   `(offset, is_final)` 序列完全相同；仅可信静音段移除旧版尾部重叠。不能拿
   改造后的 find 当参照。
2. 复杂度：#209 场景（无缝隙、一直延长到 max_cut）下，每段 `frames_computed`
   ≤ 该段最终窗口帧数 + 预热帧数，即每帧每段只推理一次。
3. 生命周期：`_cut`、`reset`、`chunks` 赋值后会话已丢弃；下一段从新的
   切片起点冷启动，不复用上一段的流状态。
4. 在途断言：同一会话已有推理在执行时再次推进必须抛错，不吞、不排队。

音频覆盖四类：有 ≥0.4s 静音缝隙；无缝隙触发长时间延长；
lo ≤ WARMUP_SEC 的起点边界；走 is_final 尾部 drain。每类在 VAD（真实
silero 模型）与 RMS（强制 VAD 不可用）两种模式下都跑，append 分块至少
有 1 秒与非整帧大小两种。
"""
from __future__ import annotations

import asyncio
import threading
from typing import List, Tuple

import numpy as np
import pytest

from config_server import ModelPaths, ServerConfig as Config
from core.constants import AudioFormat
from core.server.connection.segmenter import (
    FRAME_SAMPLES, WARMUP_SEC, CutFinder, pick_cut,
)
from core.server.segmenter import PcmSegment, PcmSegmenter

SR = AudioFormat.SAMPLE_RATE
BPS = AudioFormat.BYTES_PER_SECOND
# 仅用于冻结旧实现参照和原有的推理上限，不是当前会话锚点。
_LEGACY_WINDOW_SAMPLES = FRAME_SAMPLES * 125


# --------------------------------------------------------------- 旧实现参照
#
# 以下两份逐字复制自本卡 base（79fb251，卡 A 合入点）的实现：
#   CutFinder.find                       ← core/server/connection/segmenter.py
#   PcmSegmenter._drain_with_cut_snap / _cut ← core/server/segmenter.py
# 改造后的 CutFinder.find 不得当参照：它自己也要改成会话实现。

def _legacy_find(self, chunks, lo, hi, nominal):
    """base 上 CutFinder.find 的逐字副本：每次从零推理 [lo-预热, hi] 整窗。"""
    samples = np.frombuffer(chunks, dtype='<f4')
    total_sec = len(samples) / AudioFormat.SAMPLE_RATE
    hi = min(hi, total_sec)
    if hi <= lo:
        return min(nominal, total_sec), False

    # 只分析 [lo - 预热, hi] 区域，避免对整个缓冲做无谓推理
    vad = self._get_vad()
    warmup = WARMUP_SEC if vad else 0.0
    region_start = max(0.0, lo - warmup)
    start_idx = int(region_start * AudioFormat.SAMPLE_RATE)
    end_idx = min(len(samples), int(hi * AudioFormat.SAMPLE_RATE))
    region = samples[start_idx:end_idx]
    region_start = start_idx / AudioFormat.SAMPLE_RATE   # 按实际截取修正

    if vad is not None:
        scores = vad.probs(region)
        threshold = Config.seg_vad_threshold
    else:
        scores, threshold = self._rms_scores(region)

    return pick_cut(
        scores, region_start, lo, hi, nominal,
        threshold=threshold, min_quiet=Config.seg_min_quiet,
    )


class _LegacyCutFinder(CutFinder):
    """旧实现的切点搜索：复用真实模型加载，打分逻辑走上面的副本。"""

    def find(self, chunks, lo, hi, nominal):
        return _legacy_find(self, chunks, lo, hi, nominal)


class _LegacySegmenter(PcmSegmenter):
    """base 上 PcmSegmenter 的切点吸附路径副本：每轮对 4.0s 网格字节片
    从零调用 cut_finder.find，另记录实际下刀的可信标志作为去重参照。"""

    def __init__(self):
        super().__init__()
        self.confidences = []

    async def _drain_with_cut_snap(
        self,
        *,
        source: str,
        nominal: float,
        overlap: float,
        is_final: bool,
    ):
        if self.cut_finder is None:
            raise RuntimeError('启用切点吸附时必须提供 CutFinder')
        w_before, w_after = self.search_before, self.search_after
        max_cut = max(self.max_cut, nominal + w_after)
        lo = max(nominal - w_before, min(nominal, 1.0))
        limit = self.engine_segment_limit
        final_limit = limit if limit is not None else max_cut + overlap
        loop = asyncio.get_running_loop()
        segments = []

        while True:
            if is_final:
                if self.duration <= final_limit:
                    return segments
            elif self.duration < nominal + w_after + overlap:
                return segments

            if source == 'file':
                hi = min(self.duration - overlap, max_cut)
                if not is_final and hi < max_cut and hi <= self.search_to:
                    return segments
            else:
                hi = nominal + w_after

            # 只投递搜索窗字节：起点向下对齐到 4.0s 网格并预留 WARMUP_SEC
            # 预热，终点帧对齐到 min(hi, total_sec)；lo/hi/nominal 平移到
            # 切片局部坐标，返回切点再加回起点，切点与可信标志与全量
            # 缓冲调用逐位一致。
            window_hi = min(hi, self.duration)
            start_samples = (
                int(max(0.0, lo - WARMUP_SEC) * AudioFormat.SAMPLE_RATE)
                // _LEGACY_WINDOW_SAMPLES
            ) * _LEGACY_WINDOW_SAMPLES
            end_samples = min(
                len(self._chunks) // AudioFormat.BYTES_PER_SAMPLE,
                -(-int(window_hi * AudioFormat.SAMPLE_RATE) // FRAME_SAMPLES)
                * FRAME_SAMPLES,
            )
            start_byte = start_samples * AudioFormat.BYTES_PER_SAMPLE
            end_byte = end_samples * AudioFormat.BYTES_PER_SAMPLE
            slice_start = start_byte / AudioFormat.BYTES_PER_SECOND
            cut, confident = await loop.run_in_executor(
                None,
                self.cut_finder.find,
                bytes(self._chunks[start_byte:end_byte]),
                lo - slice_start,
                hi - slice_start,
                nominal - slice_start,
            )
            cut += slice_start
            if (
                not is_final
                and not confident
                and source == 'file'
                and hi < max_cut
            ):
                self.search_to = hi
                return segments
            self.search_to = 0.0
            self.confidences.append(confident)
            segments.append(self._cut(cut, overlap))

    def _cut(self, cut: float, overlap: float) -> PcmSegment:
        stride_samples = round(cut * AudioFormat.SAMPLE_RATE)
        overlap_samples = round(overlap * AudioFormat.SAMPLE_RATE)
        stride_bytes = stride_samples * AudioFormat.BYTES_PER_SAMPLE
        segment_bytes = (stride_samples + overlap_samples) * AudioFormat.BYTES_PER_SAMPLE
        segment_data = bytes(self._chunks[:segment_bytes])
        self._assert_within_limit(segment_data)
        segment = PcmSegment(
            data=segment_data,
            offset=self.offset,
            overlap=overlap,
            is_final=False,
        )
        del self._chunks[:stride_bytes]
        self.offset += stride_bytes / AudioFormat.BYTES_PER_SECOND
        return segment


# ------------------------------------------------------------------- 音频

def _vad_available() -> bool:
    if not ModelPaths.silero_vad_model.exists():
        return False
    try:
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


def _skip_without_vad(mode: str) -> None:
    if mode == 'vad' and not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')


def _audio_with_gaps(total_sec: float, seed: int = 7) -> np.ndarray:
    """4s 噪声语音与 1s 静音交替，每段静音 ≥ 0.4s，可信切点稳定存在。"""
    rng = np.random.default_rng(seed)
    n = int(total_sec * SR)
    out = np.zeros(n, dtype='<f4')
    t = 0.0
    while t < total_sec:
        speech = min(4.0, total_sec - t)
        if speech > 0:
            s = int(t * SR)
            count = int(speech * SR)
            out[s:s + count] = rng.standard_normal(count).astype('<f4') * 0.3
            t += speech
        t += min(1.0, total_sec - t)
    return out


def _audio_no_gap(total_sec: float, seed: int = 11) -> np.ndarray:
    """全程持续噪声，没有静音缝隙。

    注意：silero 把白噪声判成静音（人声概率约 0.003），这段音频只对
    RMS 模式复现 #209 的长时间延长；VAD 模式请用 `_audio_continuous_speech`。
    """
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(total_sec * SR)) * 0.3).astype('<f4')


def _audio_continuous_speech(total_sec: float) -> np.ndarray:
    """谐波叠音加 6Hz 音节包络：silero 全程报人声，最长静音为 0。

    这是 VAD 模式下复现 #209 的音频。白噪声不行——silero 对白噪声的
    人声概率远低于阈值 0.15，会被当成整段静音直接下刀，延长搜索
    根本不发生。包络每秒过零约 12 次，但过零只占一个采样，构不成
    ≥0.4s 的静音段。
    """
    n = int(total_sec * SR)
    t = np.arange(n) / SR
    sig = np.zeros(n)
    env = np.abs(np.sin(2 * np.pi * 6 * t)) ** 0.6
    for k in range(1, 6):
        sig += np.sin(2 * np.pi * 120 * k * t) / k
    out = sig * env
    return (out / np.max(np.abs(out)) * 0.5).astype('<f4')


def _chunk_bytes(audio: np.ndarray, chunk_samples: int) -> List[bytes]:
    """按固定采样数切分（最后一块允许更短）。"""
    raw = audio.tobytes()
    step = chunk_samples * AudioFormat.BYTES_PER_SAMPLE
    return [raw[i:i + step] for i in range(0, len(raw), step)]


def _new_finder(mode: str) -> CutFinder:
    """mode='vad' 走真实 silero；mode='rms' 强制降级为 RMS 能量。"""
    finder = CutFinder()
    if mode == 'rms':
        finder._vad_failed = True
    return finder


def _legacy_finder(mode: str) -> _LegacyCutFinder:
    finder = _LegacyCutFinder()
    if mode == 'rms':
        finder._vad_failed = True
    return finder


def _configure(segmenter, finder, *, search_before, search_after, max_cut):
    segmenter.configure(
        cut_finder=finder,
        engine_segment_limit=None,
        cut_snap=True,
        search_before=search_before,
        search_after=search_after,
        max_cut=max_cut,
    )


def _drive(segmenter_cls, finder, audio, chunk_samples, *,
           source, nominal, overlap, search_before, search_after, max_cut,
           final: bool):
    """按分块逐次 append 并 drain，收齐全部段。

    final=False 时不发末帧；final=True 时最后一次 drain 带 is_final，再取
    final_segment，与生产入口（ws_recv / http_file_runner）的收尾方式一致。
    返回 (segments, segmenter, per_segment_frames)：每次下刀后立刻读取该段
    搜索会话的实算帧数（旧实现没有会话，该列表为空）。
    """
    async def run():
        segmenter = segmenter_cls()
        _configure(
            segmenter, finder,
            search_before=search_before, search_after=search_after, max_cut=max_cut,
        )
        produced = []
        counts = []
        chunks = _chunk_bytes(audio, chunk_samples)
        for index, chunk in enumerate(chunks):
            segmenter.append(chunk)
            last = final and index == len(chunks) - 1
            segments = await segmenter.drain_ready(
                source=source, nominal=nominal, overlap=overlap, is_final=last,
            )
            for _segment in segments:
                session = getattr(segmenter, 'last_search', None)
                if session is not None:
                    counts.append(session.frames_computed)
            produced.extend(segments)
            if last:
                produced.append(segmenter.final_segment(overlap))
        return produced, segmenter, counts

    return asyncio.run(run())


def _signature(segments) -> List[Tuple[float, int, bool]]:
    return [(s.offset, len(s.data), s.is_final) for s in segments]


def _compare(mode, audio, chunk_samples, **drive_kwargs):
    """Compare against old PCM, removing only the tail at independently scored quiet cuts."""
    legacy, reference, _ = _drive(
        _LegacySegmenter, _legacy_finder(mode), audio, chunk_samples, **drive_kwargs,
    )
    fresh, segmenter, counts = _drive(
        PcmSegmenter, _new_finder(mode), audio, chunk_samples, **drive_kwargs,
    )
    overlap = drive_kwargs['overlap']
    overlap_bytes = round(overlap * SR) * AudioFormat.BYTES_PER_SAMPLE
    leading = 0.0
    confidences = reference.confidences + ([False] if drive_kwargs['final'] else [])
    for old, new, confident in zip(legacy, fresh, confidences, strict=True):
        trim = overlap_bytes if confident else 0
        assert new.data == old.data[:len(old.data) - trim]
        assert (new.offset, new.is_final) == (old.offset, old.is_final)
        assert new.overlap == leading
        leading = 0.0 if confident or old.is_final else overlap_bytes / BPS
        assert new.trailing_overlap == leading
    return fresh, segmenter, counts


# ------------------------------------------------------------- 逐位等价

# 分块粒度：1 秒整数秒，以及非整帧的 1000 采样（1000 不是 512 的整数倍）
CHUNK_CASES = [SR, 1000]


@pytest.mark.parametrize('mode', ['vad', 'rms'])
@pytest.mark.parametrize('chunk_samples', CHUNK_CASES)
def test_gap_audio_matches_legacy(mode, chunk_samples):
    """有 ≥0.4s 静音缝隙：切点与旧实现一致，但不再重复尾部 PCM。"""
    _skip_without_vad(mode)
    fresh, _, _ = _compare(
        mode, _audio_with_gaps(40.0), chunk_samples,
        source='file', nominal=15.0, overlap=1.0,
        search_before=5.0, search_after=5.0, max_cut=72.0, final=False,
    )
    assert any(not s.is_final and s.trailing_overlap == 0.0 for s in fresh)


def _extension_audio(mode: str) -> np.ndarray:
    """能触发「找不到可信断点、一直延长到 max_cut」的音频。

    VAD 把白噪声判成静音，必须用持续人声；RMS 对持续人声的谐波过零
    敏感，必须用白噪声。两种模式各用自己能卡住的音频。
    """
    if mode == 'vad':
        return _audio_continuous_speech(26.0)
    return _audio_no_gap(26.0)


@pytest.mark.parametrize('mode', ['vad', 'rms'])
@pytest.mark.parametrize('chunk_samples', CHUNK_CASES)
def test_no_gap_extension_matches_legacy(mode, chunk_samples):
    """无缝隙：触发长时间延长直到 max_cut（复现 #209），段序列与旧实现逐位相同。"""
    _skip_without_vad(mode)
    # 缩小的搜索窗参数：语义与生产一致（先小窗、找不到就扩到 max_cut），
    # 但音频短，远程跑得动。
    fresh, segmenter, _ = _compare(
        mode, _extension_audio(mode), chunk_samples,
        source='file', nominal=6.0, overlap=1.0,
        search_before=2.0, search_after=2.0, max_cut=12.0, final=False,
    )
    assert any(not s.is_final for s in fresh)
    assert segmenter.last_search.extensions > 0


@pytest.mark.parametrize('mode', ['vad', 'rms'])
@pytest.mark.parametrize('source, final', [('file', False), ('mic', False), ('file', True)])
def test_direct_forced_cut_does_not_count_as_extension(mode, source, final):
    """首块已达强切条件，未等待下一块时次数为零。"""
    _skip_without_vad(mode)
    audio = _extension_audio(mode)[:9 * SR + 7]
    fresh, segmenter, _ = _compare(
        mode, audio, len(audio), source=source, nominal=6.0, overlap=1.0,
        search_before=2.0, search_after=2.0, max_cut=12.0 if source == 'mic' else 8.0,
        final=final,
    )
    assert sum(not s.is_final for s in fresh) == 1
    assert segmenter.last_search.extensions == 0


def test_empty_rms_window_counts_as_extension():
    """首轮 lo == hi 没有分数，但确实等待了下一块。"""
    fresh, segmenter, _ = _compare(
        'rms', _audio_no_gap(9.0), 7 * SR,
        source='file', nominal=6.0, overlap=1.0,
        search_before=0.0, search_after=0.0, max_cut=8.0, final=False,
    )
    assert len(fresh) == 1
    assert segmenter.last_search.extensions == 1


@pytest.mark.parametrize('mode', ['vad', 'rms'])
@pytest.mark.parametrize('chunk_samples', CHUNK_CASES)
def test_warmup_boundary_matches_legacy(mode, chunk_samples):
    """lo ≤ WARMUP_SEC 的起点边界（nominal=5，lo=1.0）：切片起点钳到 0。"""
    _skip_without_vad(mode)
    _compare(
        mode, _audio_with_gaps(30.0, seed=13), chunk_samples,
        source='file', nominal=5.0, overlap=0.5,
        search_before=4.0, search_after=2.0, max_cut=20.0, final=False,
    )


@pytest.mark.parametrize('mode', ['vad', 'rms'])
@pytest.mark.parametrize('chunk_samples', CHUNK_CASES)
def test_final_drain_matches_legacy(mode, chunk_samples):
    """is_final 尾部 drain：同一会话上继续扩窗到尾部，再交 final_segment。"""
    _skip_without_vad(mode)
    audio = _audio_continuous_speech(18.0) if mode == 'vad' else _audio_no_gap(18.0, seed=17)
    fresh, _, _ = _compare(
        mode, audio, chunk_samples,
        source='file', nominal=6.0, overlap=1.0,
        search_before=2.0, search_after=2.0, max_cut=12.0, final=True,
    )
    assert fresh[-1].is_final
    assert any(not s.is_final for s in fresh)


@pytest.mark.parametrize('mode', ['vad', 'rms'])
def test_mic_source_matches_legacy(mode):
    """麦克风源 hi = nominal + w_after 不延长：沿用旧切点，可信时移除尾部重叠。"""
    _skip_without_vad(mode)
    _compare(
        mode, _audio_no_gap(24.0, seed=19), 1000,
        source='mic', nominal=6.0, overlap=1.0,
        search_before=2.0, search_after=2.0, max_cut=12.0, final=False,
    )


# ----------------------------------------------------------------- 复杂度

def _frame_budget(lo: float, cut: float, slice_start: float) -> int:
    """一段的推理上限：最终窗口帧数 + 预热帧数。

    窗口从切片起点（与旧实现相同的 4.0s 网格）算到下刀点，预热已经
    含在切片起点里；再加一帧容忍帧对齐向上取整与浮点舍入。
    """
    window_frames = int(round(max(0.0, cut - slice_start) * SR)) // FRAME_SAMPLES
    return window_frames + 1


def test_extension_recomputes_each_frame_at_most_once():
    """#209 场景：每段实算帧数 ≤ 最终窗口帧数 + 预热帧数。

    旧实现每扩窗一次就从零重跑整窗，这条断言直接把 O(窗口²) 锁死。
    """
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')
    nominal, overlap = 6.0, 1.0
    search_before, search_after, max_cut = 2.0, 2.0, 12.0
    fresh, _, counts = _drive(
        PcmSegmenter, _new_finder('vad'), _audio_continuous_speech(26.0), SR,
        source='file', nominal=nominal, overlap=overlap,
        search_before=search_before, search_after=search_after,
        max_cut=max_cut, final=False,
    )
    cuts = [s for s in fresh if not s.is_final]
    assert cuts, '无缝隙音频应在到达 max_cut 后强制下刀'
    assert len(counts) == len(cuts)
    lo = max(nominal - search_before, min(nominal, 1.0))
    for frames, segment in zip(counts, cuts):
        stride = len(segment.data) / BPS - overlap
        slice_start = (
            int(max(0.0, lo - WARMUP_SEC) * SR) // _LEGACY_WINDOW_SAMPLES
        ) * _LEGACY_WINDOW_SAMPLES / SR
        assert frames <= _frame_budget(lo, stride, slice_start)
        # 上限必须远小于旧实现的重扫量：从首次可搜（约 9s）扩到
        # max_cut（12s）至少重算整窗两次。
        assert frames < 2 * _frame_budget(lo, stride, slice_start)


# --------------------------------------------------------------- 生命周期

def test_session_discarded_on_cut():
    """下刀后会话已丢弃：缓冲原点变了，旧会话的坐标失效。"""
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')

    async def run():
        segmenter = PcmSegmenter()
        _configure(
            segmenter, _new_finder('vad'),
            search_before=5.0, search_after=5.0, max_cut=72.0,
        )
        segmenter.append(_audio_with_gaps(30.0).tobytes())
        first = await segmenter.drain_ready(
            source='file', nominal=15.0, overlap=1.0, is_final=False,
        )
        assert first, '缝隙音频应该下刀'
        assert segmenter.search_session is None

    asyncio.run(run())


def test_session_kept_while_waiting_then_dropped_by_reset_and_chunks():
    """等待延长期间会话保留；reset 与 chunks 赋值各自丢弃它。"""
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')

    async def waiting_segmenter():
        segmenter = PcmSegmenter()
        _configure(
            segmenter, _new_finder('vad'),
            search_before=2.0, search_after=2.0, max_cut=12.0,
        )
        # 9s 无缝隙：hi=8 < max_cut=12，旧实现只记 search_to 并返回
        segmenter.append(_audio_continuous_speech(9.0).tobytes())
        segments = await segmenter.drain_ready(
            source='file', nominal=6.0, overlap=1.0, is_final=False,
        )
        assert segments == []
        assert segmenter.search_to > 0
        return segmenter

    reset_case = asyncio.run(waiting_segmenter())
    assert reset_case.search_session is not None
    reset_case.reset()
    assert reset_case.search_session is None

    assign_case = asyncio.run(waiting_segmenter())
    assert assign_case.search_session is not None
    assign_case.chunks = b''
    assert assign_case.search_session is None


def test_second_segment_cold_starts():
    """下一段从新的 lo-预热冷启动：实算帧数不得累计上一段。"""
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')
    _, _, counts = _drive(
        PcmSegmenter, _new_finder('vad'), _audio_with_gaps(45.0), SR,
        source='file', nominal=15.0, overlap=1.0,
        search_before=5.0, search_after=5.0, max_cut=72.0, final=False,
    )
    assert len(counts) >= 2
    # 每段窗口约 11 秒；若复用上一段流状态，第二段会远大于第一段
    assert counts[1] <= counts[0] + 50


# ----------------------------------------------------------------- 在途断言

def test_session_rejects_reentrant_advance():
    """同一会话已有推理在执行时再次推进必须抛错，不排队、不吞掉。"""
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')
    from core.server.connection.segmenter import CutSearchSession

    finder = _new_finder('vad')
    session = finder.open_search(start_sample=0, mode='vad')
    assert isinstance(session, CutSearchSession)
    entered = threading.Event()
    release = threading.Event()
    real_feed = session._stream.feed

    def blocking_feed(samples):
        entered.set()
        assert release.wait(timeout=10), '测试未释放阻塞的推理'
        return real_feed(samples)

    session._stream.feed = blocking_feed
    errors = []

    def advance():
        try:
            session.advance(np.zeros(FRAME_SAMPLES * 4, dtype=np.float32), 4)
        except Exception as exc:  # 只收集，断言在主线程
            errors.append(exc)

    first = threading.Thread(target=advance)
    first.start()
    assert entered.wait(timeout=10), '第一次推进没有进入推理'
    second = threading.Thread(target=advance)
    second.start()
    second.join(timeout=10)
    assert not second.is_alive(), '第二次推进被排队了，应该立即抛错'
    release.set()
    first.join(timeout=10)
    assert errors and type(errors[0]) is RuntimeError
    assert '切点搜索会话已有推理在执行' in str(errors[0])


# ------------------------------------------------------- 生产入口端到端

def test_production_entry_matches_legacy_and_bounds_frames():
    """从生产入口出发：真实 get_cut_finder() 与真实 silero，逐秒 append
    无静音合成音频直到 final，段序列与旧实现参照完全相同，且每段
    frames_computed 满足复杂度上限。"""
    if not _vad_available():
        pytest.skip('缺 silero-VAD 模型或 onnxruntime')
    from core.server.connection.segmenter import get_cut_finder

    audio = _audio_continuous_speech(20.0)
    nominal, overlap = 6.0, 1.0
    search_before, search_after, max_cut = 2.0, 2.0, 10.0
    drive_kwargs = dict(
        source='file', nominal=nominal, overlap=overlap,
        search_before=search_before, search_after=search_after,
        max_cut=max_cut, final=True,
    )
    legacy, _, _ = _drive(_LegacySegmenter, _LegacyCutFinder(), audio, SR, **drive_kwargs)

    async def run():
        segmenter = PcmSegmenter()
        segmenter.configure(
            cut_finder=get_cut_finder(),
            engine_segment_limit=None,
            cut_snap=True,
            search_before=search_before,
            search_after=search_after,
            max_cut=max_cut,
        )
        produced, counts = [], []
        chunks = _chunk_bytes(audio, SR)
        for index, chunk in enumerate(chunks):
            segmenter.append(chunk)
            last = index == len(chunks) - 1
            segments = await segmenter.drain_ready(
                source='file', nominal=nominal, overlap=overlap, is_final=last,
            )
            for _segment in segments:
                counts.append(segmenter.last_search.frames_computed)
            produced.extend(segments)
            if last:
                produced.append(segmenter.final_segment(overlap))
        return produced, counts

    fresh, counts = asyncio.run(run())
    assert _signature(legacy) == _signature(fresh)
    assert all(a.data == b.data for a, b in zip(legacy, fresh))
    lo = max(nominal - search_before, min(nominal, 1.0))
    slice_start = (
        int(max(0.0, lo - WARMUP_SEC) * SR) // _LEGACY_WINDOW_SAMPLES
    ) * _LEGACY_WINDOW_SAMPLES / SR
    cuts = [s for s in fresh if not s.is_final]
    assert len(counts) == len(cuts)
    for frames, segment in zip(counts, cuts):
        stride = len(segment.data) / BPS - overlap
        assert frames <= _frame_budget(lo, stride, slice_start)
