# coding: utf-8
"""SenseVoice-Sherpa 高速识别引擎适配器。

基于 sherpa-onnx C++ 内核（OfflineRecognizer.from_sense_voice）直接加载
官方 int8 模型 sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17，
原生自带标点、ITN 与 CTC 字级时间戳，支持中/英/粤/日/韩 5 语种，
无需外置标点模型与强制对齐器。

注意：模型语言在构造期绑定（language='auto' 时由模型自动路由）；
provider 固定 CPU（已实测 CoreML 慢 7~10 倍）；不支持热词。
"""
import sherpa_onnx
import numpy as np
from dataclasses import dataclass
from typing import List, Optional

from ..base import BaseASREngine, RecognitionStream, EngineCapabilities
from core import get_logger

logger = get_logger('server')


@dataclass
class SenseVoiceSherpaConfig:
    """SenseVoice-Sherpa 引擎配置参数（字段与 config_server.SenseVoiceSherpaArgs 严格一致）"""
    model: str
    tokens: str
    num_threads: int = 4
    sample_rate: int = 16000
    feature_dim: int = 80
    decoding_method: str = 'greedy_search'
    provider: str = 'cpu'
    language: str = 'auto'
    use_itn: bool = True
    debug: bool = False


class SenseVoiceSherpaStream(RecognitionStream):
    """
    SenseVoice-Sherpa 识别流包装类
    转发调用至 sherpa_onnx.OfflineStream 并暴露标准结果接口
    """
    def __init__(self, recognizer: sherpa_onnx.OfflineRecognizer, sample_rate: int = 16000):
        super().__init__(sample_rate)
        self.internal_stream = recognizer.create_stream()

    def accept_waveform(self, sample_rate: int, audio: np.ndarray):
        self.internal_stream.accept_waveform(sample_rate, audio.astype(np.float32))


class SenseVoiceSherpaEngine(BaseASREngine):
    """
    SenseVoice-Sherpa 识别引擎适配器

    声明能力：ASR, PUNC, TIMESTAMPS
    不支持：HOTWORDS（sherpa-onnx SenseVoice 无动态热词接口）
    """

    @staticmethod
    def _align_boundary_whitespace(
        text: str,
        tokens: List[str],
        timestamps: List[float],
    ):
        """对齐 token 序列首尾空白，使 "".join(tokens) == text。

        sherpa-onnx 返回的 res.text 已被 strip，但 SentencePiece/BPE 首 token
        在某些语种（如韩语）可能带前导空格，或首/尾出现独立空白 token。
        仅当 join 不等于 text 且裁掉首 token 左侧空白、尾 token 右侧空白后
        恰好等于 text 时才裁剪：被裁空变成 '' 的边界 token 与其 timestamp
        一并移除，非空边界 token 仅 strip 对应侧空白并保留原 timestamp。
        无法对齐时原样返回，由调用方按契约显式报错。
        """
        tokens = list(tokens)
        timestamps = list(timestamps)
        if "".join(tokens) == text:
            return tokens, timestamps

        # 候选裁剪结果：先验证能精确对齐再落地，避免破坏未知形态的错位
        candidate = list(tokens)
        if candidate:
            candidate[0] = candidate[0].lstrip()
        if candidate:
            candidate[-1] = candidate[-1].rstrip()
        if candidate and "".join(candidate) == text:
            new_tokens: List[str] = []
            new_timestamps: List[float] = []
            for token, ts in zip(candidate, timestamps):
                if token == '':
                    # 被裁空的边界 token 连同其 timestamp 一并移除
                    continue
                new_tokens.append(token)
                new_timestamps.append(ts)
            return new_tokens, new_timestamps
        return tokens, timestamps

    @staticmethod
    def _parse_lang(lang_raw: str) -> Optional[str]:
        """解析模型语言标签：形如 '<|zh|>' 剥离 '<|' 与 '|>'；空串返回 None。"""
        if not lang_raw:
            return None
        if lang_raw.startswith('<|') and lang_raw.endswith('|>'):
            lang_raw = lang_raw[2:-2]
        return lang_raw or None

    def __init__(self, config: SenseVoiceSherpaConfig):
        super().__init__(config)
        logger.debug(f"正在初始化 SenseVoiceSherpaEngine，配置: {self.config}")

        params = {
            'model': self.config.model,
            'tokens': self.config.tokens,
            'num_threads': self.config.num_threads,
            'sample_rate': self.config.sample_rate,
            'feature_dim': self.config.feature_dim,
            'decoding_method': self.config.decoding_method,
            'provider': self.config.provider,
            'language': self.config.language,
            'use_itn': self.config.use_itn,
            'debug': self.config.debug,
        }
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(**params)

    @property
    def capabilities(self) -> List[EngineCapabilities]:
        """声明具备的能力（原生标点与字级时间戳；不声明 HOTWORDS）"""
        return [
            EngineCapabilities.ASR,
            EngineCapabilities.PUNC,
            EngineCapabilities.TIMESTAMPS,
        ]

    def create_stream(self, hotwords: Optional[str] = None) -> SenseVoiceSherpaStream:
        """创建包装后的识别流；引擎不声明 HOTWORDS，传入热词时仅提示并忽略。"""
        if hotwords:
            logger.debug("SenseVoiceSherpaEngine 不支持热词，传入的热词已忽略")
        return SenseVoiceSherpaStream(self.recognizer, sample_rate=self.config.sample_rate)

    def decode_stream(
        self,
        stream: SenseVoiceSherpaStream,
        context: Optional[str] = None,
        language: Optional[str] = None,
        **kwargs
    ):
        """解码识别流并同步结果（底层异常一律原样上抛，绝不吞错）。"""
        if context:
            logger.debug("SenseVoiceSherpaEngine 不支持解码 context，已忽略")
        if language and language != 'auto' and language != self.config.language:
            logger.debug(
                f"Sherpa-onnx SenseVoice 语言在构造期绑定 (language='{self.config.language}')，"
                f"任务级语言设置 '{language}' 已忽略"
            )

        # 1. 调用内核解码：sherpa-onnx / ONNXRuntime 抛出的异常不捕获、不上报即上抛
        self.recognizer.decode_stream(stream.internal_stream)

        # 2. 读取内核结果并做契约校验
        res = stream.internal_stream.result
        raw_text = res.text or ""
        raw_tokens = list(res.tokens)
        raw_timestamps = list(res.timestamps)

        if len(raw_tokens) != len(raw_timestamps):
            raise RuntimeError(
                f"SENSEVOICE_SHERPA_TIMESTAMP_MISMATCH: "
                f"tokens={len(raw_tokens)}, timestamps={len(raw_timestamps)}"
            )
        if raw_text.strip() and not raw_tokens:
            raise RuntimeError(f"SENSEVOICE_SHERPA_EMPTY_TOKENS: text_len={len(raw_text)}")

        # 3. 首尾空白对齐（韩语等语种首 token 可能带前导空格而 text 已被 strip）
        tokens, timestamps = self._align_boundary_whitespace(raw_text, raw_tokens, raw_timestamps)
        joined = "".join(tokens)
        if joined != raw_text:
            raise RuntimeError(
                f"SENSEVOICE_SHERPA_TOKEN_TEXT_MISMATCH: "
                f"join(tokens)={joined!r}, text={raw_text!r}"
            )

        # 4. 同步标准结果结构
        stream.result.text = raw_text
        stream.result.tokens = tokens
        stream.result.timestamps = timestamps
        stream.result.language = self._parse_lang(getattr(res, 'lang', ''))

    def update_hotwords(self, hotwords: List[str]):
        """SenseVoice-Sherpa 暂不支持动态更新热词"""
        pass

    def cleanup(self):
        """释放资源"""
        self.recognizer = None
