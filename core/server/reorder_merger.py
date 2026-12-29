# coding: utf-8
"""
父进程有序重排合并器

Worker 子进程改为无状态单段推理后，跨段状态全部收拢到这里：按
(TaskKey, seq_no) 缓冲乱序到达的 SegmentResult，严格按 0, 1, 2, ... 顺序
合并（保留 TaskPipeline 既有 token/text 拼接语义），并在任务级终态门控下，
仅在 0..final_seq 全部齐备后检查文件契约，按需格式化并同步 token，
发布唯一 Result(is_final=True)。

任意段失败（error_code）、收尾格式化/契约失败、非法或重复 seq_no 都会立即
封住该任务：清空重排缓存并丢弃后续迟到段，只发布一条错误 Result 交由既有
WS / HTTP 收尾路径结束任务。
"""

from __future__ import annotations

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from config_server import ServerConfig as Config
from core.server.formatter import TextFormatter
from core.server.merger import merge_by_text, merge_tokens_by_sequence_matcher, tokens_to_text
from core.server.merger.overlap_merge import needs_word_space
from core.server.schema import Result, SegmentResult
from core.server.state import TaskKey, make_task_key
from core.tools.token_sync import sync_tokens_from_text

from . import logger


def _normalize_display(text: str) -> str:
    # 与 TaskPipeline._normalize_display 同一实现：拼接语义必须逐字一致
    return re.sub(r'\s+', ' ', text.replace('@@', '').strip())


@dataclass
class _TaskMergeState:
    """单个任务的有序合并状态：累计 Result + 乱序缓冲 + 推进游标。"""
    result: Result
    buffered: dict[int, SegmentResult] = field(default_factory=dict)
    next_seq: int = 0
    final_seq: int | None = None


class ReorderMerger:
    """
    (TaskKey, seq_no) 有序重排合并 + 任务级终态门控收尾。

    最终格式化只跑在 max_workers=1 的有界线程池上（绝不使用无界
    daemon_executor），标点模型因此全服务只需父进程这一份实例。
    """

    def __init__(self, punc_model=None):
        self._entries: dict[TaskKey, _TaskMergeState] = {}
        self._sealed_failed: set[TaskKey] = set()
        self._formatter = TextFormatter(punc_model)
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="cw-format"
        )

    async def ingest(self, seg: SegmentResult) -> list[Result]:
        """吞入一个单段增量结果，返回此刻已可有序发布的 Result 列表。

        返回列表为空表示该段被缓冲（等前序段）或被丢弃（任务已封口）；
        非 final 段产出中间 Result(is_final=False)，到达 final_seq 时在
        有界执行器上完成最终格式化并产出唯一 Result(is_final=True)。
        """
        key = make_task_key(seg.owner_kind, seg.task_id, seg.socket_id)
        if key in self._sealed_failed:
            return []
        if seg.error_code:
            self._seal(key)
            return [self._error_result(seg, seg.error_code, seg.error_message)]

        entry = self._entries.get(key)
        if entry is None:
            entry = _TaskMergeState(result=Result(
                task_id=seg.task_id,
                socket_id=seg.socket_id,
                type=seg.type,
                owner_kind=seg.owner_kind,
            ))
            self._entries[key] = entry

        if (
            seg.seq_no < 0
            or seg.seq_no < entry.next_seq
            or seg.seq_no in entry.buffered
            or (
                entry.final_seq is not None
                and seg.is_final
                and seg.seq_no != entry.final_seq
            )
            or (entry.final_seq is not None and seg.seq_no > entry.final_seq)
            # 逆序越界：final 序号小于已缓冲的更晚段号，说明流序错乱（如先收
            # seq=3 非 final 后收 seq=2 final），立即封口清缓冲
            or (
                seg.is_final
                and any(buffered_seq > seg.seq_no for buffered_seq in entry.buffered)
            )
        ):
            self._seal(key)
            return [self._error_result(
                seg,
                'inference_failed',
                f"REORDER_INVALID_SEQ: task={seg.task_id} seq_no={seg.seq_no} "
                f"next_seq={entry.next_seq} final_seq={entry.final_seq}",
            )]

        entry.buffered[seg.seq_no] = seg
        if seg.is_final:
            entry.final_seq = seg.seq_no

        ready: list[Result] = []
        loop = asyncio.get_running_loop()
        while entry.next_seq in entry.buffered:
            cur = entry.buffered.pop(entry.next_seq)
            entry.next_seq += 1
            self._accumulate(entry.result, cur)
            if entry.final_seq is None or cur.seq_no < entry.final_seq:
                ready.append(self._snapshot(entry.result, cur.seq_no, is_final=False))
                continue
            try:
                await loop.run_in_executor(
                    self._executor, self._finish_final_sync, cur, entry.result
                )
            except Exception as e:
                logger.error(
                    f"最终格式化失败，任务封口: task={seg.task_id}，"
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                self._seal(key)
                ready.append(self._error_result(
                    cur, 'inference_failed', f"{type(e).__name__}: {e}"
                ))
            else:
                ready.append(self._snapshot(entry.result, cur.seq_no, is_final=True))
                self._entries.pop(key, None)
            break
        return ready

    def drop_task(self, key: TaskKey) -> None:
        """任务终态/重开时清理其重排状态（封口名单一并解除）。"""
        self._entries.pop(key, None)
        self._sealed_failed.discard(key)

    def close(self) -> None:
        """收尾：清空缓冲并回收有界格式化线程池。"""
        self._entries.clear()
        self._sealed_failed.clear()
        self._executor.shutdown(wait=True)

    # ------------------------------------------------------------------ 内部

    def _seal(self, key: TaskKey) -> None:
        """立即封口：清空重排缓存，后续迟到段全部丢弃。"""
        self._sealed_failed.add(key)
        self._entries.pop(key, None)

    def _accumulate(self, result: Result, cur: SegmentResult) -> None:
        """把一个有序段合并进累计 Result（与 TaskPipeline.process 逐字同语义）。"""
        result.time_start, result.time_submit = cur.time_start, cur.time_submit
        result.time_complete = cur.time_complete
        result.duration += cur.duration_delta
        if cur.skipped_empty:
            return

        had_tokens = bool(result.tokens)
        result.tokens, result.timestamps = merge_tokens_by_sequence_matcher(
            prev_tokens=result.tokens,
            prev_timestamps=result.timestamps,
            new_tokens=cur.tokens,
            new_timestamps=cur.timestamps,
            offset=cur.offset,
            overlap=cur.overlap,
            # 线性插值后端的时间戳只有 ±1~2s 精度，只能按文本重叠去重
            approximate_timestamps=(Config.aligner_backend.lower() == 'interpolate'),
        )
        if (
            Config.aligner_backend.lower() == 'interpolate'
            and had_tokens
            and cur.tokens
            and len(result.tokens) >= len(cur.tokens) + 1
            and result.tokens[-len(cur.tokens):] == list(cur.tokens)
            and needs_word_space(result.tokens[-len(cur.tokens) - 1], cur.tokens[0])
        ):
            boundary = -len(cur.tokens) - 1
            result.tokens[boundary] = result.tokens[boundary].rstrip() + " "

        display_text = _normalize_display(cur.raw_text)
        timed_display = (
            cur.overlap > 0 and had_tokens and bool(cur.tokens)
            and result.text == _normalize_display(result.text_accu)
            and display_text == _normalize_display(tokens_to_text(cur.tokens))
        )
        result.text_accu = tokens_to_text(result.tokens)
        if timed_display:
            result.text = _normalize_display(result.text_accu)
        else:
            # 纯文本才做端点匹配；部分文本不能对齐时不裁回显。
            prev_len = len(result.text)
            text_overlap = cur.overlap if not had_tokens and not cur.tokens else 0.0
            if text_overlap == 0:
                separator = " " if needs_word_space(result.text, display_text) else ""
                result.text += separator + display_text
            else:
                result.text = merge_by_text(result.text, display_text, text_overlap)
            added_chars = len(result.text) - prev_len
            logger.debug(
                f"简单拼接: +{added_chars} 字符, 片段={len(display_text)}, "
                f"总={len(result.text)}"
            )

    def _finish_final_sync(self, cur: SegmentResult, result: Result) -> None:
        """任务级最终收尾（只跑在有界执行器线程上）：按需格式化并校验契约。"""
        needs_format = self._formatter.punc_model is not None or Config.format_spell
        if needs_format:
            raw_text = result.text
            # Reuse one formatter call for identical display and subtitle text.
            if result.text == result.text_accu:
                result.text = result.text_accu = self._formatter.format(result.text)
            else:
                result.text = self._formatter.format(result.text)
                result.text_accu = self._formatter.format(result.text_accu)
            logger.info(f"片段拼接：{raw_text}")
            logger.info(f"格式化后：{result.text}")

            if result.tokens and result.text_accu:
                result.tokens, result.timestamps = sync_tokens_from_text(
                    result.tokens, result.timestamps, result.text_accu
                )

        # 如果依然没有 tokens (麦克风跳过了对齐)，则用 text 回退
        if not result.tokens and result.text:
            if cur.type == 'file':
                raise RuntimeError(
                    f"文件任务没有真实时间戳: task={cur.task_id}, "
                    f"文本长度={len(result.text)}"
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
                f"task={cur.task_id}, tokens={len(result.tokens)}, "
                f"timestamps={len(result.timestamps)}"
            )
        if cur.type == 'file':
            token_text = ''.join(result.tokens)
            if not needs_format:
                result.text_accu = token_text
            elif token_text != result.text_accu:
                raise RuntimeError(
                    "最终结果 tokens 拼接与 text_accu 不一致: "
                    f"task={cur.task_id}, token_text={token_text!r}, "
                    f"text_accu={result.text_accu!r}"
                )

        result.is_final = True

        # 任务级耗时与 RTF 只在主进程台账收口（tasks.jsonl / task_end），
        # 这里的 time_complete - time_submit 混入了排队与合并，不再单打日志。
        logger.debug(
            f"任务收尾完成: {cur.task_id[:8]}, 时长={result.duration:.2f}s"
        )

    def _snapshot(self, result: Result, seq_no: int, *, is_final: bool) -> Result:
        """发布点独立快照：断开与累计对象的共享列表引用。"""
        return replace(
            result,
            tokens=list(result.tokens),
            timestamps=list(result.timestamps),
            is_final=is_final,
            seq_no=seq_no,
        )

    def _error_result(self, seg: SegmentResult, code: str, message: str) -> Result:
        return Result(
            task_id=seg.task_id,
            socket_id=seg.socket_id,
            type=seg.type,
            owner_kind=seg.owner_kind,
            time_start=seg.time_start,
            time_submit=seg.time_submit,
            time_complete=seg.time_complete,
            seq_no=seg.seq_no,
            error_code=code,
            error_message=message,
        )
