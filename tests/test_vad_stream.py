# coding: utf-8
"""VAD / RMS 有状态流的逐位等价测试（卡 cw-261209-cardA）。

卡 B（切点搜索增量推进）要按任意分块喂音频，本文件锁定底座不变式：
"流式拼接结果与一次性计算逐位相等"。

- 参照实现是本文件内的独立副本（`_reference_probs` / `_reference_rms_scores`，
  逐字复制改造前的逐帧循环），不调用改造后的 `probs()`，避免自证；
- v5 布局用仓内真实模型 `models/silero-vad/silero_vad.onnx`；
- v4 布局（h/c 状态）仓内无模型，用假 ONNX session 覆盖状态跨分块延续；
- 采样长度覆盖 1、511、512、513、16384：不足一帧 / 差一采样 / 整帧 / 多一采样 / 多帧。
"""
from __future__ import annotations

import numpy as np
import pytest

from config_server import ModelPaths
from core.constants import AudioFormat
from core.server.connection import segmenter
from core.server.connection.segmenter import FRAME_SAMPLES, CutFinder, SileroVAD

SR = AudioFormat.SAMPLE_RATE
SAMPLE_LENGTHS = [1, 511, 512, 513, 16384]


# ------------------------------------------------------------------ 参照副本

def _reference_probs(session, layout, samples):
    """改造前 SileroVAD.probs() 的逐帧带状态循环（逐位等价参照）。"""
    n_frames = len(samples) // FRAME_SAMPLES
    result = np.zeros(n_frames, dtype=np.float32)
    sr = np.array(SR, dtype=np.int64)
    if layout == 'v5':
        state = np.zeros((2, 1, 128), dtype=np.float32)
        context = np.zeros((1, 64), dtype=np.float32)
        for i in range(n_frames):
            chunk = samples[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES][None, :]
            x = np.concatenate([context, chunk], axis=1)
            out, state = session.run(None, {'input': x, 'state': state, 'sr': sr})
            context = x[:, -64:]
            result[i] = out[0, 0]
    else:  # v4
        h = np.zeros((2, 1, 64), dtype=np.float32)
        c = np.zeros((2, 1, 64), dtype=np.float32)
        for i in range(n_frames):
            chunk = samples[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES][None, :]
            out, h, c = session.run(None, {'input': chunk, 'sr': sr, 'h': h, 'c': c})
            result[i] = out[0, 0]
    return result


def _reference_rms_scores(region):
    """改造前 CutFinder._rms_scores() 的副本（逐位等价参照）。"""
    n_frames = len(region) // FRAME_SAMPLES
    if n_frames == 0:
        return np.zeros(0, dtype=np.float32), 1.0
    frames = region[:n_frames * FRAME_SAMPLES].reshape(n_frames, FRAME_SAMPLES)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1)).astype(np.float32)
    speech_level = float(np.percentile(rms, 95))
    threshold = max(speech_level * 0.12, 1e-4)
    return rms, threshold


# ------------------------------------------------------------------ 工具

def _audio(n_samples, seed=0):
    """合成 float32 单声道 16k 音频：低频正弦 + 噪声，让分数逐帧有变化。"""
    rng = np.random.default_rng(seed)
    t = np.arange(n_samples, dtype=np.float64) / SR
    wave = 0.25 * np.sin(2 * np.pi * 180.0 * t) + 0.2 * rng.standard_normal(n_samples)
    return wave.astype(np.float32)


def _random_chunks(samples, seed, max_len=2000):
    """按随机长度切分（不丢采样），返回分块列表。"""
    rng = np.random.default_rng(seed)
    chunks, pos = [], 0
    while pos < len(samples):
        step = int(rng.integers(1, max_len + 1))
        chunks.append(samples[pos:pos + step])
        pos += step
    return chunks


def _feed_all(stream, chunks):
    """分块喂入并按顺序拼接各次返回值。"""
    return np.concatenate([stream.feed(c) for c in chunks])


def _vad_available():
    if not ModelPaths.silero_vad_model.exists():
        return False
    try:
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


requires_vad = pytest.mark.skipif(not _vad_available(), reason='缺 silero-VAD 模型或 onnxruntime')


@pytest.fixture(scope='module')
def vad():
    return SileroVAD(ModelPaths.silero_vad_model.as_posix())


# ------------------------------------------------------------------ VAD 流（v5，真实模型）

@requires_vad
@pytest.mark.parametrize('n_samples', SAMPLE_LENGTHS)
def test_vad_stream_single_feed_matches_reference(vad, n_samples):
    """整段一次喂入：流结果与参照逐帧循环逐位相等。"""
    samples = _audio(n_samples, seed=n_samples)
    expected = _reference_probs(vad.session, vad._layout, samples)
    got = vad.stream().feed(samples)
    assert got.dtype == np.float32
    assert np.array_equal(got, expected)


@requires_vad
@pytest.mark.parametrize('n_samples', SAMPLE_LENGTHS)
def test_vad_stream_random_chunks_match_reference(vad, n_samples):
    """随机分块喂入：拼接结果与参照逐帧循环逐位相等。"""
    samples = _audio(n_samples, seed=n_samples + 1)
    expected = _reference_probs(vad.session, vad._layout, samples)
    got = _feed_all(vad.stream(), _random_chunks(samples, seed=n_samples))
    assert np.array_equal(got, expected)


@requires_vad
@pytest.mark.parametrize('step', [511, 512, 513])
def test_vad_stream_frame_boundary_chunks_match_reference(vad, step):
    """分块长度卡在帧边界两侧：state 与 context 必须跨块延续。"""
    samples = _audio(16384, seed=7)
    expected = _reference_probs(vad.session, vad._layout, samples)
    chunks = [samples[i:i + step] for i in range(0, len(samples), step)]
    assert np.array_equal(_feed_all(vad.stream(), chunks), expected)


@requires_vad
def test_vad_stream_tail_buffered_until_next_feed(vad):
    """不足一帧的尾巴留在流内不产出分数，补齐后与参照一致。"""
    samples = _audio(1200, seed=11)
    expected = _reference_probs(vad.session, vad._layout, samples)
    stream = vad.stream()
    assert stream.feed(samples[:300]).shape == (0,)
    second = stream.feed(samples[300:512])
    assert second.shape == (1,)
    rest = np.concatenate([second, stream.feed(samples[512:])])
    assert np.array_equal(rest, expected)


@requires_vad
def test_vad_streams_do_not_share_state(vad):
    """每个流独立持有 state/context：不同切分方式交错喂入互不干扰。"""
    samples = _audio(8192, seed=13)
    expected = _reference_probs(vad.session, vad._layout, samples)
    half = len(samples) // 2
    a, b = vad.stream(), vad.stream()
    out_a = np.concatenate([a.feed(samples[:half]), a.feed(samples[half:])])
    out_b = np.concatenate([b.feed(samples[:half // 2]), b.feed(samples[half // 2:])])
    assert np.array_equal(out_a, expected)
    assert np.array_equal(out_b, expected)


@requires_vad
def test_probs_still_matches_reference(vad):
    """probs() 改由流实现后，对外行为不变，且等于单流一次喂入。"""
    for n_samples in SAMPLE_LENGTHS:
        samples = _audio(n_samples, seed=n_samples + 2)
        expected = _reference_probs(vad.session, vad._layout, samples)
        assert np.array_equal(vad.probs(samples), expected)
        assert np.array_equal(vad.probs(samples), vad.stream().feed(samples))


# ------------------------------------------------------------------ VAD 流（v4，假 session）

class _FakeV4Session:
    """假 ONNX session：模拟 silero v4 布局（input / sr / h / c）。

    分数同时依赖输入与 h/c，流若在分块边界重置 h/c，结果立刻与参照不等。
    """

    def __init__(self):
        self.calls = []

    def run(self, _outputs, feed):
        x, h, c = feed['input'], feed['h'], feed['c']
        assert x.shape == (1, FRAME_SAMPLES)
        assert h.shape == (2, 1, 64) and c.shape == (2, 1, 64)
        self.calls.append((x.copy(), h.copy(), c.copy()))
        score = float(x.mean()) * 0.5 + float(h.mean()) - float(c.mean())
        return np.array([[score]], dtype=np.float32), h + 1.0, c + 2.0


def _fake_v4_vad():
    """绕开 onnxruntime 构造 v4 布局的 SileroVAD（仓内只有 v5 模型）。"""
    fake = SileroVAD.__new__(SileroVAD)
    fake.session = _FakeV4Session()
    fake._layout = 'v4'
    return fake


def test_vad_stream_v4_state_carried_across_chunks():
    """v4 布局随机分块喂入：h/c 跨块延续，拼接结果与参照逐位相等。"""
    fake = _fake_v4_vad()
    samples = _audio(4096, seed=17)
    expected = _reference_probs(fake.session, 'v4', samples)
    got = _feed_all(fake.stream(), _random_chunks(samples, seed=3))
    assert np.array_equal(got, expected)


def test_vad_stream_v4_feeds_one_frame_per_call():
    """假 session 每次只收到一整帧，且 h 逐帧递增（状态确实在推进）。"""
    fake = _fake_v4_vad()
    fake.stream().feed(_audio(2048, seed=19))
    assert [float(h[0, 0, 0]) for _, h, _ in fake.session.calls] == [0.0, 1.0, 2.0, 3.0]


# ------------------------------------------------------------------ RMS 流

@pytest.mark.parametrize('n_samples', SAMPLE_LENGTHS)
def test_rms_stream_single_feed_matches_reference(n_samples):
    samples = _audio(n_samples, seed=n_samples + 100)
    expected, _ = _reference_rms_scores(samples)
    got = segmenter.RmsStream().feed(samples)
    assert got.dtype == np.float32
    assert np.array_equal(got, expected)


@pytest.mark.parametrize('n_samples', SAMPLE_LENGTHS)
def test_rms_stream_random_chunks_match_reference(n_samples):
    samples = _audio(n_samples, seed=n_samples + 200)
    expected, _ = _reference_rms_scores(samples)
    got = _feed_all(segmenter.RmsStream(), _random_chunks(samples, seed=n_samples))
    assert np.array_equal(got, expected)


@pytest.mark.parametrize('step', [511, 512, 513])
def test_rms_stream_frame_boundary_chunks_match_reference(step):
    samples = _audio(16384, seed=23)
    expected, _ = _reference_rms_scores(samples)
    chunks = [samples[i:i + step] for i in range(0, len(samples), step)]
    assert np.array_equal(_feed_all(segmenter.RmsStream(), chunks), expected)


def test_rms_stream_tail_buffered_until_next_feed():
    samples = _audio(1200, seed=29)
    expected, _ = _reference_rms_scores(samples)
    stream = segmenter.RmsStream()
    assert stream.feed(samples[:300]).shape == (0,)
    second = stream.feed(samples[300:512])
    assert second.shape == (1,)
    rest = np.concatenate([second, stream.feed(samples[512:])])
    assert np.array_equal(rest, expected)


@pytest.mark.parametrize('n_samples', [0, 1, 511, 512, 513, 16384])
def test_rms_threshold_matches_reference(n_samples):
    """抽出的 rms_threshold 与现行阈值逐位相等；空数组同为 1.0。"""
    samples = _audio(n_samples, seed=n_samples + 300)
    rms, expected = _reference_rms_scores(samples)
    assert segmenter.rms_threshold(rms) == expected


@pytest.mark.parametrize('n_samples', [0, 1, 511, 512, 513, 16384])
def test_rms_scores_built_from_stream_and_threshold(n_samples):
    """CutFinder._rms_scores 改用流与阈值函数后，输出与参照逐位不变。"""
    samples = _audio(n_samples, seed=n_samples + 400)
    expected_scores, expected_threshold = _reference_rms_scores(samples)
    scores, threshold = CutFinder._rms_scores(samples)
    assert np.array_equal(scores, expected_scores)
    assert threshold == expected_threshold
    assert np.array_equal(scores, segmenter.RmsStream().feed(samples))
    assert threshold == segmenter.rms_threshold(scores)
