# coding: utf-8
"""
Qwen3-ASR vLLM OpenAI HTTP 侧车适配层。

decode_streams 把一批 float32 波形打成 WAV，用 aiohttp 并发投递到
``{base_url}/v1/chat/completions`` 或 ``{base_url}/v1/audio/transcriptions``，
再按输入顺序把剥掉 ``<asr_text>`` 标签后的文本写回各 stream。

失败可见性：侧车单段 HTTP 非 200、超时、网络错误、非法 JSON 或缺少文本字段记录到对应 stream.result.error；批外资源故障仍整批抛出。不重试、不降级成空串。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from typing import List, Optional

import aiohttp
import numpy as np

from ..base import BaseASREngine, EngineCapabilities, RecognitionStream
from ..language import ENGINE_QWEN_ASR, LANGUAGE_MAP, get_language
from .. import logger

_ASR_TEXT_MARK = "<asr_text>"
# vLLM /v1/audio/transcriptions 接受的 ISO 短码。键为小写统一名、英文名或 ISO 码。
_ISO_LANGUAGE_ALIASES = {
    "chinese": "zh", "mandarin": "zh", "zh": "zh", "cmn": "zh",
    "english": "en", "en": "en",
    "cantonese": "yue", "yue": "yue",
    "japanese": "ja", "ja": "ja",
    "korean": "ko", "ko": "ko",
    "arabic": "ar", "ar": "ar",
    "german": "de", "de": "de",
    "french": "fr", "fr": "fr",
    "spanish": "es", "es": "es",
    "portuguese": "pt", "pt": "pt",
    "indonesian": "id", "id": "id",
    "italian": "it", "it": "it",
    "russian": "ru", "ru": "ru",
    "thai": "th", "th": "th",
    "vietnamese": "vi", "vi": "vi",
    "turkish": "tr", "tr": "tr",
    "hindi": "hi", "hi": "hi",
    "malay": "ms", "ms": "ms",
    "dutch": "nl", "nl": "nl",
    "swedish": "sv", "sv": "sv",
    "danish": "da", "da": "da",
    "finnish": "fi", "fi": "fi",
    "polish": "pl", "pl": "pl",
    "czech": "cs", "cs": "cs",
    "filipino": "fil", "fil": "fil", "tl": "fil", "tagalog": "fil",
    "persian": "fa", "farsi": "fa", "fa": "fa",
    "greek": "el", "el": "el",
    "romanian": "ro", "ro": "ro",
    "hungarian": "hu", "hu": "hu",
    "macedonian": "mk", "mk": "mk",
}


@dataclass
class VLLMEngineConfig:
    """字段名必须与 config_server.QwenASRVLLMArgs 的公开类属性严格一一对应。"""

    base_url: str = "http://127.0.0.1:8018"
    model: str = "Qwen/Qwen3-ASR-1.7B"
    api_key: str = ""
    endpoint: str = "chat"
    chunk_size: float = 80.0
    batch_size: int = 16
    batch_wait_ms: int = 50
    timeout_sec: float = 120.0
    max_tokens: int = 512
    temperature: float = 0.0
    frequency_penalty: float = 0.1


class QwenASRVLLMStream(RecognitionStream):
    """缓存整段 float32 波形，推理时一次性编码成 WAV 投递给侧车。"""

    def __init__(self, sample_rate: int = 16000):
        super().__init__(sample_rate)
        self.audio_data: Optional[np.ndarray] = None

    def accept_waveform(self, sample_rate: int, audio: np.ndarray):
        self.sample_rate = sample_rate
        self.audio_data = np.asarray(audio, dtype=np.float32)


def encode_pcm16_wav_bytes(audio: np.ndarray, sr: int = 16000) -> bytes:
    """把 float32 波形裁到 [-1, 1] 后写成 16kHz 单声道 PCM16 WAV。"""
    samples = np.asarray(audio, dtype=np.float32)
    if samples.ndim != 1:
        raise ValueError(f"音频必须是一维波形，当前维度: {samples.ndim}")
    if isinstance(sr, bool) or not isinstance(sr, int) or sr <= 0:
        raise ValueError(f"采样率必须是正整数，当前值: {sr!r}")
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = np.rint(clipped * 32767.0).astype("<i2")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sr)
        wav_file.writeframes(pcm.tobytes())
    return buffer.getvalue()


def strip_qwen3_asr_tags(text: str) -> str:
    """按 ``<asr_text>`` 从右切开，只保留后半段并去掉首尾空白。"""
    if not isinstance(text, str):
        raise ValueError(f"识别文本必须是字符串，当前类型: {type(text).__name__}")
    if _ASR_TEXT_MARK in text:
        return text.rsplit(_ASR_TEXT_MARK, 1)[1].strip()
    return text.strip()


def normalize_iso_language(language: Optional[str]) -> Optional[str]:
    """把统一语言名或 BCP-47 标签规范成 transcriptions 接口的 ISO 短码。

    None、空串、auto、none 表示不指定语种。无法识别的显式语种抛 ValueError，
    绝不静默退回自动检测。
    """
    if language is None:
        return None
    if not isinstance(language, str):
        raise ValueError(f"无法识别的语种: {language!r}")
    text = language.strip()
    if not text or text.lower() in {"auto", "none"}:
        return None
    key = text.lower().replace("_", "-")
    if key in _ISO_LANGUAGE_ALIASES:
        return _ISO_LANGUAGE_ALIASES[key]
    primary = key.split("-", 1)[0]
    if primary in _ISO_LANGUAGE_ALIASES:
        return _ISO_LANGUAGE_ALIASES[primary]
    raise ValueError(f"无法识别的语种: {language}")


def _validate_frequency_penalty(name: str, value) -> float:
    """校验 frequency_penalty 为 [0.0, 2.0] 内的有限数值，非法立即抛 ValueError。

    拒绝 bool（bool 是 int 子类，True 会被误当 1.0）、非数值、NaN/inf 与越界。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} 必须是 [0.0, 2.0] 内的有限数值，当前值: {value!r}"
        )
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 2.0:
        raise ValueError(
            f"{name} 必须是 [0.0, 2.0] 内的有限数值，当前值: {value!r}"
        )
    return number


def build_chat_payload(
    wav_bytes: bytes,
    *,
    model: str,
    language: Optional[str] = None,
    context: str = "",
    temperature: float = 0.0,
    max_tokens: int = 512,
    frequency_penalty: float = 0.0,
) -> dict:
    """构造 ``/v1/chat/completions`` 请求体。context 非空白时带 system message。

    frequency_penalty 校验 [0.0, 2.0] 有限数值（非法立即抛 ValueError）；
    仅当 > 0.0 时写入请求体，等于 0.0 时省略该键：既保持
    CW_VLLM_FREQUENCY_PENALTY=0 完全禁用的语义，也兼容拒绝未知参数的严格代理。
    """
    if not isinstance(wav_bytes, (bytes, bytearray)):
        raise ValueError("wav_bytes 必须是字节串")
    if not isinstance(context, str):
        raise ValueError(f"context 必须是字符串，当前类型: {type(context).__name__}")
    penalty = _validate_frequency_penalty("frequency_penalty", frequency_penalty)
    encoded = base64.b64encode(bytes(wav_bytes)).decode("ascii")
    content: list = [
        {
            "type": "audio_url",
            "audio_url": {"url": f"data:audio/wav;base64,{encoded}"},
        }
    ]
    if language is not None:
        if not isinstance(language, str):
            raise ValueError(f"language 必须是字符串，当前类型: {type(language).__name__}")
        if language.strip():
            content.append({"type": "text", "text": f"Transcribe in {language}."})
    messages = []
    if context.strip():
        messages.append({"role": "system", "content": context})
    messages.append({"role": "user", "content": content})
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if penalty > 0.0:
        payload["frequency_penalty"] = float(penalty)
    return payload


def _resolve_language(language: Optional[str], endpoint: str) -> Optional[str]:
    """统一语言码先走 Qwen 英文名；表外的显式语种原样保留，不静默丢弃。"""
    if language is None:
        resolved: Optional[str] = None
    elif not isinstance(language, str):
        raise ValueError(f"language 必须是字符串或 None，当前类型: {type(language).__name__}")
    else:
        text = language.strip()
        if not text or text.lower() in {"auto", "none"}:
            resolved = None
        else:
            lowered = text.lower()
            mapped = get_language(ENGINE_QWEN_ASR, lowered)
            if lowered in LANGUAGE_MAP:
                resolved = mapped
            else:
                resolved = text
    if endpoint == "transcriptions":
        return normalize_iso_language(resolved)
    return resolved


class QwenASRVLLMEngine(BaseASREngine):
    """把一批音频并发打到 vLLM OpenAI 兼容端点的薄适配层。"""

    def __init__(self, config: VLLMEngineConfig):
        super().__init__(config)
        self._session: Optional[aiohttp.ClientSession] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self._normalize_config()
        self._probe_health()
        self._loop = asyncio.new_event_loop()
        logger.info(
            "qwen_asr_vllm 侧车健康检查通过: "
            f"base_url={self.config.base_url} model={self.config.model} "
            f"endpoint={self.config.endpoint}"
        )

    def _normalize_config(self) -> None:
        cfg = self.config

        def require_int(name: str, value, minimum: int) -> int:
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} 必须是 >= {minimum} 的整数，当前值: {value!r}")
            return value

        def require_finite(name: str, value, *, positive: bool) -> float:
            label = "有限正数" if positive else "有限非负数"
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必须是{label}，当前值: {value!r}")
            number = float(value)
            ok = math.isfinite(number) and (number > 0 if positive else number >= 0)
            if not ok:
                raise ValueError(f"{name} 必须是{label}，当前值: {value!r}")
            return number

        if not isinstance(cfg.base_url, str):
            raise ValueError(f"base_url 必须是字符串，当前类型: {type(cfg.base_url).__name__}")
        base_url = cfg.base_url.strip()
        lowered = base_url.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            raise ValueError(f"base_url 必须以 http:// 或 https:// 开头，当前值: {cfg.base_url!r}")
        cfg.base_url = base_url.rstrip("/")

        if not isinstance(cfg.endpoint, str):
            raise ValueError(f"endpoint 必须是字符串，当前类型: {type(cfg.endpoint).__name__}")
        endpoint = cfg.endpoint.strip().lower()
        if endpoint not in {"chat", "transcriptions"}:
            raise ValueError(f"endpoint 必须是 chat 或 transcriptions，当前值: {cfg.endpoint!r}")
        cfg.endpoint = endpoint

        if not isinstance(cfg.model, str) or not cfg.model.strip():
            raise ValueError(f"model 不能为空，当前值: {cfg.model!r}")
        cfg.model = cfg.model.strip()

        if not isinstance(cfg.api_key, str):
            raise ValueError(f"api_key 必须是字符串，当前类型: {type(cfg.api_key).__name__}")
        cfg.api_key = cfg.api_key.strip()

        cfg.batch_size = require_int("batch_size", cfg.batch_size, 1)
        cfg.batch_wait_ms = require_int("batch_wait_ms", cfg.batch_wait_ms, 0)
        cfg.max_tokens = require_int("max_tokens", cfg.max_tokens, 1)
        cfg.chunk_size = require_finite("chunk_size", cfg.chunk_size, positive=True)
        cfg.timeout_sec = require_finite("timeout_sec", cfg.timeout_sec, positive=True)
        cfg.temperature = require_finite("temperature", cfg.temperature, positive=False)
        cfg.frequency_penalty = _validate_frequency_penalty(
            "frequency_penalty", cfg.frequency_penalty,
        )
        if self.config.endpoint == "transcriptions":
            logger.warning(
                "qwen_asr_vllm transcriptions 端点不消费 CW_VLLM_FREQUENCY_PENALTY，"
                "该参数已忽略"
            )
            logger.warning(
                "qwen_asr_vllm transcriptions 端点不消费 CW_VLLM_MAX_TOKENS，"
                "该参数已忽略"
            )

    def _probe_health(self) -> None:
        """启动期 GET {base_url}/health。连不上或非 200 立刻失败，避免 /health 误报 ok。"""
        url = f"{self.config.base_url}/health"
        timeout = min(5.0, float(self.config.timeout_sec))
        request = urllib.request.Request(url, method="GET")
        if self.config.api_key:
            request.add_header("Authorization", f"Bearer {self.config.api_key}")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"vllm-health-failed: base_url={self.config.base_url} HTTP {exc.code}: {exc.reason}"
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"vllm-health-failed: base_url={self.config.base_url} "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if status != 200:
            raise RuntimeError(
                f"vllm-health-failed: base_url={self.config.base_url} HTTP {status}"
            )

    @property
    def capabilities(self) -> List[EngineCapabilities]:
        # 不声明 TIMESTAMPS：侧车只回文本，file 任务的字级时间戳交外挂对齐器。
        return [EngineCapabilities.ASR, EngineCapabilities.PUNC]

    @property
    def max_batch_size(self) -> int:
        return int(self.config.batch_size)

    @property
    def batch_wait_ms(self) -> int:
        return int(self.config.batch_wait_ms)

    def create_stream(self, hotwords: Optional[str] = None) -> QwenASRVLLMStream:
        return QwenASRVLLMStream()

    def decode_stream(
        self,
        stream: QwenASRVLLMStream,
        context: Optional[str] = None,
        language: Optional[str] = None,
        **kwargs,
    ):
        self.decode_streams([stream], contexts=[context], languages=[language], **kwargs)
        if stream.result.error is not None:
            raise stream.result.error

    def decode_streams(
        self,
        streams: List[QwenASRVLLMStream],
        contexts: Optional[List[Optional[str]]] = None,
        languages: Optional[List[Optional[str]]] = None,
        **kwargs,
    ):
        """并发投递非空段并严格按输入顺序回填文本，单段请求错误归属对应流。"""
        for name, values in (("contexts", contexts), ("languages", languages)):
            if values is not None and len(values) != len(streams):
                raise ValueError(
                    f"{name} 长度必须等于 streams 长度：{len(values)} != {len(streams)}"
                )
        if not streams:
            return

        max_samples = int(self.config.chunk_size * 16000)
        jobs = []
        for index, stream in enumerate(streams):
            stream.result.error = None
            audio = stream.audio_data
            if audio is None:
                continue
            try:
                samples = np.asarray(audio, dtype=np.float32)
                if samples.size == 0:
                    continue
                if samples.ndim != 1:
                    raise ValueError(f"音频必须是一维波形，当前维度: {samples.ndim}")
                if len(samples) > max_samples:
                    actual_seconds = len(samples) / 16000
                    raise ValueError(
                        f"音频时长 {actual_seconds:.3f}s 超过 chunk_size 上限 "
                        f"{self.config.chunk_size:.3f}s"
                    )
                context = "" if contexts is None or contexts[index] is None else contexts[index]
                if not isinstance(context, str):
                    raise ValueError(
                        f"contexts[{index}] 必须是字符串或 None，当前类型: {type(context).__name__}"
                    )
                language = None if languages is None else languages[index]
                resolved = _resolve_language(language, self.config.endpoint)
            except ValueError as exc:
                stream.result.error = exc
                continue
            jobs.append((index, samples, stream.sample_rate, context, resolved))

        if not jobs:
            return
        # 先确认引擎还开着，再创建协程；关闭后调用不能留下未 await 的协程。
        self._ensure_open()
        results = self._run(self._decode_jobs(jobs))
        for (index, _samples, _sr, _context, _language), raw_result in zip(jobs, results):
            if isinstance(raw_result, BaseException):
                streams[index].result.error = raw_result
                continue
            try:
                streams[index].result.text = strip_qwen3_asr_tags(raw_result)
            except ValueError as exc:
                streams[index].result.error = exc

    def update_hotwords(self, hotwords: List[str]):
        # 侧车请求不注入热词；与 qwen_asr_mlx / qwen_asr_gguf 一样保持 no-op。
        return None

    def cleanup(self):
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        session = self._session
        self._session = None
        if loop is None:
            return
        try:
            if session is not None and not loop.is_closed() and not session.closed:
                loop.run_until_complete(session.close())
        finally:
            if not loop.is_closed():
                loop.close()

    def _ensure_open(self) -> None:
        if self._closed or self._loop is None or self._loop.is_closed():
            raise RuntimeError("qwen_asr_vllm 引擎已关闭")

    def _run(self, coro):
        self._ensure_open()
        return self._loop.run_until_complete(coro)

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # trust_env=False：侧车是本机进程，不能被环境里的 HTTP 代理悄悄带走。
            self._session = aiohttp.ClientSession(trust_env=False)
        return self._session

    def _request_error(self, index: int, url: str, summary: str) -> RuntimeError:
        return RuntimeError(
            "vllm-request-failed: "
            f"段序号={index} endpoint={self.config.endpoint} url={url} {summary}"
        )

    async def _decode_jobs(self, jobs) -> List[str]:
        session = await self._ensure_session()
        semaphore = asyncio.Semaphore(self.config.batch_size)

        async def one(job):
            index, samples, sample_rate, context, language = job
            wav_bytes = encode_pcm16_wav_bytes(samples, sr=sample_rate)
            async with semaphore:
                return await self._post(session, index, wav_bytes, context, language)

        # return_exceptions 让同批请求全部结束，并把异常按原输入顺序交回调用方归属对应段。
        return list(await asyncio.gather(*(one(job) for job in jobs), return_exceptions=True))

    async def _post(self, session, index: int, wav_bytes: bytes, context: str, language: Optional[str]) -> str:
        if self.config.endpoint == "chat":
            url = f"{self.config.base_url}/v1/chat/completions"
            payload = build_chat_payload(
                wav_bytes,
                model=self.config.model,
                language=language,
                context=context,
                temperature=self.config.temperature,
                max_tokens=self.config.max_tokens,
                frequency_penalty=self.config.frequency_penalty,
            )
            form = None
            json_payload = payload
        else:
            url = f"{self.config.base_url}/v1/audio/transcriptions"
            form = aiohttp.FormData()
            form.add_field("file", wav_bytes, filename="audio.wav", content_type="audio/wav")
            form.add_field("model", self.config.model)
            form.add_field("temperature", str(self.config.temperature))
            if language:
                form.add_field("language", language)
            if context.strip():
                form.add_field("prompt", context)
            json_payload = None
        headers = {}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        timeout = aiohttp.ClientTimeout(total=float(self.config.timeout_sec))
        request_kwargs = {"headers": headers, "timeout": timeout}
        if json_payload is not None:
            request_kwargs["json"] = json_payload
        else:
            request_kwargs["data"] = form
        try:
            async with session.post(url, **request_kwargs) as response:
                body = await response.text()
                if response.status != 200:
                    raise self._request_error(index, url, f"HTTP {response.status}: {body[:300]}")
                try:
                    payload = json.loads(body)
                except json.JSONDecodeError as exc:
                    raise self._request_error(index, url, f"非法 JSON: {exc}") from exc
                if self.config.endpoint == "chat":
                    return self._chat_content(payload, index, url)
                return self._transcription_text(payload, index, url)
        except RuntimeError:
            raise
        except Exception as exc:
            raise self._request_error(index, url, f"{type(exc).__name__}: {exc}") from exc

    def _chat_content(self, payload, index: int, url: str) -> str:
        try:
            choice = payload["choices"][0]
            finish_reason = choice.get("finish_reason")
            if finish_reason == "length":
                raise self._request_error(
                    index, url, "chat 生成达到 max_tokens 上限，响应被截断"
                )
            content = choice["message"]["content"]
        except RuntimeError:
            raise
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise self._request_error(
                index, url, f"响应缺少 choices[0].message.content: {exc}"
            ) from exc
        if not isinstance(content, str):
            raise self._request_error(
                index, url, f"content 不是字符串: {type(content).__name__}"
            )
        return content

    def _transcription_text(self, payload, index: int, url: str) -> str:
        if not isinstance(payload, dict) or "text" not in payload:
            raise self._request_error(index, url, "响应缺少字符串 text")
        text = payload["text"]
        if not isinstance(text, str):
            raise self._request_error(index, url, f"text 不是字符串: {type(text).__name__}")
        return text
