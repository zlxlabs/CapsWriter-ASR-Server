# coding: utf-8
"""
qwen_asr_mlx 无损 FP16 GPU Batch Decode 与 Worker 微批调度契约测试。

CI 环境没有 mlx / mlx-qwen3-asr，因此本文件用「numpy 支撑的假 mlx.core +
假 Qwen3ASRModel」驱动真实适配层代码，覆盖五类不变式：

1. 配置解析：CW_MLX_BATCH_SIZE / CW_MLX_BATCH_WAIT_MS 的默认值、合法值、
   非法值 fail-fast（隔离 exec 加载 config_server.py，严禁 reload）。
2. 变长左填充与掩码的数学正确性：纯 numpy helper，逐格断言。
3. 假 MLX 端到端 decode_streams：分片切批（超批时按音频长度升序分组）、
   EOS / 重复 / token 预算三种提前停、
   超 chunk_size 在进 GPU 前 fail-fast 且批内不留脏状态、单条 / 空流早退、
   加载后与 cleanup 的 mx.clear_cache。
4. Worker 侧微批调度：批量 file 段合并成一次 decode_streams、mic / cmd 零等待
   抢占、凑批窗口被 mic / is_final 立刻打断、整批失败与单段失败的不同语义、
   多 Worker 池显式 drain_batch=1 不被覆盖。
5. 护栏：不具备 decode_streams 的引擎行为与改造前完全一致。
"""
from __future__ import annotations

import importlib.util
import math
import queue
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import config_server
from config_server import ServerConfig
from core.server.engines.base import EngineCapabilities, RecognitionResult
from core.server.engines.qwen_asr_mlx.asr_engine import (
    EOS_IDS,
    MLXEngineConfig,
    PAD_ID,
    QwenASRMLXEngine,
    _build_left_padded_batch,
    _build_prefill_mask,
    _build_step_mask,
    _build_step_positions,
)
from core.server.schema import SegmentResult, Task
from core.server.state import WorkerState
from core.server.worker.pipeline import TaskPipeline
from core.server.worker import task_handler as task_handler_module
from core.server.worker.task_handler import TaskBuffer, TaskHandler

AUDIO_TOKEN_ID = 151676
VOCAB_SIZE = 152064
HIDDEN = 4
N_MELS = 8


# ═══════════════════════════════════════════════════ 1. 配置解析（隔离加载）


def _load_config_isolated():
    """把 config_server 源码 exec 到独立临时 module（不触碰 sys.modules）。

    环境变量在 exec（类体求值）时读取；调用方先用 monkeypatch.setenv/delenv
    固定环境。严禁对 config_server 做模块级 reload。
    """
    spec = importlib.util.spec_from_file_location(
        "_config_server_isolated_mlx_batch", Path(config_server.__file__)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_batch_env_defaults(monkeypatch):
    monkeypatch.delenv("CW_MLX_BATCH_SIZE", raising=False)
    monkeypatch.delenv("CW_MLX_BATCH_WAIT_MS", raising=False)
    cfg = _load_config_isolated()
    assert cfg.QwenASRMLXArgs.batch_size == 16
    assert cfg.QwenASRMLXArgs.batch_wait_ms == 50


def test_batch_env_reads_valid_values(monkeypatch):
    monkeypatch.setenv("CW_MLX_BATCH_SIZE", "32")
    monkeypatch.setenv("CW_MLX_BATCH_WAIT_MS", "0")
    cfg = _load_config_isolated()
    assert cfg.QwenASRMLXArgs.batch_size == 32
    # 0 是合法的「不等待」，不得被当成非法值拒绝
    assert cfg.QwenASRMLXArgs.batch_wait_ms == 0


def test_batch_env_empty_string_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("CW_MLX_BATCH_SIZE", "")
    monkeypatch.setenv("CW_MLX_BATCH_WAIT_MS", "")
    cfg = _load_config_isolated()
    assert cfg.QwenASRMLXArgs.batch_size == 16
    assert cfg.QwenASRMLXArgs.batch_wait_ms == 50


@pytest.mark.parametrize("bad", ["0", "-1", "abc", "1.5"])
def test_batch_size_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("CW_MLX_BATCH_SIZE", bad)
    monkeypatch.delenv("CW_MLX_BATCH_WAIT_MS", raising=False)
    with pytest.raises(ValueError, match="CW_MLX_BATCH_SIZE 必须是正整数"):
        _load_config_isolated()


@pytest.mark.parametrize("bad", ["-1", "abc", "1.5"])
def test_batch_wait_ms_rejects_invalid(monkeypatch, bad):
    monkeypatch.delenv("CW_MLX_BATCH_SIZE", raising=False)
    monkeypatch.setenv("CW_MLX_BATCH_WAIT_MS", bad)
    with pytest.raises(ValueError, match="CW_MLX_BATCH_WAIT_MS 必须是非负整数"):
        _load_config_isolated()


def test_engine_config_rejects_invalid_batch_values(fake_mlx):
    """引擎构造期必须拒绝非法批参数，不能拖到推理阶段才炸。"""
    with pytest.raises(ValueError, match="batch_size 必须 >= 1"):
        QwenASRMLXEngine(MLXEngineConfig(model="x", batch_size=0))
    with pytest.raises(ValueError, match="batch_wait_ms 必须 >= 0"):
        QwenASRMLXEngine(MLXEngineConfig(model="x", batch_wait_ms=-1))


def test_engine_exposes_batch_properties(fake_mlx):
    engine = QwenASRMLXEngine(MLXEngineConfig(model="x", batch_size=24, batch_wait_ms=0))
    assert engine.max_batch_size == 24
    assert engine.batch_wait_ms == 0


# ═════════════════════════════════════ 2. 左填充与掩码的数学正确性（纯 numpy）


def test_left_padding_equal_length_batch_keeps_fast_path():
    ids, positions, pad_lens = _build_left_padded_batch([[1, 2, 3], [4, 5, 6]])
    assert pad_lens == [0, 0]
    assert ids.shape == (2, 3)
    assert np.array_equal(ids, np.asarray([[1, 2, 3], [4, 5, 6]], dtype=np.int32))
    # 等长批：位置就是 0..L-1，三轴相同；掩码走 None 快路径
    for b in range(2):
        for axis in range(3):
            assert np.array_equal(positions[b, axis], np.arange(3, dtype=np.int32))
    assert _build_prefill_mask(pad_lens, 3) is None
    assert _build_step_mask(pad_lens, 3) is None


def test_left_padding_variable_length_batch():
    prompts = [list(range(100, 110)), list(range(200, 215)), list(range(300, 312))]
    ids, positions, pad_lens = _build_left_padded_batch(prompts)
    assert pad_lens == [5, 0, 3]
    assert ids.shape == (3, 15)
    for b, tokens in enumerate(prompts):
        pad = pad_lens[b]
        # 左侧全是 PAD_ID，真实 token 末尾对齐 L_max-1
        assert np.all(ids[b, :pad] == PAD_ID)
        assert np.array_equal(ids[b, pad:], np.asarray(tokens, dtype=np.int32))
        assert ids[b, -1] == tokens[-1]
        # pad 位置编号为 0，真实区间严格从 0 递增到 L_b-1，三轴相同
        assert np.all(positions[b, :, :pad] == 0)
        for axis in range(3):
            assert np.array_equal(positions[b, axis, pad:], np.arange(len(tokens), dtype=np.int32))


def test_prefill_mask_masks_left_padding_and_avoids_all_neg_inf_rows():
    pad_lens = [5, 0, 3]
    l_max = 15
    mask = _build_prefill_mask(pad_lens, l_max)
    assert mask.shape == (3, 1, l_max, l_max)
    for b, pad in enumerate(pad_lens):
        plane = mask[b, 0]
        for i in range(l_max):
            for j in range(l_max):
                valid = (j <= i and j >= pad) or (i < pad and j == i)
                expected = 0.0 if valid else -np.inf
                assert plane[i, j] == expected, f"b={b} i={i} j={j}"
        # 真实 query 看不到左侧填充
        for i in range(pad, l_max):
            assert np.all(plane[i, :pad] == -np.inf)
            assert np.all(plane[i, pad:i + 1] == 0.0)
        # pad 行只看对角，任何一行都至少有一个可见位（否则 softmax 出 NaN）
        for i in range(pad):
            assert plane[i, i] == 0.0
        assert np.all(np.isfinite(plane).any(axis=1))


def test_step_mask_masks_left_padding_only():
    pad_lens = [5, 0, 3]
    key_len = 18
    mask = _build_step_mask(pad_lens, key_len)
    assert mask.shape == (3, 1, 1, key_len)
    for b, pad in enumerate(pad_lens):
        row = mask[b, 0, 0]
        assert np.all(row[:pad] == -np.inf)
        assert np.all(row[pad:] == 0.0)


def test_step_positions_equal_single_sequence_numbering():
    lengths = [10, 15, 12]
    for step_idx in range(4):
        positions = _build_step_positions(lengths, step_idx)
        assert positions.shape == (3, 3, 1)
        for b, length in enumerate(lengths):
            # 与 bs=1 的 seq_len + step_idx 完全一致：左填充不占位置编号
            assert positions[b, :, 0].tolist() == [length + step_idx] * 3


# ═══════════════════════════════════════════════ 3. 假 MLX 端到端 decode_streams


def _unwrap(value):
    return value._np if isinstance(value, FakeArray) else value


class FakeArray:
    """numpy 支撑的最小 mlx.core.array 替身，只实现本卡适配层用到的算子。"""

    def __init__(self, data):
        self._np = np.asarray(data)

    @property
    def dtype(self):
        return self._np.dtype

    @property
    def shape(self):
        return self._np.shape

    @property
    def ndim(self):
        return self._np.ndim

    @property
    def size(self):
        return self._np.size

    def astype(self, dtype):
        return FakeArray(self._np.astype(dtype))

    def tolist(self):
        return self._np.tolist()

    def item(self):
        return self._np.item()

    def __array__(self, dtype=None, copy=None):
        return self._np if dtype is None else self._np.astype(dtype)

    def __getitem__(self, item):
        return FakeArray(self._np[item])

    def __eq__(self, other):
        return FakeArray(self._np == _unwrap(other))

    def __ne__(self, other):
        return FakeArray(self._np != _unwrap(other))

    def __hash__(self):
        return id(self)


class FakeQwen3ASRModel:
    """假 Qwen3ASRModel：记录每次前向的形状 / 位置 / 掩码，并按脚本吐 token。

    脚本按「流 id」索引：测试用 _stream(..., sid=n) 把 id 写进音频首采样，
    audio_tower 从 mel 里把它读回来，因此分片后每条流仍走自己的脚本。
    """

    audio_token_id = AUDIO_TOKEN_ID

    def __init__(self, records, scripts):
        self.records = records
        self.scripts = scripts
        self._step = 0
        self._sids: list[int] = []

    def parameters(self):
        return [FakeArray(np.zeros(2, dtype=np.float32))]

    def audio_tower(self, input_features, feature_lens):
        mel = _unwrap(input_features)
        lens = _unwrap(feature_lens).tolist()
        self._sids = [int(round(float(mel[b, 0, 0]))) for b in range(mel.shape[0])]
        self.records["audio_tower"].append({
            "mel_shape": tuple(mel.shape), "lens": lens, "sids": list(self._sids),
        })
        out_lens = [int(n) // 4 + 1 for n in lens]
        features = np.zeros((mel.shape[0], max(out_lens), HIDDEN), dtype=np.float32)
        return FakeArray(features), FakeArray(np.asarray(out_lens, dtype=np.int32))

    def _embed_tokens(self, input_ids, *, validate_input_ids=True):
        ids = _unwrap(input_ids)
        assert ids.dtype.kind in "iu", "input_ids 必须是整数 dtype"
        if validate_input_ids:
            assert ids.min() >= 0 and ids.max() < VOCAB_SIZE
        self.records["embed_tokens"].append(
            {"shape": tuple(ids.shape), "validate": validate_input_ids}
        )
        return FakeArray(np.zeros((*ids.shape, HIDDEN), dtype=np.float32))

    def _inject_audio_features(self, embeds, audio_features, audio_mask):
        e = _unwrap(embeds)
        a = _unwrap(audio_features)
        m = _unwrap(audio_mask)
        assert e.shape[0] == a.shape[0] == m.shape[0]
        assert e.shape[1] == m.shape[1]
        self.records["inject"].append(
            {"embeds": tuple(e.shape), "audio": tuple(a.shape), "mask": tuple(m.shape)}
        )
        return embeds

    def create_cache(self, max_seq_len=None):
        self.records["create_cache"].append(max_seq_len)
        # 每一批一份 cache，解码步数也从 0 重新计
        self._step = 0
        return SimpleNamespace(offset=0, max_seq_len=max_seq_len)

    def model(self, inputs_embeds=None, position_ids=None, attention_mask=None, cache=None):
        e = _unwrap(inputs_embeds)
        pos = _unwrap(position_ids)
        mask = None if attention_mask is None else _unwrap(attention_mask)
        self.records["decoder_calls"].append({
            "batch": e.shape[0],
            "seq": e.shape[1],
            "position_ids": pos.copy(),
            "attention_mask": None if mask is None else mask.copy(),
        })
        cache.offset += e.shape[1]
        return inputs_embeds

    def lm_head(self, hidden):
        h = _unwrap(hidden)
        step = self._step
        self._step += 1
        self.records["lm_head_calls"].append(tuple(h.shape))
        logits = np.full((h.shape[0], h.shape[1], VOCAB_SIZE), -1e9, dtype=np.float32)
        for b in range(h.shape[0]):
            script = self.scripts[self._sids[b]] if b < len(self._sids) else []
            token = script[step] if step < len(script) else 7
            logits[b, -1, token] = 1.0
        return FakeArray(logits)


class FakeBatchTokenizer:
    def __init__(self, records):
        self.records = records

    def build_prompt_tokens(self, n_audio_tokens, language=None, context=""):
        tokens = [151644] + [AUDIO_TOKEN_ID] * n_audio_tokens + [151645]
        if language:
            tokens.append(151700 + sum(map(ord, language)) % 300)
        if context:
            tokens.extend(151900 + ord(ch) % 100 for ch in context)
        self.records["prompts"].append({
            "n_audio_tokens": n_audio_tokens,
            "language": language,
            "context": context,
        })
        return tokens

    def decode(self, ids):
        return "".join(f"<{int(i)}>" for i in ids)


@pytest.fixture
def fake_mlx_batch(monkeypatch):
    """注入假 mlx.core 与假 mlx_qwen3_asr（Session / audio / generate / tokenizer）。"""
    records = {
        "audio_tower": [],
        "embed_tokens": [],
        "inject": [],
        "create_cache": [],
        "decoder_calls": [],
        "lm_head_calls": [],
        "prompts": [],
        "transcribe_calls": [],
        "session_init": [],
        "eval_calls": [],
        "clear_cache_calls": [],
        "detect_repetition": [],
        "repeat_at": 10 ** 9,
    }
    scripts: list[list[int]] = [[] for _ in range(16)]

    def _array(data, dtype=None):
        return FakeArray(np.asarray(_unwrap(data), dtype=dtype))

    mx = types.ModuleType("mlx.core")
    mx.array = _array
    mx.argmax = lambda arr, axis=None: FakeArray(np.argmax(_unwrap(arr), axis=axis))
    mx.eval = lambda *args: records["eval_calls"].append(len(args))
    mx.clear_cache = lambda: records["clear_cache_calls"].append(True)
    mx.float16 = np.float16
    mx.bfloat16 = np.float32
    mx.int32 = np.int32
    mlx_pkg = types.ModuleType("mlx")
    mlx_pkg.core = mx

    def compute_features(audio, sr=16000, padding="do_not_pad"):
        samples = np.asarray(audio, dtype=np.float32)
        frames = max(1, len(samples) // 160)
        mel = np.zeros((1, N_MELS, frames), dtype=np.float32)
        # 把流 id（写在音频首采样）带进 mel，供假 audio_tower 还原
        mel[0, 0, 0] = float(samples[0]) if len(samples) else 0.0
        return (
            FakeArray(mel),
            FakeArray(np.asarray([frames], dtype=np.int32)),
        )

    def resolve_max_new_tokens(max_new_tokens, *, audio_duration_sec):
        # 与上游同式：ceil(时长*12)+32，钳到 [128, 512]
        if max_new_tokens is not None:
            return int(max_new_tokens)
        adaptive = math.ceil(max(0.0, float(audio_duration_sec)) * 12.0) + 32
        return min(512, max(128, adaptive))

    def detect_repetition(tokens, threshold=20):
        records["detect_repetition"].append(list(tokens))
        return len(tokens) >= records["repeat_at"]

    def parse_asr_output(text, user_language=None):
        return (user_language or "unknown"), text

    class _Session:
        def __init__(self, **kwargs):
            records["session_init"].append(dict(kwargs))
            self.model = FakeQwen3ASRModel(records, scripts)
            self.tokenizer = FakeBatchTokenizer(records)
            self.dtype = np.float16

        def transcribe(self, audio, **kwargs):
            records["transcribe_calls"].append({"len": len(audio), "kwargs": dict(kwargs)})
            return SimpleNamespace(text="单段路径文本")

    pkg = types.ModuleType("mlx_qwen3_asr")
    pkg.Session = _Session
    audio_mod = types.ModuleType("mlx_qwen3_asr.audio")
    audio_mod.compute_features = compute_features
    gen_mod = types.ModuleType("mlx_qwen3_asr.generate")
    gen_mod.detect_repetition = detect_repetition
    gen_mod.resolve_max_new_tokens = resolve_max_new_tokens
    tok_mod = types.ModuleType("mlx_qwen3_asr.tokenizer")
    tok_mod.parse_asr_output = parse_asr_output
    pkg.audio = audio_mod
    pkg.generate = gen_mod
    pkg.tokenizer = tok_mod

    monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", pkg)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.audio", audio_mod)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.generate", gen_mod)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.tokenizer", tok_mod)
    return SimpleNamespace(records=records, scripts=scripts)


def _batch_engine(fake_mlx_batch, batch_size=4, batch_wait_ms=0, chunk_size=80.0):
    return QwenASRMLXEngine(MLXEngineConfig(
        model="fake", dtype=None, chunk_size=chunk_size,
        batch_size=batch_size, batch_wait_ms=batch_wait_ms,
    ))


def _stream(engine, seconds, sid=0):
    stream = engine.create_stream()
    audio = np.zeros(int(seconds * 16000), dtype=np.float32)
    audio[0] = float(sid)
    stream.accept_waveform(16000, audio)
    return stream


def test_load_evals_parameters_and_clears_cache(fake_mlx_batch):
    """加载后必须立刻 eval 落图 + 清缓存，把 load_model 的转换缓冲还回去。"""
    engine = _batch_engine(fake_mlx_batch)
    assert fake_mlx_batch.records["eval_calls"] == [1]
    assert len(fake_mlx_batch.records["clear_cache_calls"]) == 1
    engine.cleanup()
    assert engine._session is None
    assert len(fake_mlx_batch.records["clear_cache_calls"]) == 2


def test_decode_streams_variable_length_batch_end_to_end(fake_mlx_batch):
    """变长批：左填充生效、每条独立终止、文本按各自 token 写回。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    fake_mlx_batch.scripts[0] = [11, 12, 151645]          # EOS 提前停
    fake_mlx_batch.scripts[1] = [21, 22, 23, 24, 151643]  # 更长的另一条

    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 3.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, "术语A"], languages=["chinese", None])

    records = fake_mlx_batch.records
    assert len(records["audio_tower"]) == 1
    assert records["audio_tower"][0]["mel_shape"][0] == 2
    assert records["audio_tower"][0]["sids"] == [0, 1]
    # 两条音频长度不同 → mel 右填充到同一帧数，lens 保留真实帧数
    assert records["audio_tower"][0]["lens"][0] != records["audio_tower"][0]["lens"][1]
    # 每条各自的 n_audio_tokens / language / context 进 prompt
    assert records["prompts"][0]["language"] == "Chinese"
    assert records["prompts"][0]["context"] == ""
    assert records["prompts"][1]["language"] is None
    assert records["prompts"][1]["context"] == "术语A"
    # 文本：EOS 被剥掉，只留可见 token
    assert streams[0].result.text == "<11><12>"
    assert streams[1].result.text == "<21><22><23><24>"
    # 变长批必须构造显式 prefill 掩码；pad_lens 非零
    prefill = records["decoder_calls"][0]
    assert prefill["attention_mask"] is not None
    assert prefill["attention_mask"].shape[1] == 1
    assert prefill["position_ids"].shape[0] == 2
    # 两条都 EOS 后立刻 break：lm_head 调用数 = 1(prefill) + 4(最长那条的步数)
    assert len(records["lm_head_calls"]) == 5


def test_decode_streams_step_mask_width_tracks_cache_growth(fake_mlx_batch):
    """单步掩码宽度必须等于 KV cache 的真实 key 长度 L_max + step_idx + 1。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    fake_mlx_batch.scripts[0] = [11, 12, 13]
    fake_mlx_batch.scripts[1] = [21, 22, 23]
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 2.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, None], languages=[None, None])

    calls = fake_mlx_batch.records["decoder_calls"]
    prefill = calls[0]
    l_max = prefill["seq"]
    # 位置数组里真实区间从 0 开始，因此「第一个 > 0 的下标 - 1」就是左填充量
    pads = [int(np.argmax(prefill["position_ids"][b, 0] > 0)) - 1 for b in range(2)]
    assert min(pads) == 0, "变长批里至少有一条不带填充"
    assert max(pads) > 0, "变长批里至少有一条被左填充"
    lengths = [l_max - pad for pad in pads]
    for step_idx, call in enumerate(calls[1:]):
        assert call["seq"] == 1
        mask = call["attention_mask"]
        assert mask is not None, "左填充批的每一步都必须带掩码"
        assert mask.shape == (2, 1, 1, l_max + step_idx + 1)
        # 位置编号与 bs=1 完全一致：L_b + step_idx
        for b in range(2):
            assert call["position_ids"][b, :, 0].tolist() == [
                lengths[b] + step_idx
            ] * 3


def test_decode_streams_equal_length_batch_uses_fast_path(fake_mlx_batch):
    """等长批（pad_lens 全 0）不得构造掩码，走 TextDecoder 自建因果掩码的快路径。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    fake_mlx_batch.scripts[0] = [11, 151645]
    fake_mlx_batch.scripts[1] = [21, 151643]
    streams = [_stream(engine, 2.0, sid=0), _stream(engine, 2.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, None], languages=[None, None])

    assert fake_mlx_batch.records["prompts"][0]["n_audio_tokens"] == \
        fake_mlx_batch.records["prompts"][1]["n_audio_tokens"]
    for call in fake_mlx_batch.records["decoder_calls"]:
        assert call["attention_mask"] is None


def test_decode_streams_stops_on_repetition_detection(fake_mlx_batch):
    """重复检测命中后该条立刻 finished，全批随即 break。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    fake_mlx_batch.records["repeat_at"] = 3
    fake_mlx_batch.scripts[0] = [5, 5, 5, 5, 5, 5]
    fake_mlx_batch.scripts[1] = [6, 6, 6, 6, 6, 6]
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 1.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, None], languages=[None, None])

    assert streams[0].result.text == "<5><5><5>"
    assert streams[1].result.text == "<6><6><6>"
    assert len(fake_mlx_batch.records["lm_head_calls"]) == 3


def test_decode_streams_respects_per_sample_token_budget(fake_mlx_batch):
    """每条样本用各自音频时长算 token 预算，短音频先到上限、先停。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    fake_mlx_batch.scripts[0] = [7] * 700
    fake_mlx_batch.scripts[1] = [8] * 700
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 60.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, None], languages=[None, None])

    # 1s → 128（floor），60s → 512（cap）
    assert len(fake_mlx_batch.records["detect_repetition"][0]) == 1
    assert streams[0].result.text == "<7>" * 128
    assert streams[1].result.text == "<8>" * 512


def test_decode_streams_isolates_over_chunk_size_segment(fake_mlx_batch):
    """超 chunk_size 的段记录自身错误并排除出 GPU 批，合法段仍完成解码。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=2, chunk_size=80.0)
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 100.0, sid=1),
               _stream(engine, 2.0, sid=2)]
    engine.decode_streams(streams, contexts=[None, None, None],
                          languages=[None, None, None])

    records = fake_mlx_batch.records
    assert [call["sids"] for call in records["audio_tower"]] == [[0, 2]]
    assert streams[0].result.error is None
    assert streams[0].result.text
    assert isinstance(streams[1].result.error, ValueError)
    assert "100.000s" in str(streams[1].result.error)
    assert streams[1].result.text == ""
    assert streams[2].result.error is None
    assert streams[2].result.text


def test_decode_streams_shards_by_batch_size(fake_mlx_batch):
    """批内段数超过 batch_size 时按 batch_size 切片分批执行。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=2)
    for i in range(5):
        fake_mlx_batch.scripts[i] = [100 + i, 151645]
    streams = [_stream(engine, 1.0, sid=i) for i in range(5)]
    engine.decode_streams(streams, contexts=[None] * 5, languages=[None] * 5)

    assert [call["mel_shape"][0] for call in fake_mlx_batch.records["audio_tower"]] == [2, 2, 1]
    assert [call["sids"] for call in fake_mlx_batch.records["audio_tower"]] == [
        [0, 1], [2, 3], [4],
    ]
    for i, stream in enumerate(streams):
        assert stream.result.text == f"<{100 + i}>"


def _fake_prompt_len(seconds, *, language, context):
    """与假 tokenizer 同式的 prompt 长度：<start> + n_audio_tokens + <end> [+ 语言] + context。"""
    n_audio_tokens = (int(seconds * 16000) // 160) // 4 + 1
    return 2 + n_audio_tokens + (1 if language else 0) + len(context)


def test_decode_streams_over_batch_size_groups_by_ascending_audio_length(fake_mlx_batch):
    """段数超过 batch_size：按音频采样长度升序（稳定排序）分组后再切片。

    每批 ≤ batch_size；长短相近的段同批，音频塔右填充与文本解码器左填充
    都少于按下标顺序分批；context / language 跟着流走，文本写回原 stream。
    """
    engine = _batch_engine(fake_mlx_batch, batch_size=2)
    seconds = [3.0, 1.0, 4.0, 2.0, 5.0]
    contexts = [f"c{i}" for i in range(5)]
    languages = ["chinese", None, "english", None, "chinese"]
    for i in range(5):
        fake_mlx_batch.scripts[i] = [100 + i, 151645]
    streams = [_stream(engine, sec, sid=i) for i, sec in enumerate(seconds)]
    engine.decode_streams(streams, contexts=contexts, languages=languages)

    records = fake_mlx_batch.records
    tower_calls = records["audio_tower"]
    batches = [call["sids"] for call in tower_calls]
    assert batches == [[1, 3], [0, 2], [4]]
    assert all(len(batch) <= 2 for batch in batches)
    for i, stream in enumerate(streams):
        assert stream.result.text == f"<{100 + i}>"
    # context / language 跟着流走，不跟着批内位置走（prompts 按批内顺序记录）
    mapped = {"chinese": "Chinese", "english": "English"}
    sids = [sid for batch in batches for sid in batch]
    for sid, prompt in zip(sids, records["prompts"]):
        assert prompt["context"] == f"c{sid}"
        assert prompt["language"] == mapped.get(languages[sid])

    # 音频塔右填充：批内 mel 补到最长帧数，浪费 = max_frames×B − Σ真实帧数
    frames = {sec: int(sec * 16000) // 160 for sec in seconds}

    def mel_waste(groups):
        return sum(
            max(frames[sec] for sec in group) * len(group) - sum(frames[sec] for sec in group)
            for group in groups
        )

    actual_mel_waste = sum(
        call["mel_shape"][2] * len(call["lens"]) - sum(call["lens"])
        for call in tower_calls
    )
    index_order_groups = [[3.0, 1.0], [4.0, 2.0], [5.0]]
    assert actual_mel_waste == mel_waste([[1.0, 2.0], [3.0, 4.0], [5.0]])
    assert actual_mel_waste < mel_waste(index_order_groups)

    # 文本解码器左填充：每批 prefill（seq>1）的 position_ids 里，真实区间从 0 起，
    # 「第一个 >0 的下标 − 1」即该条左填充量
    prefills = [call for call in records["decoder_calls"] if call["seq"] > 1]
    assert [call["batch"] for call in prefills] == [2, 2, 1]
    actual_left_pad = sum(
        int(np.argmax(call["position_ids"][b, 0] > 0)) - 1
        for call in prefills for b in range(call["batch"])
    )
    prompt_len = [
        _fake_prompt_len(sec, language=languages[i], context=contexts[i])
        for i, sec in enumerate(seconds)
    ]

    def left_pad(groups):
        return sum(
            max(prompt_len[i] for i in group) - prompt_len[i]
            for group in groups for i in group
        )

    assert actual_left_pad == left_pad([[1, 3], [0, 2], [4]])
    assert actual_left_pad < left_pad([[0, 1], [2, 3], [4]])


def test_decode_streams_single_valid_stream_falls_back_to_decode_stream(fake_mlx_batch):
    """只有一条非空流时必须走 decode_stream 单条路径，行为与改造前一致。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    streams = [engine.create_stream(), _stream(engine, 1.0, sid=0), engine.create_stream()]
    engine.decode_streams(streams, contexts=[None, None, None],
                          languages=[None, "chinese", None])

    records = fake_mlx_batch.records
    assert len(records["transcribe_calls"]) == 1
    assert records["transcribe_calls"][0]["kwargs"]["language"] == "Chinese"
    assert records["audio_tower"] == []
    assert streams[1].result.text == "单段路径文本"
    assert streams[0].result.text == ""
    assert streams[2].result.text == ""


def test_decode_streams_all_empty_or_empty_list_is_noop(fake_mlx_batch):
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    engine.decode_streams([])
    engine.decode_streams([engine.create_stream(), engine.create_stream()],
                          contexts=[None, None], languages=[None, None])
    records = fake_mlx_batch.records
    assert records["audio_tower"] == []
    assert records["transcribe_calls"] == []


def test_decode_streams_batch_size_one_uses_single_path(fake_mlx_batch):
    """batch_size=1 即退回纯单段模式：逐条 decode_stream，不进 GPU 批。"""
    engine = _batch_engine(fake_mlx_batch, batch_size=1)
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 2.0, sid=1)]
    engine.decode_streams(streams, contexts=[None, None], languages=[None, None])
    assert len(fake_mlx_batch.records["transcribe_calls"]) == 2
    assert fake_mlx_batch.records["audio_tower"] == []


@pytest.mark.parametrize("field", ["contexts", "languages"])
def test_decode_streams_rejects_length_mismatch(fake_mlx_batch, field):
    engine = _batch_engine(fake_mlx_batch, batch_size=4)
    streams = [_stream(engine, 1.0, sid=0), _stream(engine, 1.0, sid=1)]
    kwargs = {"contexts": [None, None], "languages": [None, None]}
    kwargs[field] = [None]
    with pytest.raises(ValueError, match=f"{field} 长度必须等于 streams 长度"):
        engine.decode_streams(streams, **kwargs)


# ══════════════════════════════════════════════ 4. Worker 侧微批调度契约


def _task(task_id="t1", task_type="file", *, socket_id="socket-a", samples=3200,
          is_final=False, offset=0.0, seq_no=0, language="auto", context=""):
    data = np.zeros(samples, dtype=np.float32).tobytes()
    return Task(
        type=task_type, data=data, offset=offset, overlap=0.0, task_id=task_id,
        socket_id=socket_id, is_final=is_final, time_start=0.0, time_submit=0.0,
        language=language, context=context, seq_no=seq_no,
    )


class _FakeStream:
    def __init__(self):
        self.result = RecognitionResult()
        self.audio = None

    def accept_waveform(self, sample_rate, audio):
        self.audio = audio


class BatchFakeEngine:
    """带 decode_streams 的假引擎：记录批调用与单条调用。"""

    def __init__(self, *, max_batch_size=8, batch_wait_ms=0, fail_batch=False,
                 single_text="单段文本", fail_indexes=None):
        self._max_batch_size = max_batch_size
        self._batch_wait_ms = batch_wait_ms
        self.fail_batch = fail_batch
        self.fail_indexes = set(fail_indexes or ())
        self.single_text = single_text
        self.batch_calls = []
        self.single_calls = []

    @property
    def capabilities(self):
        return [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    @property
    def max_batch_size(self):
        return self._max_batch_size

    @property
    def batch_wait_ms(self):
        return self._batch_wait_ms

    def create_stream(self, hotwords=None):
        return _FakeStream()

    def decode_stream(self, stream, context=None, language=None, **kwargs):
        self.single_calls.append({"context": context, "language": language})
        stream.result.text = self.single_text

    def decode_streams(self, streams, contexts=None, languages=None, **kwargs):
        self.batch_calls.append({
            "count": len(streams),
            "contexts": list(contexts) if contexts is not None else None,
            "languages": list(languages) if languages is not None else None,
        })
        if self.fail_batch:
            raise RuntimeError("gpu batch boom")
        for i, stream in enumerate(streams):
            if i in self.fail_indexes:
                stream.result.error = RuntimeError(f"segment {i} boom")
            else:
                stream.result.text = f"批文本{i}"

    def cleanup(self):
        pass


class _FakeAligner:
    def __init__(self, fail_on_text=None):
        self.calls = []
        self.fail_on_text = fail_on_text

    def align(self, audio, text, language, offset_sec):
        self.calls.append(text)
        if self.fail_on_text is not None and text == self.fail_on_text:
            raise RuntimeError("align boom")
        items = [SimpleNamespace(text=ch, start_time=float(i)) for i, ch in enumerate(text)]
        return SimpleNamespace(items=items)


class SinkQueue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class ListQueue:
    """按序吐任务的队列替身；耗尽后抛 queue.Empty。"""

    def __init__(self, items):
        self._items = list(items)

    def get(self, timeout=None):
        if not self._items:
            raise queue.Empty()
        return self._items.pop(0)

    def get_nowait(self):
        return self.get()


class TimedQueue:
    """按相对时刻吐任务的队列替身；严格遵守 get(timeout=...) 的有界等待。"""

    def __init__(self, schedule):
        self._schedule = list(schedule)
        self._start = time.monotonic()

    def get(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if not self._schedule:
                remaining = 0.0 if deadline is None else deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty()
                time.sleep(remaining)
                raise queue.Empty()
            at, item = self._schedule[0]
            wait = at - (time.monotonic() - self._start)
            if wait <= 0:
                self._schedule.pop(0)
                return item
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty()
                time.sleep(min(wait, remaining))
            else:
                time.sleep(wait)

    def get_nowait(self):
        return self.get(timeout=0)


class _VirtualClock:
    """受控单调时钟：仅供纯队列替身用例推进时间，不触碰实钟护栏用例。"""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class VirtualTimedQueue:
    """按受控时钟时刻吐任务的队列替身，不调用 time.sleep。"""

    def __init__(self, schedule, clock: _VirtualClock):
        self._schedule = list(schedule)
        self._clock = clock
        self._start = clock.monotonic()

    def get(self, timeout=None):
        deadline = None if timeout is None else self._clock.monotonic() + timeout
        while True:
            if not self._schedule:
                if deadline is not None:
                    self._clock.now = max(self._clock.now, deadline)
                raise queue.Empty()
            at, item = self._schedule[0]
            target = self._start + at
            if deadline is not None and target > deadline:
                self._clock.now = max(self._clock.now, deadline)
                raise queue.Empty()
            self._clock.now = max(self._clock.now, target)
            self._schedule.pop(0)
            return item

    def get_nowait(self):
        return self.get(timeout=0)


def _virtual_queue(monkeypatch, schedule):
    clock = _VirtualClock()
    monkeypatch.setattr(task_handler_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock, VirtualTimedQueue(schedule, clock)


def _handler(engine=None, queue_in=None, *, drain_batch=None):
    handler = TaskHandler(
        ListQueue([]) if queue_in is None else queue_in,
        SinkQueue(),
        ["socket-a"],
        WorkerState(),
        drain_batch=drain_batch,
    )
    if engine is not None:
        handler.set_engine(engine)
    return handler


# ------------------------------------------------------------ TaskBuffer.pop_batch


def test_pop_batch_returns_mic_immediately_with_files_buffered():
    """缓冲里已有 5 条 file 时插入 1 条 mic：只弹 mic，其余 file 原地不动。"""
    buffer = TaskBuffer(WorkerState())
    for i in range(5):
        buffer.enqueue(_task(f"f{i}", "file"))
    buffer.enqueue(_task("m0", "mic"))

    assert buffer.has_priority_task() is True
    batch = buffer.pop_batch(8)
    assert [t.type for t in batch] == ["mic"]
    assert batch[0].task_id == "m0"
    assert buffer.pending_count() == 5
    assert buffer.has_priority_task() is False


def test_pop_batch_returns_cmd_immediately():
    buffer = TaskBuffer(WorkerState())
    buffer.enqueue(_task("f0", "file"))
    buffer.enqueue(_task("c0", "cmd"))
    batch = buffer.pop_batch(8)
    assert [t.task_id for t in batch] == ["c0"]
    assert buffer.pending_count() == 1


def test_pop_batch_rotates_file_tasks_fairly():
    buffer = TaskBuffer(WorkerState())
    for task_id in ("A", "B"):
        for seg in range(3):
            buffer.enqueue(_task(task_id, "file", seq_no=seg))

    batch = buffer.pop_batch(4)
    assert [(t.task_id, t.seq_no) for t in batch] == [
        ("A", 0), ("B", 0), ("A", 1), ("B", 1),
    ]
    assert buffer.pending_count() == 2


def test_pop_batch_stops_before_a_priority_head():
    """某缓冲的新队首变成 cmd 时本批到此为止，cmd 留给下一轮零等待处理。"""
    buffer = TaskBuffer(WorkerState())
    buffer.enqueue(_task("A", "file", seq_no=0))
    buffer.enqueue(_task("A", "cmd", seq_no=1))
    batch = buffer.pop_batch(8)
    assert [t.type for t in batch] == ["file"]
    assert buffer.has_priority_task() is True


def test_pop_batch_empty_buffer_returns_empty_list():
    buffer = TaskBuffer(WorkerState())
    assert buffer.pop_batch(8) == []
    assert buffer.has_priority_task() is False
    assert buffer.has_final_task() is False
    assert buffer.pending_count() == 0


def test_has_final_task_scans_whole_buffer():
    buffer = TaskBuffer(WorkerState())
    buffer.enqueue(_task("A", "file", seq_no=0))
    assert buffer.has_final_task() is False
    buffer.enqueue(_task("A", "file", seq_no=1, is_final=True))
    assert buffer.has_final_task() is True


# ------------------------------------------------------ _coalesce_for_batch


def test_coalesce_skips_wait_when_disabled_or_already_full():
    handler = _handler(BatchFakeEngine(max_batch_size=8, batch_wait_ms=0))
    handler.buffer.enqueue(_task("A", "file"))
    started = time.monotonic()
    assert handler._coalesce_for_batch(8, 0) is True
    assert handler._coalesce_for_batch(1, 500) is True
    assert time.monotonic() - started < 0.05


def test_coalesce_does_not_wait_when_priority_or_final_present():
    handler = _handler(BatchFakeEngine(max_batch_size=8, batch_wait_ms=500))
    handler.buffer.enqueue(_task("m0", "mic"))
    started = time.monotonic()
    assert handler._coalesce_for_batch(8, 500) is True
    assert time.monotonic() - started < 0.05

    handler2 = _handler(BatchFakeEngine(max_batch_size=8, batch_wait_ms=500))
    handler2.buffer.enqueue(_task("A", "file", is_final=True))
    started = time.monotonic()
    assert handler2._coalesce_for_batch(8, 500) is True
    assert time.monotonic() - started < 0.05


def test_coalesce_breaks_immediately_when_mic_arrives(monkeypatch):
    """凑批窗口内一旦 mic 到达就立刻返回，耗时远小于 wait_ms。"""
    clock, queue_in = _virtual_queue(monkeypatch, [(0.05, _task("m0", "mic"))])
    handler = _handler(
        BatchFakeEngine(max_batch_size=8, batch_wait_ms=500),
        queue_in=queue_in,
    )
    handler.buffer.enqueue(_task("A", "file"))
    started = clock.monotonic()
    assert handler._coalesce_for_batch(8, 500) is True
    elapsed = clock.monotonic() - started
    assert elapsed < 0.3, f"mic 到达后未及时中断凑批：{elapsed:.3f}s"
    assert handler.buffer.has_priority_task() is True


def test_coalesce_breaks_immediately_when_final_segment_arrives(monkeypatch):
    clock, queue_in = _virtual_queue(
        monkeypatch, [(0.05, _task("B", "file", is_final=True))],
    )
    handler = _handler(
        BatchFakeEngine(max_batch_size=8, batch_wait_ms=500),
        queue_in=queue_in,
    )
    handler.buffer.enqueue(_task("A", "file"))
    started = clock.monotonic()
    assert handler._coalesce_for_batch(8, 500) is True
    elapsed = clock.monotonic() - started
    assert elapsed < 0.3, f"is_final 到达后未及时中断凑批：{elapsed:.3f}s"
    assert handler.buffer.has_final_task() is True


def test_coalesce_fills_up_to_target_batch(monkeypatch):
    clock, queue_in = _virtual_queue(monkeypatch, [
        (0.02, _task("A", "file", seq_no=1)),
        (0.04, _task("A", "file", seq_no=2)),
        (0.50, _task("A", "file", seq_no=3)),
    ])
    handler = _handler(
        BatchFakeEngine(max_batch_size=3, batch_wait_ms=500),
        queue_in=queue_in,
    )
    handler.buffer.enqueue(_task("A", "file", seq_no=0))
    started = clock.monotonic()
    assert handler._coalesce_for_batch(3, 500) is True
    elapsed = clock.monotonic() - started
    assert handler.buffer.pending_count() == 3
    assert elapsed < 0.3, f"凑满后未及时返回：{elapsed:.3f}s"


def test_coalesce_gives_up_after_bounded_window():
    handler = _handler(
        BatchFakeEngine(max_batch_size=8, batch_wait_ms=120),
        queue_in=TimedQueue([]),
    )
    handler.buffer.enqueue(_task("A", "file"))
    started = time.monotonic()
    assert handler._coalesce_for_batch(8, 120) is True
    elapsed = time.monotonic() - started
    assert 0.08 <= elapsed < 0.5, f"凑批窗口未按 wait_ms 有界返回：{elapsed:.3f}s"


def test_coalesce_returns_false_on_exit_sentinel(monkeypatch):
    _clock, queue_in = _virtual_queue(monkeypatch, [(0.02, None)])
    handler = _handler(
        BatchFakeEngine(max_batch_size=8, batch_wait_ms=500),
        queue_in=queue_in,
    )
    handler.buffer.enqueue(_task("A", "file"))
    assert handler._coalesce_for_batch(8, 500) is False


def test_coalesce_skips_inactive_owner_and_failed_tasks(monkeypatch):
    _clock, queue_in = _virtual_queue(monkeypatch, [
        (0.01, _task("gone", "file", socket_id="socket-gone")),
        (0.02, _task("dead", "file")),
        (0.03, _task("alive", "file", seq_no=1)),
    ])
    handler = _handler(
        BatchFakeEngine(max_batch_size=8, batch_wait_ms=200),
        queue_in=queue_in,
    )
    handler.failed_tasks.add(("ws", "socket-a", "dead"))
    handler.buffer.enqueue(_task("alive", "file", seq_no=0))
    assert handler._coalesce_for_batch(8, 200) is True
    task_ids = [t.task_id for buf in handler.buffer._buffers.values() for t in buf]
    assert task_ids == ["alive", "alive"]


# --------------------------------------------------- handle_audio_batch / pipeline


def test_batch_file_segments_share_one_decode_streams_call():
    """多条 file 段合并成一次 decode_streams，并按顺序回传 SegmentResult。"""
    engine = BatchFakeEngine(max_batch_size=8)
    aligner = _FakeAligner()
    handler = _handler(engine)
    handler.pipeline.aligner = aligner

    tasks = [_task("A", "file", seq_no=i, offset=i * 0.2) for i in range(3)]
    handler.handle_audio_batch(tasks)

    assert len(engine.batch_calls) == 1
    assert engine.batch_calls[0]["count"] == 3
    assert engine.batch_calls[0]["languages"] == ["auto"] * 3
    assert engine.single_calls == []

    segments = handler.queue_out.items
    assert len(segments) == 3
    assert [s.seq_no for s in segments] == [0, 1, 2]
    for i, segment in enumerate(segments):
        assert segment.error_code == ""
        assert segment.raw_text == f"批文本{i}"
        assert segment.tokens == list(f"批文本{i}")
        assert segment.timestamps == [float(k) for k in range(len(f"批文本{i}"))]
    assert aligner.calls == ["批文本0", "批文本1", "批文本2"]


def test_batch_decode_error_on_stream_isolated_to_that_segment():
    engine = BatchFakeEngine(max_batch_size=8, fail_indexes={1})
    handler = _handler(engine)
    handler.pipeline.aligner = _FakeAligner()

    tasks = [_task("A", "file", seq_no=i) for i in range(3)]
    handler.handle_audio_batch(tasks)

    segments = handler.queue_out.items
    assert [segment.error_code for segment in segments] == ["", "inference_failed", ""]
    assert segments[0].raw_text == "批文本0"
    assert "segment 1 boom" in segments[1].error_message
    assert segments[2].raw_text == "批文本2"


def test_empty_segment_skips_gpu_batch_and_stays_marked():
    engine = BatchFakeEngine(max_batch_size=8)
    handler = _handler(engine)
    handler.pipeline.aligner = _FakeAligner()

    tasks = [
        _task("A", "file", seq_no=0),
        _task("A", "file", seq_no=1, samples=100),  # < 1600 采样 → 跳过
        _task("A", "file", seq_no=2),
    ]
    handler.handle_audio_batch(tasks)

    assert engine.batch_calls[0]["count"] == 2
    segments = handler.queue_out.items
    assert [s.skipped_empty for s in segments] == [False, True, False]
    assert segments[1].tokens == []
    assert segments[1].raw_text == ""
    assert segments[0].raw_text == "批文本0"
    assert segments[2].raw_text == "批文本1"


def test_batch_failure_marks_every_task_failed():
    """decode_streams 整批抛异常：本批全部任务各回一条 inference_failed。"""
    engine = BatchFakeEngine(max_batch_size=8, fail_batch=True)
    handler = _handler(engine)
    handler.pipeline.aligner = _FakeAligner()

    tasks = [_task("A", "file", seq_no=0), _task("B", "file", seq_no=0)]
    handler.handle_audio_batch(tasks)

    segments = handler.queue_out.items
    assert len(segments) == 2
    assert all(s.error_code == "inference_failed" for s in segments)
    assert all("gpu batch boom" in s.error_message for s in segments)
    assert {s.task_id for s in segments} == {"A", "B"}
    assert ("ws", "socket-a", "A") in handler.failed_tasks
    assert ("ws", "socket-a", "B") in handler.failed_tasks


def test_single_segment_align_failure_does_not_kill_the_batch():
    """单段对齐失败只标该段失败，同批其余段照常交付。"""
    engine = BatchFakeEngine(max_batch_size=8)
    handler = _handler(engine)
    handler.pipeline.aligner = _FakeAligner(fail_on_text="批文本1")

    tasks = [_task("A", "file", seq_no=i) for i in range(3)]
    handler.handle_audio_batch(tasks)

    segments = handler.queue_out.items
    assert len(segments) == 3
    assert [s.error_code for s in segments] == ["", "inference_failed", ""]
    assert "align boom" in segments[1].error_message
    assert segments[0].raw_text == "批文本0"
    assert segments[2].raw_text == "批文本2"
    assert segments[2].tokens == list("批文本2")
    assert ("ws", "socket-a", "A") in handler.failed_tasks


def test_process_segments_batch_matches_process_segment_semantics():
    """批路径与单段路径对同一输入给出同构的 SegmentResult 字段。"""
    engine = BatchFakeEngine(max_batch_size=8, single_text="批文本0")
    aligner = _FakeAligner()
    pipeline = TaskPipeline(engine, None, aligner, WorkerState())

    task = _task("A", "file", seq_no=0, offset=1.5)
    single = pipeline.process_segment(task)
    batch = pipeline.process_segments_batch([task, _task("B", "file", seq_no=0)])[0]

    assert single.raw_text == batch.raw_text
    assert single.tokens == batch.tokens
    assert single.timestamps == batch.timestamps
    assert single.overlap == batch.overlap
    assert single.offset == batch.offset
    assert single.duration_delta == batch.duration_delta
    assert single.is_final == batch.is_final
    assert single.skipped_empty == batch.skipped_empty


# ------------------------------------------------------ drain_batch / 引擎护栏


def test_explicit_drain_batch_is_never_overridden_by_engine(monkeypatch):
    """多 Worker 池显式传 drain_batch=1 时，set_engine 不得把它放大。"""
    monkeypatch.setattr(ServerConfig, "drain_batch", 16)
    handler = _handler(BatchFakeEngine(max_batch_size=32), drain_batch=1)
    assert handler.drain_batch == 1


def test_default_drain_batch_grows_to_engine_batch_cap(monkeypatch):
    monkeypatch.setattr(ServerConfig, "drain_batch", 16)
    handler = _handler(BatchFakeEngine(max_batch_size=32))
    assert handler.drain_batch == 32


def test_default_drain_batch_unchanged_for_engine_without_batch_support(monkeypatch):
    monkeypatch.setattr(ServerConfig, "drain_batch", 16)
    from tests.harness.fake_engine import ProgrammableFakeEngine

    handler = _handler(ProgrammableFakeEngine())
    assert handler.drain_batch == 16


def test_loop_batches_file_segments_end_to_end():
    """真实 loop()：多条 file 段经 pop_batch 合成一次 decode_streams。"""
    engine = BatchFakeEngine(max_batch_size=8, batch_wait_ms=0)
    q_in: queue.Queue = queue.Queue()
    q_out: queue.Queue = queue.Queue()
    handler = TaskHandler(q_in, q_out, ["socket-a"], WorkerState())
    handler.set_engine(engine)
    handler.pipeline.aligner = _FakeAligner()

    thread = threading.Thread(target=handler.loop, daemon=True)
    thread.start()
    for i in range(3):
        q_in.put(_task("A", "file", seq_no=i))
    results = [q_out.get(timeout=5) for _ in range(3)]
    q_in.put(None)
    thread.join(timeout=5)
    assert not thread.is_alive()

    assert len(engine.batch_calls) == 1
    assert engine.batch_calls[0]["count"] == 3
    assert engine.single_calls == []
    assert [s.seq_no for s in results] == [0, 1, 2]


def test_loop_keeps_single_segment_path_for_engine_without_decode_streams():
    """护栏：不提供 decode_streams 的既有引擎仍逐条走 handle_audio_task。"""
    from tests.harness.fake_engine import ProgrammableFakeEngine

    engine = ProgrammableFakeEngine()
    q_in: queue.Queue = queue.Queue()
    q_out: queue.Queue = queue.Queue()
    handler = TaskHandler(q_in, q_out, ["socket-a"], WorkerState())
    handler.set_engine(engine)
    handler.pipeline.aligner = _FakeAligner()

    thread = threading.Thread(target=handler.loop, daemon=True)
    thread.start()
    for i in range(2):
        q_in.put(_task("A", "file", seq_no=i))
    results = [q_out.get(timeout=5) for _ in range(2)]
    q_in.put(None)
    thread.join(timeout=5)
    assert not thread.is_alive()

    assert engine.call_count == 2
    assert len(results) == 2
    assert all(isinstance(s, SegmentResult) for s in results)
    assert all(s.error_code == "" for s in results)
