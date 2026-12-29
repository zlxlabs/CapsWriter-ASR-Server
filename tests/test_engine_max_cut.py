# coding: utf-8
"""文件任务切点延长上限按引擎取值（#209 后续：sensevoice_sherpa / qwen_asr_mlx 限 30 秒）。

背景：全局 `seg_max_cut=72` 让无静音音频的段一直延长到 72 秒。SenseVoice
识别长段的成本超线性上涨（同样本 2231.3s 音频：72 秒段 86.0 倍实时，
30 秒段 113.4 倍实时，正文 13338 → 13504 字）；qwen_asr_mlx 在 Mac Studio
M1 Max 上把段长压到 30 秒后，4-bit MLX 对齐器单组件由 23.41s 降到 19.90s。
因此「文件任务弹性延长上限」改成按当前引擎取值：这两个引擎取
`min(全局值, 30)`，其余引擎跟随全局值。

本文件锁死四件事：
1. `core.server.segmenter.effective_max_cut` 的取值表（含全局值更小时取全局值）；
2. 两个生产入口实际交给分段器的值（WS 的 `ws_recv._submit_segments`、
   HTTP 的 `HttpFileRunner._new_segmenter`），不是测试自己手搭的分段器；
3. 端到端：真实 `get_cut_finder()`（真实 silero 模型）+ 无可信静音的连续
   合成语音，两个限 30 秒的引擎第一刀都落在 30 秒以内，`qwen_asr` 同一份
   音频要延长到 30 秒以后才下刀；
4. 客户端请求 `seg_duration=60`（超过 30 秒上限）不被拒绝，沿用
   `max(max_cut, nominal + search_after)` 继续产段。
"""
from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from config_server import ServerConfig as Config
from core.constants import AudioFormat
from core.protocol import AudioMessage
from core.server import segmenter as shared_segmenter
from core.server.connection import ws_recv
from core.server.connection.ws_recv import AudioCache
from core.server.http_file_runner import HttpFileRunner
from tests.test_cut_search_session import _audio_continuous_speech, _vad_available

SR = AudioFormat.SAMPLE_RATE
# 与全局 seg_max_cut 一致：本文件不改全局值，只用它验证「跟随全局」
GLOBAL_MAX_CUT = 72.0
# 各自取 min(全局值, 30) 的两个引擎
CAPPED_ENGINES = ['sensevoice_sherpa', 'qwen_asr_mlx']
# 端到端音频：> 30 秒才能暴露 72 秒段，> 74 秒才能让 qwen_asr 到达自身上限
E2E_AUDIO_SECONDS = 84.0


class FakeQueue:
    """替代 multiprocessing.Queue：只记录 _submit_segments 实际投出的 Task。"""

    def __init__(self):
        self.tasks = []

    def put(self, task):
        self.tasks.append(task)


def _msg(*, seg_duration=25.0, seg_overlap=2.0, source='file'):
    return AudioMessage(
        task_id='t-max-cut',
        source=source,
        data='',
        is_final=False,
        time_start=time.time(),
        seg_duration=seg_duration,
        seg_overlap=seg_overlap,
        context='',
        language='zh',
    )


def _snap_config(monkeypatch, model_type):
    """固定本卡相关配置，不依赖环境变量与全局默认值漂移。"""
    monkeypatch.setattr(Config, 'model_type', model_type)
    monkeypatch.setattr(Config, 'seg_max_cut', GLOBAL_MAX_CUT)
    monkeypatch.setattr(Config, 'seg_cut_snap', True)


# ------------------------------------------------- 1. 取值表

@pytest.mark.parametrize(
    'model_type', ['qwen_asr', 'paraformer', 'qwen_asr_vllm']
)
def test_effective_max_cut_follows_global_for_other_engines(monkeypatch, model_type):
    """其余引擎维持全局值：本卡不改它们的任何行为。"""
    _snap_config(monkeypatch, model_type)
    assert shared_segmenter.effective_max_cut() == GLOBAL_MAX_CUT


def test_effective_max_cut_caps_sensevoice_sherpa(monkeypatch):
    """sensevoice_sherpa 取 min(全局值, 专属上限)；专属上限本身是 30。"""
    _snap_config(monkeypatch, 'sensevoice_sherpa')
    assert Config.seg_max_cut_sensevoice_sherpa == 30.0
    assert shared_segmenter.effective_max_cut() == 30.0


def test_effective_max_cut_caps_qwen_asr_mlx(monkeypatch):
    """qwen_asr_mlx 同样取 min(全局值, 专属上限)：专属上限本身是 30，
    全局值被调得更小时仍生效，而不是硬编码 30。"""
    _snap_config(monkeypatch, 'qwen_asr_mlx')
    assert Config.seg_max_cut_qwen_asr_mlx == 30.0
    assert shared_segmenter.effective_max_cut() == 30.0
    monkeypatch.setattr(Config, 'seg_max_cut', 10.0)
    assert shared_segmenter.effective_max_cut() == 10.0


def test_effective_max_cut_keeps_smaller_global_value(monkeypatch):
    """全局值被调得更小时仍生效：取 min 而不是硬编码 30。"""
    _snap_config(monkeypatch, 'sensevoice_sherpa')
    monkeypatch.setattr(Config, 'seg_max_cut', 10.0)
    assert shared_segmenter.effective_max_cut() == 10.0


# ------------------------------------------------- 2. 生产入口实际下发的值

@pytest.mark.parametrize('model_type', CAPPED_ENGINES)
def test_ws_entry_configures_cache_with_effective_max_cut(monkeypatch, model_type):
    """WS 入口经 _submit_segments 配置后的 AudioCache 就是分段器本体。"""
    _snap_config(monkeypatch, model_type)
    cache = AudioCache()
    asyncio.run(ws_recv._submit_segments(_msg(), cache, FakeQueue(), 'sock'))
    assert cache.max_cut == 30.0


def test_ws_entry_keeps_global_value_for_qwen(monkeypatch):
    _snap_config(monkeypatch, 'qwen_asr')
    cache = AudioCache()
    asyncio.run(ws_recv._submit_segments(_msg(), cache, FakeQueue(), 'sock'))
    assert cache.max_cut == GLOBAL_MAX_CUT


@pytest.mark.parametrize('model_type', CAPPED_ENGINES)
def test_http_entry_configures_segmenter_with_effective_max_cut(monkeypatch, model_type):
    """HTTP 入口：_new_segmenter 不读实例状态，构造不经 __init__ 的 runner
    即可取真实生产代码路径（避免依赖本机 ffmpeg）。"""
    _snap_config(monkeypatch, model_type)
    runner = object.__new__(HttpFileRunner)
    assert runner._new_segmenter().max_cut == 30.0


def test_http_entry_keeps_global_value_for_qwen(monkeypatch):
    _snap_config(monkeypatch, 'qwen_asr')
    runner = object.__new__(HttpFileRunner)
    assert runner._new_segmenter().max_cut == GLOBAL_MAX_CUT


# ------------------------------------------------- 3. 端到端第一刀

def _drive_file_task(audio, *, seg_duration, seg_overlap, max_appends=None):
    """从生产入口 ws_recv._submit_segments 逐秒 append，直到下第一刀。

    返回 (cache, 已提交 Task 列表)：cache 是生产代码配置过的分段器，
    Task 是真实投进队列的段（data 时长 = 切点 + overlap）。
    """
    cache = AudioCache()
    submitted = FakeQueue()
    raw = audio.tobytes()
    step = SR * AudioFormat.BYTES_PER_SAMPLE
    starts = list(range(0, len(raw), step))
    if max_appends is not None:
        starts = starts[:max_appends]

    async def run():
        message = _msg(seg_duration=seg_duration, seg_overlap=seg_overlap)
        for start in starts:
            cache.append(raw[start:start + step])
            await ws_recv._submit_segments(message, cache, submitted, 'sock')
            if submitted.tasks:
                return

    asyncio.run(run())
    return cache, submitted.tasks


def _cut_seconds(task, overlap):
    """段数据时长减去 overlap 即本段实际切点。"""
    return AudioFormat.bytes_to_seconds(len(task.data)) - overlap


@pytest.mark.skipif(not _vad_available(), reason='缺 silero-VAD 模型或 onnxruntime')
def test_sensevoice_sherpa_file_task_cuts_within_30s(monkeypatch):
    """无静音音频：sensevoice_sherpa 到 30 秒上限即下刀，段数据 ≤ 32s。"""
    _snap_config(monkeypatch, 'sensevoice_sherpa')
    cache, tasks = _drive_file_task(
        _audio_continuous_speech(E2E_AUDIO_SECONDS),
        seg_duration=25.0, seg_overlap=2.0,
    )
    assert cache.max_cut == 30.0
    assert len(tasks) == 1
    assert tasks[0].offset == 0.0
    assert _cut_seconds(tasks[0], 2.0) <= 30.0
    assert AudioFormat.bytes_to_seconds(len(tasks[0].data)) <= 32.0


@pytest.mark.skipif(not _vad_available(), reason='缺 silero-VAD 模型或 onnxruntime')
def test_qwen_asr_mlx_file_task_cuts_within_30s(monkeypatch):
    """同一份无静音音频在 qwen_asr_mlx 下同样到 30 秒上限即下刀，段数据 ≤ 32s。"""
    _snap_config(monkeypatch, 'qwen_asr_mlx')
    cache, tasks = _drive_file_task(
        _audio_continuous_speech(E2E_AUDIO_SECONDS),
        seg_duration=25.0, seg_overlap=2.0,
    )
    assert cache.max_cut == 30.0
    assert len(tasks) == 1
    assert tasks[0].offset == 0.0
    assert _cut_seconds(tasks[0], 2.0) <= 30.0
    assert AudioFormat.bytes_to_seconds(len(tasks[0].data)) <= 32.0


@pytest.mark.skipif(not _vad_available(), reason='缺 silero-VAD 模型或 onnxruntime')
def test_qwen_asr_file_task_extends_beyond_30s(monkeypatch):
    """同一份音频在 qwen_asr 下继续延长：证明 30 秒上限是按引擎生效的，
    不是测试音频本来就切得早。"""
    _snap_config(monkeypatch, 'qwen_asr')
    cache, tasks = _drive_file_task(
        _audio_continuous_speech(E2E_AUDIO_SECONDS),
        seg_duration=25.0, seg_overlap=2.0,
    )
    assert cache.max_cut == GLOBAL_MAX_CUT
    assert len(tasks) == 1
    assert _cut_seconds(tasks[0], 2.0) > 30.0


# ------------------------------------------------- 4. 超上限的 seg_duration

@pytest.mark.skipif(not _vad_available(), reason='缺 silero-VAD 模型或 onnxruntime')
def test_client_seg_duration_above_cap_is_not_rejected_and_still_cuts(monkeypatch):
    """seg_duration=60 > 30 秒上限：不拒绝，沿用
    max(max_cut, nominal + seg_search_after) 的既有延长预算继续产段。"""
    _snap_config(monkeypatch, 'sensevoice_sherpa')
    nominal, overlap = 60.0, 2.0
    shared_segmenter.validate_segment_params(nominal, overlap)
    ws_recv._validate_segmentation(
        _msg(seg_duration=nominal, seg_overlap=overlap), AudioCache()
    )

    cache, tasks = _drive_file_task(
        _audio_continuous_speech(E2E_AUDIO_SECONDS),
        seg_duration=nominal, seg_overlap=overlap,
    )
    assert cache.max_cut == 30.0
    assert len(tasks) == 1
    # 预算 = max(30, 60 + seg_search_after(5)) = 65
    assert Config.seg_search_after == 5.0
    assert _cut_seconds(tasks[0], overlap) <= 65.0
