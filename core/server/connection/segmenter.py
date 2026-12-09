# coding: utf-8
"""
分段切点吸附模块

固定时长盲切会把刀口剁在连续语音中间，第二段开头是"半个词"，外挂强制
对齐器（ForceAligner）会把段头的字吸附到段边界，再经单调化插值摊开，
产生数秒级的虚假时间跨度（详见 temp/字幕时间戳错位诊断.md）。

本模块在名义切点附近寻找"最不像人声"的位置下刀：
- 首选 silero-VAD（ONNX，~2.3MB）的逐帧人声概率，背景音乐骗不了它；
- 模型文件缺失或 onnxruntime 不可用时，降级为 RMS 能量检测并告警；
- 两者都基于 32ms 帧网格，返回的切点已对齐到帧边界。

本模块运行在服务端网络主进程中，`CutFinder.find()` 是同步阻塞调用
（VAD 推理 CPU 开销约为音频时长的 2%~5%），调用方必须放入线程池执行，
不可阻塞 event loop。
"""

from __future__ import annotations

import threading
from typing import List, Optional, Tuple

import numpy as np

from config_server import ServerConfig as Config, ModelPaths
from core.constants import AudioFormat
from .. import logger


# 帧长：512 采样点 @16kHz = 32ms，与 silero-VAD 的原生分帧一致
FRAME_SAMPLES = 512
FRAME_SEC = FRAME_SAMPLES / AudioFormat.SAMPLE_RATE
# VAD 是有状态模型，从切点搜索窗前额外多喂 1 秒音频预热内部状态
WARMUP_SEC = 1.0


class VadStream:
    """silero-VAD 有状态流：按任意分块喂入，逐帧产出人声概率。

    每个流独立持有 v5 的 state/context（或 v4 的 h/c）以及不足一帧的尾巴，
    因此任意分块边界上的拼接结果与一次性整段喂入逐位相等。同一 SileroVAD
    可以并发创建多个流（onnxruntime session.run 本身线程安全）。
    """

    def __init__(self, session, layout: str):
        self._session = session
        self._layout = layout
        self._sr = np.array(AudioFormat.SAMPLE_RATE, dtype=np.int64)
        self._tail = np.zeros(0, dtype=np.float32)   # 不足一帧的尾巴
        if layout == 'v5':
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
            self._context = np.zeros((1, 64), dtype=np.float32)
        else:  # v4
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def feed(self, samples: np.ndarray) -> np.ndarray:
        """喂入任意长度 float32 单声道 16k 采样，返回本次新完成的整帧人声概率。

        不足 FRAME_SAMPLES 采样的尾巴缓存在流内，下次喂入时拼接。
        """
        buf = np.concatenate([self._tail, samples]) if len(self._tail) else samples
        n_frames = len(buf) // FRAME_SAMPLES
        result = np.zeros(n_frames, dtype=np.float32)
        for i in range(n_frames):
            chunk = buf[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES][None, :]
            if self._layout == 'v5':
                # v5 每帧把上一帧末尾 64 个采样作为 context 拼接
                x = np.concatenate([self._context, chunk], axis=1)
                out, self._state = self._session.run(
                    None, {'input': x, 'state': self._state, 'sr': self._sr}
                )
                self._context = x[:, -64:]
            else:  # v4
                out, self._h, self._c = self._session.run(
                    None, {'input': chunk, 'sr': self._sr, 'h': self._h, 'c': self._c}
                )
            result[i] = out[0, 0]
        self._tail = buf[n_frames * FRAME_SAMPLES:].copy()
        return result


class SileroVAD:
    """silero-VAD ONNX 推理封装（兼容 v5 / v4 两代输入布局）。

    每次 probs() 调用使用独立的初始状态，无跨调用可变状态，
    多线程并发调用是安全的（onnxruntime session.run 本身线程安全）。
    """

    def __init__(self, model_path: str):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self.session = ort.InferenceSession(
            model_path, sess_options=opts, providers=['CPUExecutionProvider']
        )
        input_names = {i.name for i in self.session.get_inputs()}
        if 'state' in input_names:
            self._layout = 'v5'      # input[1, 64+512] + state(2,1,128) + sr
        elif 'h' in input_names and 'c' in input_names:
            self._layout = 'v4'      # input[1, 512] + h/c(2,1,64) + sr
        else:
            raise RuntimeError(f'无法识别的 silero-VAD 模型输入布局: {input_names}')

    def stream(self) -> VadStream:
        """新建一个自带初始状态的有状态流（每个流互不干扰）。"""
        return VadStream(self.session, self._layout)

    def probs(self, samples: np.ndarray) -> np.ndarray:
        """对 float32 单声道 16k 音频逐帧计算人声概率，帧长 32ms。"""
        return self.stream().feed(samples)


class RmsStream:
    """RMS 能量流：无模型状态，只缓存不足一帧的尾巴。"""

    def __init__(self):
        self._tail = np.zeros(0, dtype=np.float32)

    def feed(self, samples: np.ndarray) -> np.ndarray:
        """喂入任意长度采样，返回本次新完成的整帧 RMS（float32 一维）。"""
        buf = np.concatenate([self._tail, samples]) if len(self._tail) else samples
        n_frames = len(buf) // FRAME_SAMPLES
        self._tail = buf[n_frames * FRAME_SAMPLES:].copy()
        if n_frames == 0:
            return np.zeros(0, dtype=np.float32)
        frames = buf[:n_frames * FRAME_SAMPLES].reshape(n_frames, FRAME_SAMPLES)
        return np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1)).astype(np.float32)


def rms_threshold(scores: np.ndarray) -> float:
    """RMS 兜底阈值：语音电平（95 分位）的 12%，下限 1e-4。

    空数组返回 1.0，与改造前 CutFinder._rms_scores 对不足一帧输入的行为一致。
    """
    if len(scores) == 0:
        return 1.0
    speech_level = float(np.percentile(scores, 95))
    return max(speech_level * 0.12, 1e-4)


def pick_cut(
    scores: np.ndarray,
    region_start: float,
    lo: float,
    hi: float,
    nominal: float,
    threshold: float,
    min_quiet: float,
) -> Tuple[float, bool]:
    """在逐帧分数序列中挑选切点（纯函数，便于单测）。

    scores[i] 覆盖时间 [region_start + i*FRAME_SEC, region_start + (i+1)*FRAME_SEC)，
    分数越低越"安静"。在 [lo, hi] 范围内：
    - 找到持续 ≥ min_quiet 的低分（< threshold）连续区间 → 按"越长越安静越好、
      离 nominal 越远轻度扣分"打分选最佳区间，取其中点，返回 (切点, True)。
      不能单纯取距 nominal 最近的区间：句中 0.3~0.5s 的词间小缝隙可能比几秒外
      的真句间静音更近，但后者才是稳妥刀口；
    - 找不到 → 返回平滑后分数最低帧的中心，(切点, False)。
    """
    n = len(scores)
    if n == 0:
        return nominal, False
    times = region_start + np.arange(n) * FRAME_SEC          # 各帧起始时刻
    in_window = (times + FRAME_SEC > lo) & (times < hi)
    if not in_window.any():
        return nominal, False

    # 1. 在整个分析区域找低分连续段，再裁剪到 [lo, hi] 判断有效长度
    quiet = scores < threshold
    runs: List[Tuple[float, float, float]] = []   # [(start_sec, end_sec, mean_score)]
    i = 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            start = max(times[i], lo)
            end = min(times[j - 1] + FRAME_SEC, hi)
            if end - start >= min_quiet:
                runs.append((start, end, float(scores[i:j].mean())))
            i = j
        else:
            i += 1

    if runs:
        def run_score(r):
            start, end, mean = r
            center = (start + end) / 2
            # 时长收益封顶 0.8s；偏离 nominal 每 1s 扣 0.1；越安静越好
            return min(end - start, 0.8) - abs(center - nominal) / 10.0 - mean

        start, end, _ = max(runs, key=run_score)
        return _snap_to_frame((start + end) / 2), True

    # 2. 兜底：窗口内平滑分数最低点（仍严格优于盲切）
    kernel = min(5, n)
    smoothed = np.convolve(scores, np.ones(kernel) / kernel, mode='same')
    masked = np.where(in_window, smoothed, np.inf)
    idx = int(np.argmin(masked))
    cut = min(max(times[idx] + FRAME_SEC / 2, lo), hi)
    return _snap_to_frame(cut), False


def _snap_to_frame(sec: float) -> float:
    """切点对齐到帧边界，保证换算字节数时是整采样点。"""
    return round(sec / FRAME_SEC) * FRAME_SEC


class CutSearchSession:
    """一段切点搜索的增量打分会话。

    锚定在与旧实现完全相同的切片起点（缓冲相对的整数样本）：VAD 模式
    起点是 `lo − WARMUP_SEC` 向下对齐到 4.0s 网格，RMS 模式预热为 0、
    起点就是 `lo` 对齐后的位置。只推理新到达的帧，分数缓存在会话里；
    每轮 `pick` 把分数精确截到旧实现 `int(hi*SR)` 会得到的帧数再调用
    `pick_cut`，多给或少给一帧都会因连续段识别与 `np.convolve(mode='same')`
    改变结果。

    同一时刻只允许一个推理在执行：调用方（HTTP 单协程、WS final 前
    await decoder_task）是串行的，重入说明调用方破了这个前提，直接抛错。
    """

    def __init__(self, start_sample: int, mode: str, vad: Optional[SileroVAD]):
        if mode not in ('vad', 'rms'):
            raise ValueError(f'未知的切点搜索模式: {mode}')
        if mode == 'vad' and vad is None:
            raise RuntimeError('VAD 模式的切点搜索会话缺少 SileroVAD')
        self.start_sample = start_sample
        self.mode = mode
        self._vad = vad
        # 流的尾巴可能使 frontier 停在非帧边界上，故 frontier 以采样计
        self._frontier = start_sample
        self._scores = np.zeros(0, dtype=np.float32)
        # scores[0] 覆盖的采样位置。RMS 模式在打分起点丢弃前缀后，
        # 它大于 start_sample。
        self._score_origin = start_sample
        self._stream = vad.stream() if mode == 'vad' else RmsStream()
        self._advancing = False
        self.frames_computed = 0
        # 本段内 pick 因不可信而返回的次数，即「等待更多音频延长搜索」的次数
        self.extensions = 0

    def advance(self, samples: np.ndarray, n_frames: int) -> None:
        """把新到的采样喂进流，直到缓存分数凑满 n_frames 帧。

        samples 覆盖缓冲的 [_frontier, end)（end 可大于目标帧尾，尾巴
        留在流里）；n_frames 是截至 hi 的目标帧数，必须不小于已缓存帧数。
        """
        if self._advancing:
            raise RuntimeError('切点搜索会话已有推理在执行')
        if n_frames < 0:
            raise RuntimeError(f'切点搜索目标帧数为负: {n_frames}')
        self._advancing = True
        try:
            fresh = self._stream.feed(samples)
            self._frontier += len(samples)
            # 喂到帧对齐的 end_samples 会比 int(hi*SR) 多出最多一帧，
            # 多出的帧留在缓存里由 pick 截掉。不能把采样退回流再重算：
            # VAD 状态已经吃过这些帧，退回后重推状态就错了。
            self._scores = np.concatenate([self._scores, fresh])
            self.frames_computed += len(fresh)
            if n_frames > 0 and len(self._scores) < n_frames:
                raise RuntimeError(
                    f'切点搜索喂入不足: 需要 {n_frames} 帧，'
                    f'喂入 {len(samples)} 采样后只有 {len(self._scores)} 帧'
                )
        finally:
            self._advancing = False

    def pick(
        self, n_frames: int, region_start: float,
        lo: float, hi: float, nominal: float, offset_frames: int = 0,
    ) -> Tuple[float, bool]:
        """在缓存分数的 [offset_frames, n_frames) 上重跑 pick_cut。

        offset_frames 丢掉网格对齐多覆盖、但旧 find 不分析的前缀帧
        （仅 RMS 模式：网格按 1 秒预热对齐，打分却从 lo 开始），
        使 scores[0] 精确对应 region_start。
        """
        if offset_frames < 0 or offset_frames > n_frames:
            raise RuntimeError(
                f'切点搜索截取范围非法: [{offset_frames}, {n_frames})'
            )
        if n_frames > len(self._scores):
            raise RuntimeError(
                f'切点搜索分数不足: 需要 [{offset_frames}, {n_frames}) 帧，'
                f'已有 {len(self._scores)} 帧'
            )
        scores = self._scores[offset_frames:n_frames]
        if self.mode == 'vad':
            threshold = Config.seg_vad_threshold
        else:
            threshold = rms_threshold(scores)
        cut, confident = pick_cut(
            scores, region_start, lo, hi, nominal,
            threshold=threshold, min_quiet=Config.seg_min_quiet,
        )
        if not confident:
            self.extensions += 1
        return cut, confident

    def drop_prefix(self, sample_pos: int) -> None:
        """丢弃 sample_pos 之前的分数，并把流尾巴留到 sample_pos。

        RMS 模式的网格起点（按 1 秒预热对齐）早于打分起点 lo：若让流
        连续跨过 lo，帧边界会落在 lo 之前的余数上，与旧实现从 lo 重新
        分帧的相位不同。丢弃后 scores[0] 精确覆盖 [sample_pos,
        sample_pos + 512)，与旧 find 的 region 逐位相同。
        """
        if sample_pos < self._score_origin or sample_pos > self._frontier:
            raise RuntimeError(
                f'切点搜索丢弃位置越界: {sample_pos} 不在'
                f' [{self._score_origin}, {self._frontier}]'
            )
        frame_pos = self._score_origin + len(self._scores) * FRAME_SAMPLES
        if sample_pos < frame_pos:
            shift = (sample_pos - self._score_origin) // FRAME_SAMPLES
            self._scores = self._scores[shift:]
            self._score_origin += shift * FRAME_SAMPLES
        if sample_pos > self._score_origin:
            # sample_pos 落在已完成帧与 frontier 之间，帧相位对不齐。
            # 旧 find 从 region_start 冷启动重新分帧，这里同样重置流
            # （VAD 状态一并归零），调用方负责把预热区重新喂入。
            # 已产出的分数全部作废，实算帧数按最终保留的计。
            self.frames_computed -= len(self._scores)
            self._stream = (
                self._vad.stream() if self.mode == 'vad' else RmsStream()
            )
            self._scores = np.zeros(0, dtype=np.float32)
            self._score_origin = sample_pos
            self._frontier = sample_pos


class CutFinder:
    """切点搜索门面：VAD 优先，RMS 能量兜底。线程安全，进程内单例使用。"""

    def __init__(self):
        self._vad: Optional[SileroVAD] = None
        self._vad_failed = False
        self._lock = threading.Lock()

    def _get_vad(self) -> Optional[SileroVAD]:
        if self._vad is not None or self._vad_failed:
            return self._vad
        with self._lock:
            if self._vad is not None or self._vad_failed:
                return self._vad
            model_path = ModelPaths.silero_vad_model
            try:
                if not model_path.exists():
                    raise FileNotFoundError(f'VAD 模型不存在: {model_path}')
                self._vad = SileroVAD(model_path.as_posix())
                logger.info(f'[Segmenter] silero-VAD 已加载: {model_path}')
            except Exception as e:
                self._vad_failed = True
                logger.warning(
                    f'[Segmenter] silero-VAD 不可用（{e}），'
                    f'切点吸附降级为 RMS 能量检测。'
                )
        return self._vad

    def open_search(self, start_sample: int, mode: str) -> CutSearchSession:
        """开一个锚定在 start_sample 的搜索会话。

        mode 在创建时确定：'vad' 要求模型可用，'rms' 走能量兜底。
        会话中途不切换模式。
        """
        vad = self._get_vad() if mode == 'vad' else None
        return CutSearchSession(start_sample, mode, vad)

    def find(self, chunks: bytes, lo: float, hi: float, nominal: float) -> Tuple[float, bool]:
        """在音频缓冲的 [lo, hi] 秒范围内找切点。

        Args:
            chunks: float32 小端单声道 16k PCM 字节串（缓冲区全量）
            lo/hi:  搜索窗口（相对缓冲区起点，秒）
            nominal: 名义切点（秒），多个候选断点时取最近者

        Returns:
            (切点秒数[帧对齐], 是否找到可信静音断点)
        """
        samples = np.frombuffer(chunks, dtype='<f4')
        total_sec = len(samples) / AudioFormat.SAMPLE_RATE
        hi = min(hi, total_sec)
        if hi <= lo:
            return min(nominal, total_sec), False

        # 只分析 [lo - 预热, hi] 区域，避免对整个缓冲做无谓推理。
        # 一次性调用走与增量会话相同的打分路径，保证两条路径逐位一致。
        vad = self._get_vad()
        warmup = WARMUP_SEC if vad else 0.0
        region_start = max(0.0, lo - warmup)
        start_idx = int(region_start * AudioFormat.SAMPLE_RATE)
        end_idx = min(len(samples), int(hi * AudioFormat.SAMPLE_RATE))
        n_frames = max(0, (end_idx - start_idx) // FRAME_SAMPLES)
        session = self.open_search(start_idx, 'vad' if vad else 'rms')
        session.advance(samples[start_idx:end_idx], n_frames)
        return session.pick(
            n_frames, start_idx / AudioFormat.SAMPLE_RATE, lo, hi, nominal,
        )

    @staticmethod
    def _rms_scores(region: np.ndarray) -> Tuple[np.ndarray, float]:
        """RMS 能量兜底：帧 RMS 作为分数，阈值取相对语音电平的比例。

        对干净人声等价于静音检测；持续背景音乐下可能找不到可信断点
        （返回的阈值判定不出低分段），此时 pick_cut 会走兜底最低点。
        """
        rms = RmsStream().feed(region)
        return rms, rms_threshold(rms)


# 进程内单例（网络主进程使用；模型懒加载，首次调用时初始化）
_finder: Optional[CutFinder] = None
_finder_lock = threading.Lock()


def get_cut_finder() -> CutFinder:
    global _finder
    if _finder is None:
        with _finder_lock:
            if _finder is None:
                _finder = CutFinder()
    return _finder
