# coding=utf-8
"""
Apple MLX 版 Qwen3-ASR 引擎适配层。

推理委托给第三方 PyPI 包 mlx-qwen3-asr 的 Session API，本层只做
「numpy 音频 → 调 MLX → 写回 stream.result.text」这一段，其余（标点外挂、
字级时间戳、text/text_accu 拼接）全部由 ModelLoader / TaskPipeline 处理。

decode_stream 处理流水线：
    stream.audio_data (float32/16k)
        │  None? ──► 直接返回（空音频早退）
        ▼
    断言音频不超过 chunk_size * 16000 采样
        ▼
    语言映射 get_language(ENGINE_QWEN_ASR, lang) → Qwen 英文明称
        ▼
    Session.transcribe(audio, return_timestamps=False[, language=...])
        ▼
    stream.result.text = result.text        ← Pipeline 只读这里

decode_streams（GPU 批解码）绕过 Session.transcribe 的 bs=1 逐段推理，直接驱动
底层 Qwen3ASRModel：音频塔一次前向跑一批、文本解码器用变长左填充 + 显式
attention mask 跑一批。数学上与 bs=1 逐条等价（实测 CER 差异 0.00%）。
段数超过 batch_size 时按音频采样长度升序分组后再切片，让同批长度相近，
左填充与 encoder 右填充最少；结果按原下标写回，调用方顺序不变。

设计约束（见 docs/archive/research/mlx-qwen-integration-plan.md 评审报告）：
  - mlx / mlx-qwen3-asr 仅 Apple Silicon → 延迟导入，放在 __init__ 内
  - 能力 [ASR, PUNC]，不声明 TIMESTAMPS（段级≠字级，交外挂 Aligner）
  - 初版单段路径不支持 context 续写（已知限制，见 TODOS.md）
  - 模型来源默认 HF repo id，首次运行联网下载（见 README / CLAUDE.md）
  - 可选 4/8-bit 组量化（MLXEngineConfig.quant_bits），与 MLXForceAligner 同源：
    加载后 quantize_model(group_size=64) → mx.eval → mx.clear_cache；默认 0 = FP16
"""
import sys
from dataclasses import dataclass
from typing import Optional, List, Sequence

import numpy as np

from ..base import BaseASREngine, RecognitionStream, EngineCapabilities
from ..language import get_language, ENGINE_QWEN_ASR
from .. import logger

# 左填充用的 PAD token：<|endoftext|>。必须与 model.audio_token_id（<|audio_pad|>）
# 不同，否则 _inject_audio_features 会把填充位当成音频占位符注入特征。
PAD_ID = 151643
# 解码终止符，与 mlx_qwen3_asr.generate.GenerationConfig.eos_token_ids 默认值一致
EOS_IDS = frozenset({151643, 151645})


@dataclass
class MLXEngineConfig:
    """qwen_asr_mlx 引擎配置。字段名须与 config_server.QwenASRMLXArgs 公开属性一致。"""
    model: str = "Qwen/Qwen3-ASR-0.6B"   # HF repo id 或本地模型目录
    dtype: Optional[str] = None          # 'float16' / 'bfloat16' / None=库默认
    chunk_size: float = 80.0             # 单段最大音频时长（秒）
    batch_size: int = 16                 # 单次 GPU 批解码段数上限；1 = 纯单段模式
    batch_wait_ms: int = 50              # Worker 凑批最大微等毫秒；0 = 不等待
    quant_bits: int = 0                  # 权重量化位数：0 = FP16 不量化；4 / 8 = 加载后组量化
    verbose: bool = False


def _build_left_padded_batch(prompt_tokens: Sequence[Sequence[int]], pad_id: int = PAD_ID):
    """把长度不等的 prompt 左填充到同一长度，返回纯 numpy 载荷。

    返回 (input_ids, position_ids, pad_lens)：
      input_ids:    (B, L_max) int32，真实 token 右对齐，左侧补 pad_id
      position_ids: (B, 3, L_max) int32，pad 位置填 0，真实区间为 0..L_b-1
      pad_lens:     每条样本的左填充长度

    纯 numpy 实现（不碰 mlx），单测可直接做数学级断言。
    """
    lengths = [len(tokens) for tokens in prompt_tokens]
    l_max = max(lengths)
    pad_lens = [l_max - length for length in lengths]
    input_ids = np.full((len(prompt_tokens), l_max), pad_id, dtype=np.int32)
    position_ids = np.zeros((len(prompt_tokens), 3, l_max), dtype=np.int32)
    for b, tokens in enumerate(prompt_tokens):
        pad = pad_lens[b]
        input_ids[b, pad:] = np.asarray(tokens, dtype=np.int32)
        positions = np.arange(lengths[b], dtype=np.int32)
        position_ids[b, :, pad:] = positions[None, :]
    return input_ids, position_ids, pad_lens


def _build_prefill_mask(pad_lens: Sequence[int], l_max: int):
    """构造 prefill 阶段 (B, 1, L_max, L_max) 加性注意力掩码（纯 numpy）。

    全部 pad_lens 为 0（等长批）时返回 None，走 TextDecoder 自建因果掩码的
    无额外开销快路径。

    有效位置为 (j <= i and j >= pad) 或 (i < pad and j == i)：
      - 前者：真实 query 看不到左侧填充，同时保留批内因果性；
      - 后者：pad 行只看自己，避免整行 -inf 进 softmax 产出 NaN。
    """
    if all(pad == 0 for pad in pad_lens):
        return None
    idx = np.arange(l_max)
    query = idx[None, :, None]                                    # (1, L, 1)
    key = idx[None, None, :]                                      # (1, 1, L)
    pad = np.asarray(pad_lens, dtype=np.int64)[:, None, None]     # (B, 1, 1)
    valid = ((key <= query) & (key >= pad)) | ((query < pad) & (key == query))
    mask = np.where(valid, np.float32(0.0), np.float32(-np.inf))
    return mask[:, None, :, :]                                    # (B, 1, L, L)


def _build_step_mask(pad_lens: Sequence[int], key_len: int):
    """构造单步解码 (B, 1, 1, key_len) 加性掩码（纯 numpy）；等长批返回 None。

    单 query 天然看到全部历史 key，因此只需遮掉左侧填充区间。
    """
    if all(pad == 0 for pad in pad_lens):
        return None
    pad = np.asarray(pad_lens, dtype=np.int64)[:, None]           # (B, 1)
    valid = np.arange(key_len)[None, :] >= pad                    # (B, key_len)
    mask = np.where(valid, np.float32(0.0), np.float32(-np.inf))
    return mask[:, None, None, :]                                 # (B, 1, 1, key_len)


def _build_step_positions(lengths: Sequence[int], step_idx: int):
    """第 step_idx 步解码的 MRoPE 位置 (B, 3, 1)，每条为 L_b + step_idx。

    与 bs=1 的 `seq_len + step_idx` 完全一致：左填充不占用位置编号。
    """
    positions = np.asarray(lengths, dtype=np.int32) + step_idx
    return np.repeat(positions[:, None, None], 3, axis=1)         # (B, 3, 1)


class QwenASRMLXStream(RecognitionStream):
    """MLX Qwen-ASR 识别流：仅缓存整段音频，推理时一次性喂入。"""
    def __init__(self, sample_rate: int = 16000):
        super().__init__(sample_rate)
        self.audio_data: Optional[np.ndarray] = None

    def accept_waveform(self, sample_rate: int, audio: np.ndarray):
        self.sample_rate = sample_rate
        self.audio_data = audio.astype(np.float32)


class QwenASRMLXEngine(BaseASREngine):
    """委托 mlx-qwen3-asr Session 的薄适配层。"""

    def __init__(self, config: MLXEngineConfig):
        super().__init__(config)
        # 批解码开关：非法值必须在加载模型前就报错，不能拖到推理阶段
        if int(config.batch_size) < 1:
            raise ValueError(f"batch_size 必须 >= 1，当前值: {config.batch_size}")
        if int(config.batch_wait_ms) < 0:
            raise ValueError(f"batch_wait_ms 必须 >= 0，当前值: {config.batch_wait_ms}")
        # 量化位数同理：加载模型要下载 / 转换数 GB 权重，非法值必须先报错
        if config.quant_bits not in (0, 4, 8):
            raise ValueError(f"MLX ASR quant_bits 必须是 0、4 或 8，当前值: {config.quant_bits}")
        # 延迟导入：mlx / mlx-qwen3-asr 仅 Apple Silicon 可用，
        # 绝不能在模块顶层 import，否则污染跨平台打包链。
        try:
            from mlx_qwen3_asr import Session
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "无法导入 mlx_qwen3_asr。qwen_asr_mlx 引擎仅支持 Apple Silicon (arm64 macOS)，"
                "且需安装依赖：pip install mlx mlx-qwen3-asr（见 requirements-server-macos.txt）。"
                f"\n原始错误：{e}"
            ) from e

        kwargs = {"model": config.model}
        if config.dtype:
            # Session 期望 mx.Dtype（非字符串，已核 mlx-qwen3-asr 0.3.5 源码无字符串强转），
            # 把配置里的 dtype 名映射成 mlx.core 的 dtype 对象。
            import mlx.core as mx
            if not hasattr(mx, config.dtype):
                raise RuntimeError(
                    f"无效的 dtype '{config.dtype}'，应为 mlx.core 支持的 dtype 名（如 float16 / bfloat16）"
                )
            kwargs["dtype"] = getattr(mx, config.dtype)

        logger.info(
            f"加载 MLX Qwen3-ASR：model={config.model}, "
            f"dtype={config.dtype or '默认'}, quant_bits={config.quant_bits}"
        )
        try:
            self._session = Session(**kwargs)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"加载 MLX 模型失败：model={config.model}。"
                "若为 HF repo id，首次运行需联网下载权重；也可改用本地模型目录。"
                f"\n原始错误：{e}"
            ) from e

        # 假 Session（单测）没有 .model，跳过即可，不影响无 mlx 环境的用例。
        model = getattr(self._session, "model", None)
        if model is not None:
            import mlx.core as mx
            if config.quant_bits in (4, 8):
                # 与 MLXForceAligner 同源的组量化：原地替换线性层权重，先量化再 eval 落图
                from mlx_qwen3_asr.convert import quantize_model
                quantize_model(model, bits=config.quant_bits, group_size=64)
            # load_model() 转换权重 / 量化都会暂存缓冲（FP16 约 4.7GB）；
            # eval 落图 + 清缓存把它还回去。
            mx.eval(model.parameters())
            mx.clear_cache()

    @property
    def capabilities(self) -> List[EngineCapabilities]:
        # 不声明 TIMESTAMPS：MLX 段级时间戳与主线字级 token 契约不符，交外挂 Aligner。
        return [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    @property
    def max_batch_size(self) -> int:
        """单次 GPU 批解码段数上限，供 TaskHandler 决定凑批目标。"""
        return int(self.config.batch_size)

    @property
    def batch_wait_ms(self) -> int:
        """长文件凑批最大微等毫秒数，供 TaskHandler 决定凑批窗口。"""
        return int(self.config.batch_wait_ms)

    def create_stream(self, hotwords: Optional[str] = None) -> QwenASRMLXStream:
        return QwenASRMLXStream()

    def decode_stream(self, stream: QwenASRMLXStream, context: Optional[str] = None,
                      language: Optional[str] = None, **kwargs):
        if stream.audio_data is None:
            return

        audio = stream.audio_data
        # 服务端保证分段不超过引擎上限；违反时失败，不能静默丢弃尾部。
        max_samples = int(self.config.chunk_size * 16000)
        if len(audio) > max_samples:
            actual_seconds = len(audio) / 16000
            raise ValueError(
                f"音频时长 {actual_seconds:.3f}s 超过 chunk_size 上限 "
                f"{self.config.chunk_size:.3f}s"
            )

        # mic 路径只要文本，时间戳交外挂 Aligner；初版不支持 context（见 TODOS.md）
        t_kwargs = {"return_timestamps": False}
        if language:
            mapped = get_language(ENGINE_QWEN_ASR, language)
            if mapped:
                t_kwargs["language"] = mapped

        result = self._session.transcribe(audio, **t_kwargs)
        stream.result.text = (getattr(result, "text", None) or "")

    def update_hotwords(self, hotwords: List[str]):
        # MLX 封装未支持热词/prompt 注入；客户端音素 RAG 热词兜底。
        pass

    def decode_streams(self, streams: List[QwenASRMLXStream],
                       contexts: Optional[List[Optional[str]]] = None,
                       languages: Optional[List[Optional[str]]] = None,
                       **kwargs):
        """变长左填充无损 GPU 批解码：一次前向跑一批段，文本写回各 stream。

        单条 / batch_size<=1 / 全部空流时退回 decode_stream，单条路径完全不变。
        任何超 chunk_size 的输入在发起 GPU 计算前就拒绝，不截断、不跳过。
        段数超过 batch_size 时按音频采样长度升序分组后再切片（见下方注释）。
        """
        if not streams:
            return
        for name, values in (("contexts", contexts), ("languages", languages)):
            if values is not None and len(values) != len(streams):
                raise ValueError(
                    f"{name} 长度必须等于 streams 长度：{len(values)} != {len(streams)}"
                )

        # 空流不进 GPU 批（保持其 result.text 为空串）
        indices = [i for i, s in enumerate(streams) if s.audio_data is not None]
        if not indices:
            return

        # 超上限检查按段进行；非法段记录自身错误并排除出 GPU 批，其余段继续。
        max_samples = int(self.config.chunk_size * 16000)
        valid_indices = []
        for i in indices:
            streams[i].result.error = None
            audio = streams[i].audio_data
            try:
                if len(audio) > max_samples:
                    actual_seconds = len(audio) / 16000
                    raise ValueError(
                        f"音频时长 {actual_seconds:.3f}s 超过 chunk_size 上限 "
                        f"{self.config.chunk_size:.3f}s"
                    )
            except ValueError as exc:
                streams[i].result.error = exc
                continue
            valid_indices.append(i)
        indices = valid_indices
        if not indices:
            return

        batch_contexts = [contexts[i] if contexts is not None else None for i in indices]
        batch_languages = [languages[i] if languages is not None else None for i in indices]
        if len(indices) == 1 or self.config.batch_size <= 1:
            for i, context, language in zip(indices, batch_contexts, batch_languages):
                self.decode_stream(streams[i], context=context, language=language, **kwargs)
            return

        size = int(self.config.batch_size)
        if len(indices) > size:
            # 超批：按音频采样长度升序（稳定排序，等长保持原顺序）分组后再切片。
            # 音频塔右填充与文本解码器左填充、KV cache 与 token 预算都按批内
            # 最长者计，长短混批会把整批拖到最长那条的算力与显存上。
            # 只重排送 GPU 的顺序；结果写回 streams[i]，与批内位置无关。
            indices = sorted(indices, key=lambda i: len(streams[i].audio_data))
            batch_contexts = [contexts[i] if contexts is not None else None for i in indices]
            batch_languages = [languages[i] if languages is not None else None for i in indices]
        for start in range(0, len(indices), size):
            chunk = indices[start:start + size]
            self._decode_batch_mlx(
                [streams[i] for i in chunk],
                batch_contexts[start:start + size],
                batch_languages[start:start + size],
            )

    def _decode_batch_mlx(self, streams: List[QwenASRMLXStream],
                          contexts: List[Optional[str]],
                          languages: List[Optional[str]]):
        """一批段的 GPU 批解码：音频塔批前向 + 左填充文本解码器批自回归。"""
        import mlx.core as mx
        from mlx_qwen3_asr.audio import compute_features
        from mlx_qwen3_asr.generate import detect_repetition, resolve_max_new_tokens
        from mlx_qwen3_asr.tokenizer import parse_asr_output

        session = self._session
        model = session.model
        tokenizer = session.tokenizer
        if PAD_ID == model.audio_token_id:
            raise RuntimeError(
                f"PAD_ID({PAD_ID}) 不得等于 audio_token_id({model.audio_token_id})，"
                "否则左填充位会被当成音频占位符注入特征"
            )

        # --- 1. 特征：逐条算 mel，再右填充 0 到批内最长帧数 ---
        frame_lens = []
        mel_rows = []
        for stream in streams:
            mel, feature_lens = compute_features(stream.audio_data)
            mel_np = np.asarray(mel, dtype=np.float32)
            # compute_features 返回 (1, n_mels, n_frames)，去掉批维
            mel_rows.append(mel_np[0] if mel_np.ndim == 3 else mel_np)
            frame_lens.append(int(feature_lens[0].item()))
        max_frames = max(frame_lens)
        n_mels = mel_rows[0].shape[0]
        mel_batch = np.zeros((len(streams), n_mels, max_frames), dtype=np.float32)
        for b, mel in enumerate(mel_rows):
            mel_batch[b, :, :frame_lens[b]] = mel
        audio_features, out_lens = model.audio_tower(
            mx.array(mel_batch).astype(session.dtype),
            mx.array(frame_lens, dtype=mx.int32),
        )

        # --- 2. 逐条构造 prompt（各自 n_audio_tokens / language / context）---
        mapped_langs = [
            get_language(ENGINE_QWEN_ASR, language) if language else None
            for language in languages
        ]
        prompt_tokens = [
            tokenizer.build_prompt_tokens(
                n_audio_tokens=int(out_lens[b].item()),
                language=mapped_langs[b],
                context=contexts[b] or "",
            )
            for b in range(len(streams))
        ]
        lengths = [len(tokens) for tokens in prompt_tokens]

        # --- 3. 左填充 + MRoPE 位置 + prefill 掩码 ---
        input_ids_np, position_ids_np, pad_lens = _build_left_padded_batch(prompt_tokens)
        l_max = input_ids_np.shape[1]
        input_ids = mx.array(input_ids_np)
        position_ids = mx.array(position_ids_np)

        embeds = model._embed_tokens(input_ids, validate_input_ids=True)
        audio_mask = input_ids == model.audio_token_id
        embeds = model._inject_audio_features(embeds, audio_features, audio_mask)
        mask_dtype = embeds.dtype

        per_sample_max_new = [
            resolve_max_new_tokens(None, audio_duration_sec=len(s.audio_data) / 16000.0)
            for s in streams
        ]
        max_new = max(per_sample_max_new)
        cache = model.create_cache(max_seq_len=l_max + max_new + 4)

        prefill_mask_np = _build_prefill_mask(pad_lens, l_max)
        prefill_mask = (
            None if prefill_mask_np is None
            else mx.array(prefill_mask_np).astype(mask_dtype)
        )
        hidden = model.model(
            inputs_embeds=embeds,
            position_ids=position_ids,
            attention_mask=prefill_mask,
            cache=cache,
        )
        logits = model.lm_head(hidden[:, -1:, :])
        next_tokens = mx.argmax(logits[:, -1, :], axis=-1)

        # --- 4. 批自回归：每条独立终止（EOS / 重复 / 自身 token 预算）---
        generated: List[List[int]] = [[] for _ in streams]
        finished = [False] * len(streams)

        def collect(tokens_mx):
            for b, token in enumerate(tokens_mx.tolist()):
                if finished[b]:
                    continue
                generated[b].append(token)
                if (token in EOS_IDS
                        or detect_repetition(generated[b])
                        or len(generated[b]) >= per_sample_max_new[b]):
                    finished[b] = True

        collect(next_tokens)
        for step_idx in range(max_new - 1):
            if all(finished):
                break
            # 本步新 token 也会写进 KV cache，key 长度 = L_max + step_idx + 1
            step_mask_np = _build_step_mask(pad_lens, l_max + step_idx + 1)
            step_mask = (
                None if step_mask_np is None
                else mx.array(step_mask_np).astype(mask_dtype)
            )
            step_embeds = model._embed_tokens(next_tokens[:, None], validate_input_ids=False)
            hidden = model.model(
                inputs_embeds=step_embeds,
                position_ids=mx.array(_build_step_positions(lengths, step_idx)),
                attention_mask=step_mask,
                cache=cache,
            )
            logits = model.lm_head(hidden)
            next_tokens = mx.argmax(logits[:, -1, :], axis=-1)
            collect(next_tokens)

        # --- 5. 收尾：与 bs=1 一致剥掉末尾 EOS，再解析成纯文本 ---
        for b, stream in enumerate(streams):
            tokens = generated[b]
            if tokens and tokens[-1] in EOS_IDS:
                tokens = tokens[:-1]
            raw_text = tokenizer.decode(tokens)
            _, text = parse_asr_output(raw_text, user_language=mapped_langs[b])
            stream.result.text = text or ""

    def cleanup(self):
        # 丢弃 Session 引用，由 GC 释放 Metal 显存；再清一次 MLX 缓冲池。
        self._session = None
        if 'mlx.core' in sys.modules:
            sys.modules['mlx.core'].clear_cache()
