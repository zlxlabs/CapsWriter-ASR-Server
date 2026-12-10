# coding: utf-8
"""
服务端共享 PCM 分段核心。

本模块只负责有界 PCM 缓冲、切点吸附、偏移/重叠和段长预算；连接取消、
WebSocket 背压以及 HTTP 持久确认由各自 caller 负责。当前真实 caller 是
WebSocket 接收层，后续 HTTP runner 复用同一段输出契约。
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass

import numpy as np

from config_server import (
    Qwen3ASRGGUFArgs,
    QwenASRMLXArgs,
    QwenASRVLLMArgs,
    ServerConfig as Config,
)
from core.constants import AudioFormat
from .connection.segmenter import FRAME_SAMPLES, WARMUP_SEC
from . import logger

# 切点搜索窗字节片的起点对齐粒度：64000 采样 = 4.0s = 512 帧 × 125。
# 既是 32ms 帧的整数倍（切点帧吸附随切片起点整体平移，结果不变），
# 又保证切片起点秒数（字节数 / 64000）是二进制浮点精确值，
# find() 内部 "秒×采样率→样本下标" 换算与全量缓冲路径逐位一致。
CUT_WINDOW_ALIGN_SAMPLES = FRAME_SAMPLES * 125


def engine_segment_limit() -> float | None:
    """读取当前 ASR 配置的单段上限，不加载识别模型。"""
    model_type = Config.model_type.lower()
    if model_type == 'qwen_asr':
        return Qwen3ASRGGUFArgs.chunk_size
    if model_type == 'qwen_asr_mlx':
        return QwenASRMLXArgs.chunk_size
    if model_type == 'qwen_asr_vllm':
        return QwenASRVLLMArgs.chunk_size
    return None


def effective_max_cut() -> float:
    """文件任务切点弹性延长的实际上限（秒），按当前引擎取值。

    只读 Config.model_type，不加载识别模型；每次调用现读，运行时改配置即生效。
    sensevoice_sherpa 的长段识别成本超线性上涨，压到 30 秒段后同样本端到端
    由 86 倍升到 113 倍实时；qwen_asr_mlx 在 Mac Studio M1 Max 上把段长压到
    30 秒后，4-bit MLX 对齐器单组件由 23.4s 降到 19.9s。两者都取 min，是为了
    让全局值被调得更小时依然生效。
    """
    model_type = Config.model_type.lower()
    if model_type == 'sensevoice_sherpa':
        return min(Config.seg_max_cut, Config.seg_max_cut_sensevoice_sherpa)
    if model_type == 'qwen_asr_mlx':
        return min(Config.seg_max_cut, Config.seg_max_cut_qwen_asr_mlx)
    return Config.seg_max_cut


def validate_segment_params(nominal: float, overlap: float) -> None:
    """无状态校验分段参数取值范围与引擎单段上限预算。

    与连接无关，只依赖 Config/QwenArgs 的权威取值；WS 接收层与后续 HTTP
    runner 共用这一份规则。任务首帧锁定等连接级语义由各自 caller 负责。
    """
    if not math.isfinite(nominal) or nominal < 5:
        raise ValueError(f"seg_duration={nominal:g} 不在允许范围 [5, +∞)")
    if not math.isfinite(overlap) or overlap < 0 or overlap >= nominal / 2:
        raise ValueError(
            f"seg_overlap={overlap:g} 不在允许范围 [0, seg_duration/2={nominal / 2:g})"
        )

    limit = engine_segment_limit()
    if limit is not None:
        if Config.seg_cut_snap:
            # max_cut_cap 按引擎取值（sensevoice_sherpa / qwen_asr_mlx 为 30），报错文案必须展示
            # 实际生效的上限；请求的 seg_duration 超过它也不拒绝，沿用下面的
            # max(...) 延长预算。
            max_cut_cap = effective_max_cut()
            max_cut = max(max_cut_cap, nominal + Config.seg_search_after)
            max_segment = max_cut + overlap
            values = (
                f"seg_max_cut={max_cut_cap:g}, seg_duration={nominal:g}, "
                f"seg_search_after={Config.seg_search_after:g}, seg_overlap={overlap:g}"
            )
        else:
            max_segment = nominal + overlap
            values = f"seg_duration={nominal:g}, seg_overlap={overlap:g}"
        if max_segment > limit:
            raise ValueError(
                f"{values} 导致单段最长 {max_segment:g}s，允许范围 ≤ 引擎上限 {limit:g}s"
            )


@dataclass(frozen=True)
class PcmSegment:
    """从有界 PCM 缓冲取出的一个待提交片段。"""

    data: bytes
    offset: float
    overlap: float
    is_final: bool


class PcmSegmenter:
    """复用 WS/HTTP 的 PCM 分段状态与提交前段预算。

    内部缓冲用 bytearray 增量扩展（append 走 extend，不再反复 bytes += 拷贝）;
    对外通过 chunks property 冻结为独立 bytes 快照，bytearray 视图不会逃逸到
    异步队列或 cut_finder 线程池。
    """

    def __init__(self):
        self._chunks: bytearray = bytearray()
        self.offset: float = 0.0
        self.byte_count: int = 0
        self.search_to: float = 0.0
        self.cut_finder = None
        self.engine_segment_limit: float | None = None
        self.cut_snap = False
        self.search_before = 0.0
        self.search_after = 0.0
        self.max_cut = 0.0
        # 当前段的增量打分会话；缓冲原点变化（下刀、reset、chunks 赋值）即失效
        self.search_session = None
        # 最近一次下刀的会话：下刀时 search_session 已丢弃，统计从这里读
        self.last_search = None

    @property
    def chunks(self) -> bytes:
        """当前缓冲的不可变 bytes 快照；每次读取都生成新对象，杜绝活引用。"""
        return bytes(self._chunks)

    @chunks.setter
    def chunks(self, value: bytes | bytearray) -> None:
        # 转存为新 bytearray：外部持有对象后续修改不得影响内部缓冲。
        # 缓冲被整体替换后，旧会话的样本坐标失效，必须丢弃。
        self._chunks = bytearray(value)
        self.search_session = None

    @property
    def duration(self) -> float:
        """当前有界 PCM 缓冲时长。"""
        return AudioFormat.bytes_to_seconds(len(self._chunks))

    @property
    def total_duration(self) -> float:
        """累计接收 PCM 时长。"""
        return AudioFormat.bytes_to_seconds(self.byte_count)

    def configure(
        self,
        *,
        cut_finder,
        engine_segment_limit: float | None,
        cut_snap: bool,
        search_before: float,
        search_after: float,
        max_cut: float,
    ) -> None:
        """绑定当前服务端分段策略；不复制连接或持久化状态。"""
        self.cut_finder = cut_finder
        self.engine_segment_limit = engine_segment_limit
        self.cut_snap = cut_snap
        self.search_before = search_before
        self.search_after = search_after
        self.max_cut = max_cut

    def append(self, data: bytes) -> None:
        """追加 PCM 并保留累计字节数。"""
        self._chunks.extend(data)
        self.byte_count += len(data)

    def reset(self) -> None:
        """清空当前任务的 PCM 与切点状态。"""
        self._chunks.clear()
        self.offset = 0.0
        self.byte_count = 0
        self.search_to = 0.0
        self.search_session = None

    async def drain_ready(
        self,
        *,
        source: str,
        nominal: float,
        overlap: float,
        is_final: bool = False,
    ) -> list[PcmSegment]:
        """取出当前可提交的非末段，末帧时保留一个最终段预算。"""
        if self.cut_snap:
            return await self._drain_with_cut_snap(
                source=source,
                nominal=nominal,
                overlap=overlap,
                is_final=is_final,
            )
        return self._drain_fixed(
            nominal=nominal,
            overlap=overlap,
            is_final=is_final,
        )

    def final_segment(self, overlap: float) -> PcmSegment:
        """返回剩余 PCM 作为唯一最终段，不伪造额外片段。"""
        segment = PcmSegment(
            data=bytes(self._chunks),
            offset=self.offset,
            overlap=overlap,
            is_final=True,
        )
        self._assert_within_limit(segment.data)
        return segment

    def _drain_fixed(
        self,
        *,
        nominal: float,
        overlap: float,
        is_final: bool,
    ) -> list[PcmSegment]:
        limit = self.engine_segment_limit
        final_limit = limit if limit is not None else nominal + overlap
        segments = []
        while (
            self.duration > final_limit
            if is_final
            else self.duration >= nominal + overlap * 2
        ):
            segments.append(self._cut(nominal, overlap))
        return segments

    async def _drain_with_cut_snap(
        self,
        *,
        source: str,
        nominal: float,
        overlap: float,
        is_final: bool,
    ) -> list[PcmSegment]:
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
            # 切片起点与旧实现逐位相同：lo-预热向下对齐到 4.0s 网格。
            # 旧实现的预热取自 find 内部（VAD 1 秒、RMS 0），而网格对齐在
            # find 之外按 WARMUP_SEC 计算，两处不一致必须原样保留，否则
            # RMS 模式的锚点会偏离旧实现。
            start_samples = (
                int(max(0.0, lo - WARMUP_SEC) * AudioFormat.SAMPLE_RATE)
                // CUT_WINDOW_ALIGN_SAMPLES
            ) * CUT_WINDOW_ALIGN_SAMPLES
            end_samples = min(
                len(self._chunks) // AudioFormat.BYTES_PER_SAMPLE,
                -(-int(window_hi * AudioFormat.SAMPLE_RATE) // FRAME_SAMPLES)
                * FRAME_SAMPLES,
            )
            slice_start = (
                start_samples * AudioFormat.BYTES_PER_SAMPLE
                / AudioFormat.BYTES_PER_SECOND
            )
            if self._finder_is_incremental():
                cut, confident = await loop.run_in_executor(
                    None,
                    self._advance_search,
                    start_samples, end_samples, lo, hi, nominal,
                )
            else:
                # 测试替身只实现 find(chunks, lo, hi, nominal)：保持旧的
                # 整窗字节片调用方式，坐标平移与加回起点不变。
                cut, confident = await loop.run_in_executor(
                    None,
                    self.cut_finder.find,
                    bytes(self._chunks[
                        start_samples * AudioFormat.BYTES_PER_SAMPLE
                        :end_samples * AudioFormat.BYTES_PER_SAMPLE
                    ]),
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
                logger.debug(
                    f"切点吸附: [{lo:.1f}, {hi:.1f}]s 无可信断点，等待更多音频延长搜索"
                )
                return segments
            if confident:
                logger.debug(
                    f"切点吸附: 名义 {nominal}s，在 {cut:.2f}s 找到静音断点"
                )
            else:
                logger.info(
                    f"切点吸附: [{lo:.1f}, {hi:.1f}]s 内无可信静音断点，"
                    f"取最低分点 {cut:.2f}s 下刀"
                )
            session = self.search_session
            if session is not None:
                logger.info(
                    f"切点搜索: 延长 {session.extensions} 次，"
                    f"实算 {session.frames_computed} 帧，"
                    f"累计耗时 {session.elapsed:.3f}s"
                )
            self.search_to = 0.0
            # 下刀会裁掉缓冲前缀，会话坐标随缓冲原点失效
            self.last_search = session
            self.search_session = None
            segments.append(self._cut(cut, overlap))

    def _finder_is_incremental(self) -> bool:
        """真实 CutFinder 走增量会话；只实现 find 的测试替身走整窗路径。"""
        return hasattr(self.cut_finder, 'open_search')

    def _advance_search(
        self, start_samples: int, end_samples: int,
        lo: float, hi: float, nominal: float,
    ):
        """在执行器线程里推进当前段的搜索会话并重跑 pick_cut。

        会话不存在时按 start_samples 冷启动；已存在时只把
        [frontier, end_samples) 的新采样喂进去。分数按旧实现
        `end_idx = min(len, int(hi*SR))` 的帧数截断，region_start 取
        实际截取起点（与 find 内 `start_idx / SAMPLE_RATE` 相同）。
        """
        samples = np.frombuffer(bytes(self._chunks), dtype='<f4')
        vad = self.cut_finder._get_vad()
        mode = 'vad' if vad is not None else 'rms'
        # 打分起点与旧 find 逐位相同：VAD 从 lo-1s 起，RMS 从 lo 起，
        # 再按 int(秒×采样率) 落到采样。网格对齐后的 start_samples 只是
        # 切片起点；RMS 模式下它早于打分起点，前缀必须在打分起点处
        # 重新分帧，否则帧相位与旧实现不同。
        warmup = WARMUP_SEC if vad is not None else 0.0
        region_start_idx = int(max(0.0, lo - warmup) * AudioFormat.SAMPLE_RATE)
        end_idx = min(len(samples), int(hi * AudioFormat.SAMPLE_RATE))
        if end_idx <= region_start_idx:
            return min(nominal, len(samples) / AudioFormat.SAMPLE_RATE), False

        session = self.search_session
        if session is None:
            session = self.cut_finder.open_search(start_samples, mode)
            self.search_session = session
            session.started_at = time.monotonic()
        elif session.mode != mode or session.start_sample != start_samples:
            raise RuntimeError(
                f'切点搜索会话锚点变化: {session.mode}@{session.start_sample}'
                f' -> {mode}@{start_samples}'
            )
        if region_start_idx > session._score_origin:
            # 打分起点落在网格起点之后（lo-预热不是 4 秒整数倍，或
            # RMS 模式预热为 0）。旧 find 从 region_start 冷启动重新
            # 分帧，前缀帧的相位对不上，丢弃并重置流。
            if region_start_idx > session._frontier:
                session.advance(samples[session._frontier:region_start_idx], 0)
            session.drop_prefix(region_start_idx)
        n_frames = (end_idx - session._score_origin) // FRAME_SAMPLES
        fresh = samples[session._frontier:end_samples]
        session.advance(fresh, n_frames)
        session.elapsed = time.monotonic() - session.started_at
        cut, confident = session.pick(
            n_frames, session._score_origin / AudioFormat.SAMPLE_RATE,
            lo, hi, nominal,
        )
        return cut, confident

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

    def _assert_within_limit(self, data: bytes) -> None:
        if (
            self.engine_segment_limit is not None
            and AudioFormat.bytes_to_seconds(len(data))
            > self.engine_segment_limit
        ):
            raise AssertionError(
                f"提交段长 {AudioFormat.bytes_to_seconds(len(data)):.6f}s "
                f"超过引擎单段上限 {self.engine_segment_limit:.6f}s"
            )
