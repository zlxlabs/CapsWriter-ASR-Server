# coding: utf-8
"""
语音识别处理模块

处理音频片段的识别和拼接。零重叠片段直接追加；有重叠时支持两种去重策略：
1. text (简单拼接): 基于文本重叠匹配，不依赖时间戳
2. text_accu (精确拼接): 基于 token 拼接，用于字幕生成

最终文件结果契约：file 任务 tokens 与 timestamps 必须等长，且最终
''.join(tokens) 必须等于 text_accu。正常 final 与短尾/空 EOF 共用同一收尾，
文件结果不自洽时在 is_final 置为 True 前失败。麦克风无真实 token 的均分回退
保持去掉普通空格的旧口径，不套用文件正文拼接检查。
"""

import re
import time
from typing import List
from core.server.state import WorkerState, console
from core.server.schema import SegmentResult, Task, Result
from core.server.formatter import TextFormatter
from config_server import ServerConfig as Config
from core.tools.token_sync import sync_tokens_from_text
from core.server.engines.base import EngineCapabilities
from .audio import decode_segment_samples, process_audio_task
from . import logger

# 导入拆分后的算法子包
from core.server.merger import (
    merge_by_text,
    merge_tokens_by_sequence_matcher,
    process_tokens_safely,
    tokens_to_text,
)


def _normalize_display(text: str) -> str:
    return re.sub(r'\s+', ' ', text.replace('@@', '').strip())


def _assign_batch_infer(segments: List[SegmentResult], pending: List[tuple],
                         batch_infer_s: float) -> None:
    """把整批纯推理耗时分摊到各非空段，分摊之和严格等于 batch_infer_s。

    按各段 duration_delta 占比分摊；总增量 <= 0（例如重叠恰好吃掉全部时长）
    时按非空段数均摊。空段不在 pending 中，infer_s 保持 None。
    """
    weights = [max(segments[index].duration_delta, 0.0) for index, _, _ in pending]
    total_weight = sum(weights)
    if total_weight <= 0:
        weights = [1.0] * len(pending)
        total_weight = float(len(pending))
    consumed = 0.0
    for position, (index, _, _) in enumerate(pending):
        if position == len(pending) - 1:
            share = batch_infer_s - consumed
        else:
            share = batch_infer_s * weights[position] / total_weight
            consumed += share
        segments[index].infer_s = share


def make_failed_segment(task: Task, exc: BaseException) -> SegmentResult:
    """构造单段推理失败的 SegmentResult（error_code='inference_failed'）。

    批路径里单段失败不能让同批其他段陪葬，因此失败在这里转成结果对象而不是
    异常上抛；TaskHandler 读到 error_code 后负责登记 failed_tasks 与清缓冲。
    """
    return SegmentResult(
        task_id=task.task_id,
        socket_id=task.socket_id,
        type=task.type,
        seq_no=task.seq_no,
        owner_kind=task.owner_kind,
        error_code='inference_failed',
        error_message=(
            f"推理片段 offset={task.offset:.3f}s，"
            f"{type(exc).__name__}: {exc}"
        ),
    )


class TaskPipeline:
    """
    语音识别处理流水线
    
    统筹核心 ASR 引擎、标点模型和对齐器插件的协作。
    基于任务源（mic/file）和引擎能力（Capabilities）自适应调整流水线深度。
    """

    def __init__(self, recognizer, punc_model=None, aligner=None, state: WorkerState = None):
        self.recognizer = recognizer
        self.punc_model = punc_model
        self.aligner = aligner
        self.formatter = TextFormatter(punc_model)
        self.state = state or WorkerState()

    def _process_simple_merge(self, result: Result, segment_text: str, overlap: float) -> None:
        """处理简单文本拼接，仅对有重叠的片段去重。"""
        prev_len = len(result.text)
        if overlap == 0:
            result.text += segment_text
        else:
            result.text = merge_by_text(result.text, segment_text, overlap)
        added_chars = len(result.text) - prev_len

        logger.debug(f"简单拼接: +{added_chars} 字符, 片段={len(segment_text)}, 总={len(result.text)}")

    def _fill_segment(self, segment: SegmentResult, task: Task,
                      samples, stream) -> None:
        """单段推理完成后的一致后处理：回显、文件对齐、长度校验、字段回填。

        process_segment 与 process_segments_batch 共用，保证两条路径的
        对齐门控与契约校验完全同源。
        """
        # 读取引擎文本；有时间戳时在 token 交接后生成回显。
        asr_raw_text = stream.result.text
        logger.info(f'模型输出：{asr_raw_text}')
        console.print(f'\033[0G  模型输出：[cyan]{asr_raw_text}', soft_wrap=True)

        # 路径 B: 对齐增强 (仅针对文件任务)
        # 门控：仅在“文件任务”且“引擎不支持时间戳”时，才调用外部 Aligner
        caps = self.recognizer.capabilities
        if (task.type == 'file'
            and EngineCapabilities.TIMESTAMPS not in caps 
            and stream.result.text.strip()):
            if not self.aligner:
                raise RuntimeError(f"文件任务缺少对齐器: task={task.task_id}")
            logger.debug(f"🚩 [Pipeline] 正在对文件分片执行对齐补齐...")
            align_res = self.aligner.align(audio=samples, text=stream.result.text, language=task.language, offset_sec=0.0)
            if not align_res or not align_res.items:
                raise RuntimeError(
                    f"对齐器未返回时间戳: task={task.task_id}, 文本长度={len(stream.result.text)}"
                )
            stream.result.tokens = [it.text for it in align_res.items]
            stream.result.timestamps = [it.start_time for it in align_res.items]

        if len(stream.result.tokens) != len(stream.result.timestamps):
            raise RuntimeError(
                "模型 tokens/timestamps 长度不一致: "
                f"task={task.task_id}, tokens={len(stream.result.tokens)}, "
                f"timestamps={len(stream.result.timestamps)}"
            )

        segment.raw_text = asr_raw_text
        segment.tokens = list(process_tokens_safely(stream.result.tokens))
        segment.timestamps = list(stream.result.timestamps)
        # 有效重叠：扣到不超过本段实际采样数，供父进程 token/text 去重使用
        overlap_samples = min(round(task.overlap * task.samplerate), len(samples))
        segment.overlap = overlap_samples / task.samplerate
        segment.is_final = task.is_final

    def process_segment(self, task: Task) -> SegmentResult:
        """
        无状态单段推理：只做本段音频预处理 + 单段推理（+ 必要时文件对齐），
        回传携带本段自身 tokens/timestamps 独立拷贝的 SegmentResult。

        绝不读写 self.state.sessions：跨段累计与最终格式化由父进程
        ReorderMerger 完成（本方法可在任意 worker 进程中对任意段独立执行）。
        异常原样上抛，由 TaskHandler 统一转成带 error_code 的错误段。
        """
        logger.info(f"任务 {task.task_id[:8]}, 语言={task.language}, 类型={task.type}")

        # GPU 加速活跃时间更新（只要有任务进来就刷新）
        if Config.gpu_boost_enabled and self.state.gpu_boosted:
            self.state.gpu_last_active = time.time()

        # 1. 预处理音频并获取采样点与本段时长增量
        samples, duration_delta = decode_segment_samples(task)
        segment = SegmentResult(
            task_id=task.task_id,
            socket_id=task.socket_id,
            type=task.type,
            seq_no=task.seq_no,
            offset=task.offset,
            duration_delta=duration_delta,
            time_start=task.time_start,
            time_submit=task.time_submit,
            owner_kind=task.owner_kind,
        )

        # 空音频或极短音频，跳过推理直接返回（纯推理耗时无从计量，保持 None）
        if samples is None:
            segment.skipped_empty = True
            segment.time_complete = time.time()
            segment.is_final = task.is_final
            return segment

        # 2. 执行识别推理：infer_s 只计纯推理，不用墙钟 time_complete 差值冒充
        stream = self.recognizer.create_stream()
        stream.accept_waveform(task.samplerate, samples)
        infer_started = time.monotonic()
        self.recognizer.decode_stream(stream, context=task.context, language=task.language)
        segment.infer_s = time.monotonic() - infer_started
        segment.time_complete = time.time()

        # 3. 读取引擎文本；对齐门控与字段回填与批路径同源
        self._fill_segment(segment, task, samples, stream)
        return segment

    def process_segments_batch(self, tasks: List[Task]) -> List[SegmentResult]:
        """
        无状态批量推理：预处理逐段做，非空段合并成一次 GPU 批解码，
        后处理逐段做；返回与 tasks 顺序一一对应的 SegmentResult。

        逐段语义与 process_segment 完全一致，仅把「逐段 decode_stream」换成
        「一次 decode_streams」。单段失败（预处理 / 对齐 / 契约校验）只把该段
        换成 error_code='inference_failed' 的结果，同批其余段照常交付；
        decode_streams 本身抛异常则原样上抛，由 TaskHandler 整批标失败。
        """
        # GPU 加速活跃时间更新（只要有任务进来就刷新）
        if Config.gpu_boost_enabled and self.state.gpu_boosted:
            self.state.gpu_last_active = time.time()

        segments: List[SegmentResult] = []
        pending: List[tuple] = []  # (下标, task, samples)
        for index, task in enumerate(tasks):
            logger.info(f"任务 {task.task_id[:8]}, 语言={task.language}, 类型={task.type}")

            try:
                samples, duration_delta = decode_segment_samples(task)
            except Exception as e:
                segments.append(make_failed_segment(task, e))
                continue

            segment = SegmentResult(
                task_id=task.task_id,
                socket_id=task.socket_id,
                type=task.type,
                seq_no=task.seq_no,
                offset=task.offset,
                duration_delta=duration_delta,
                time_start=task.time_start,
                time_submit=task.time_submit,
                owner_kind=task.owner_kind,
            )
            segments.append(segment)

            # 空音频或极短音频，跳过推理直接返回（不进 GPU 批）
            if samples is None:
                segment.skipped_empty = True
                segment.time_complete = time.time()
                segment.is_final = task.is_final
                continue
            pending.append((index, task, samples))

        if not pending:
            return segments

        streams = []
        for _, task, samples in pending:
            stream = self.recognizer.create_stream()
            stream.accept_waveform(task.samplerate, samples)
            streams.append(stream)

        # 一批只计一次纯推理耗时，再按各段 duration_delta 占比分摊
        # （总增量 <= 0 时按非空段数均摊），分摊之和等于整批耗时
        infer_started = time.monotonic()
        self.recognizer.decode_streams(
            streams,
            contexts=[task.context for _, task, _ in pending],
            languages=[task.language for _, task, _ in pending],
        )
        batch_infer_s = time.monotonic() - infer_started
        completed_at = time.time()
        _assign_batch_infer(segments, pending, batch_infer_s)

        for (index, task, samples), stream in zip(pending, streams):
            segments[index].time_complete = completed_at
            try:
                self._fill_segment(segments[index], task, samples, stream)
            except Exception as e:
                segments[index] = make_failed_segment(task, e)

        return segments

    def process(self, task: Task) -> Result:
        """
        处理单个音频任务片段并返回识别结果（既有累计入口，保留供直接调用
        TaskPipeline 的单测使用；生产 worker 链路已改走 process_segment）
        """
        try:
            logger.info(f"任务 {task.task_id[:8]}, 语言={task.language}, 类型={task.type}")
            session = self.state.get_session(
                task.task_id,
                task.socket_id,
                task.type,
                task.owner_kind,
            )
            result = session.result

            # GPU 加速活跃时间更新（只要有任务进来就刷新）
            if Config.gpu_boost_enabled and self.state.gpu_boosted:
                self.state.gpu_last_active = time.time()

            # 2. 预处理音频并获取采样点
            samples = process_audio_task(task, result)

            # 空音频或极短音频，跳过推理直接返回
            if samples is None:
                result.time_start, result.time_submit = task.time_start, task.time_submit
                result.time_complete = time.time()
                if task.is_final:
                    return self._finish_final_result(task, result)
                result.is_final = False
                return result

            # 3. 执行识别推理
            stream = self.recognizer.create_stream()
            stream.accept_waveform(task.samplerate, samples)
            self.recognizer.decode_stream(stream, context=task.context, language=task.language)

            # 更新基础时序
            result.time_start, result.time_submit = task.time_start, task.time_submit
            result.time_complete = time.time()

            # 4. 读取引擎文本；有时间戳时在 token 交接后生成回显。
            asr_raw_text = stream.result.text
            logger.info(f'模型输出：{asr_raw_text}')
            console.print(f'\033[0G  模型输出：[cyan]{asr_raw_text}', soft_wrap=True)

            # 5. 路径 B: 对齐增强 (仅针对文件任务)
            # 门控：仅在“文件任务”且“引擎不支持时间戳”时，才调用外部 Aligner
            caps = self.recognizer.capabilities
            if (task.type == 'file'
                and EngineCapabilities.TIMESTAMPS not in caps 
                and stream.result.text.strip()):
                if not self.aligner:
                    raise RuntimeError(f"文件任务缺少对齐器: task={task.task_id}")
                logger.debug(f"🚩 [Pipeline] 正在对文件分片执行对齐补齐...")
                align_res = self.aligner.align(audio=samples, text=stream.result.text, language=task.language, offset_sec=0.0)
                if not align_res or not align_res.items:
                    raise RuntimeError(
                        f"对齐器未返回时间戳: task={task.task_id}, 文本长度={len(stream.result.text)}"
                    )
                stream.result.tokens = [it.text for it in align_res.items]
                stream.result.timestamps = [it.start_time for it in align_res.items]

            if len(stream.result.tokens) != len(stream.result.timestamps):
                raise RuntimeError(
                    "模型 tokens/timestamps 长度不一致: "
                    f"task={task.task_id}, tokens={len(stream.result.tokens)}, "
                    f"timestamps={len(stream.result.timestamps)}"
                )

            # 6. 精确 Token 级拼接 (即便没有对齐器，原生支持时间戳的模型也会走这里)
            new_tokens = process_tokens_safely(stream.result.tokens)
            new_timestamps = list(stream.result.timestamps)
            had_tokens = bool(result.tokens)
            overlap_samples = min(round(task.overlap * task.samplerate), len(samples))
            overlap = overlap_samples / task.samplerate

            result.tokens, result.timestamps = merge_tokens_by_sequence_matcher(
                prev_tokens=result.tokens,
                prev_timestamps=result.timestamps,
                new_tokens=new_tokens,
                new_timestamps=new_timestamps,
                offset=task.offset,
                overlap=overlap,
                # 线性插值后端的时间戳只有 ±1~2s 精度，只能按文本重叠去重
                approximate_timestamps=(Config.aligner_backend.lower() == 'interpolate'),
            )

            # 7. 回显与字幕共用保留的 token，但不能用 token 覆盖未映射的引擎正文。
            display_text = _normalize_display(asr_raw_text)
            timed_display = (
                overlap > 0 and had_tokens and bool(new_tokens)
                and result.text == _normalize_display(result.text_accu)
                and display_text == _normalize_display(tokens_to_text(new_tokens))
            )
            result.text_accu = tokens_to_text(result.tokens)
            if timed_display:
                result.text = _normalize_display(result.text_accu)
            else:
                # 纯文本才做端点匹配；部分文本不能对齐时不裁回显。
                text_overlap = overlap if not had_tokens and not new_tokens else 0.0
                self._process_simple_merge(result, display_text, text_overlap)

            # 8. 最终阶段处理 (任务结束时的格式化)
            if not task.is_final:
                return result

            return self._finish_final_result(task, result)

        except Exception as e:
            logger.error(f"推理管线错误: {e}", exc_info=True)
            raise

    def _finish_final_result(self, task: Task, result: Result) -> Result:
        """统一收尾正常 final 与已有 session 的短尾/空 EOF final。

        最终正文拼接等式只约束 file 任务。
        """
        raw_text = result.text
        # text 与 text_accu 相等时只格式化一次，避免双倍标点推理开销；
        # 二者不同时仍各跑一次，保持独立的回显/字幕语义
        if result.text == result.text_accu:
            result.text = result.text_accu = self.formatter.format(result.text)
        else:
            result.text = self.formatter.format(result.text)
            result.text_accu = self.formatter.format(result.text_accu)
        console.print(f'  片段拼接：[purple]{raw_text}', soft_wrap=True)
        console.print(f'  格式化后：[green]{result.text}\n', soft_wrap=True)

        logger.debug(f"格式调整：{raw_text} --> {result.text}")

        # 将格式化引入的标点同步回 token 序列
        if result.tokens and result.text_accu:
            result.tokens, result.timestamps = sync_tokens_from_text(
                result.tokens, result.timestamps, result.text_accu
            )

        # 如果依然没有 tokens (麦克风跳过了对齐)，则用 text 回退
        if not result.tokens and result.text:
            if task.type == 'file':
                raise RuntimeError(
                    f"文件任务没有真实时间戳: task={task.task_id}, 文本长度={len(result.text)}"
                )
            result.text_accu = result.text
            chars = list(result.text_accu.replace(' ', ''))
            if chars and result.duration > 0:
                t_per_char = result.duration / len(chars)
                result.tokens, result.timestamps = chars, [
                    i * t_per_char for i in range(len(chars))
                ]

        if len(result.tokens) != len(result.timestamps):
            raise RuntimeError(
                "最终结果 tokens/timestamps 长度不一致: "
                f"task={task.task_id}, tokens={len(result.tokens)}, "
                f"timestamps={len(result.timestamps)}"
            )
        if task.type == 'file' and "".join(result.tokens) != result.text_accu:
            raise RuntimeError(
                "最终结果 tokens 拼接与 text_accu 不一致: "
                f"task={task.task_id}, token_text={''.join(result.tokens)!r}, "
                f"text_accu={result.text_accu!r}"
            )

        result.is_final = True

        # 任务级统计统一由主进程台账（task_end / tasks.jsonl）收口，
        # 这里的墙钟差值与 RTF 口径已废弃，不再另打一条「任务完成」。

        return result


