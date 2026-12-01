"""字幕和转录文本输出。"""
from __future__ import annotations

import json
from pathlib import Path

from .client import Transcript


SRT_SOFT_LIMIT = 18


def _fmt_timestamp(seconds: float) -> str:
    return _fmt_timestamp_ms(round(seconds * 1000))


def _fmt_timestamp_ms(total_ms: int) -> str:
    milliseconds = total_ms % 1000
    total_seconds = total_ms // 1000
    total_minutes, second = divmod(total_seconds, 60)
    hour, minute = divmod(total_minutes, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d},{milliseconds:03d}"


def write_srt(transcript: Transcript, path: Path) -> None:
    if not transcript.tokens:
        path.write_text("", encoding="utf-8")
        return
    lines: list[str] = []
    index, buffer, start_ms = 1, "", None
    prev_end_ms = None
    for token_index, (token, timestamp) in enumerate(
        zip(transcript.tokens, transcript.timestamps)
    ):
        timestamp_ms = round(timestamp * 1000)
        if start_ms is None:
            start_ms = max_token_ms = timestamp_ms
        max_token_ms = max(max_token_ms, timestamp_ms)
        buffer += token
        end_segment = token in "。！？!?" or (
            len(buffer.strip()) >= SRT_SOFT_LIMIT and token in "，、,;；"
        )
        if end_segment or token_index == len(transcript.tokens) - 1:
            end = (
                transcript.timestamps[token_index + 1]
                if token_index + 1 < len(transcript.timestamps)
                else timestamp + 0.5
            )
            if buffer.strip():
                # 合并后的 token 可局部倒序，只钳制字幕区间，不改原始时间戳。
                if prev_end_ms is not None:
                    start_ms = max(start_ms, prev_end_ms)
                end_ms = max(round(end * 1000), max_token_ms, start_ms + 1)
                lines.append(
                    f"{index}\n{_fmt_timestamp_ms(start_ms)} --> {_fmt_timestamp_ms(end_ms)}\n"
                    f"{buffer.strip()}\n"
                )
                index += 1
                prev_end_ms = end_ms
            buffer, start_ms = "", None
    path.write_text("\n".join(lines), encoding="utf-8")


def output_paths(audio_path: Path, out_dir: Path | None, formats: set[str]) -> dict[str, Path]:
    """生成完整输出清单，不创建目录或文件。"""
    directory = out_dir if out_dir is not None else audio_path.parent
    return {
        fmt: directory / f"{audio_path.stem}.{fmt}"
        for fmt in ("srt", "txt", "json")
        if fmt in formats
    }


def write_outputs(transcript: Transcript, targets: dict[str, Path]) -> None:
    for fmt, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "srt":
            write_srt(transcript, target)
        elif fmt == "txt":
            target.write_text(transcript.text, encoding="utf-8")
        elif fmt == "json":
            target.write_text(json.dumps(transcript.raw, ensure_ascii=False), encoding="utf-8")


def save_outputs(audio_path: Path, transcript: Transcript, out_dir: Path | None, formats: set[str]) -> None:
    write_outputs(transcript, output_paths(audio_path, out_dir, formats))
