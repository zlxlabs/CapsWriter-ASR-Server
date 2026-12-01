# coding=utf-8
import re
from datetime import timedelta
from typing import List, Optional
import srt
import json
from .schema import TranscriptionResult, RecognitionResult
from .chinese_itn import chinese_to_num as itn

_MILLISECOND = timedelta(milliseconds=1)


def _srt_ms(seconds: float) -> int:
    # 沿用 srt 对 timedelta 的毫秒截断，而不是改变正常字幕的舍入规则。
    return timedelta(seconds=seconds) // _MILLISECOND

def results_to_srt(items: List[RecognitionResult], max_chars: int = 40) -> str:
    """
    将 RecognitionResult 列表转换为 SRT 格式内容。
    按逗号、句号、问号、感叹号以及换行符进行分行。
    """
    if not items:
        return ""

    subtitles = []
    current_texts = []
    start_ms = prev_end_ms = None

    # 匹配分割符号：中文全角标点、英文半角标点、以及可能存在的换行符
    split_pattern = re.compile(r'[，。？！、\n]|[,.?!]\s*')

    for i, item in enumerate(items):
        timestamp_ms = _srt_ms(item.start)
        if start_ms is None:
            start_ms = max_token_ms = timestamp_ms
        max_token_ms = max(max_token_ms, timestamp_ms)

        current_texts.append(item.text)
        current_content = "".join(current_texts)

        # 触发分割的条件：存在标点或超过最大字数；末尾一并写出。
        split_here = split_pattern.search(item.text) or len(current_content) >= max_chars
        last = i == len(items) - 1
        if split_here or last:
            content = current_content.strip()
            if content:
                clean_content = content.rstrip("，。？！、,.?!" if split_here else "，。？！：、,.?!")
                raw_end = item.start + 0.5 if last else items[i + 1].start
                # 只钳制字幕区间，不重排识别项或改动原始时间戳。
                if prev_end_ms is not None:
                    start_ms = max(start_ms, prev_end_ms)
                end_ms = max(_srt_ms(raw_end), max_token_ms, start_ms + 1)
                subtitles.append(srt.Subtitle(
                    index=len(subtitles) + 1,
                    start=start_ms * _MILLISECOND,
                    end=end_ms * _MILLISECOND,
                    content=itn(clean_content)
                ))
                prev_end_ms = end_ms
            current_texts = []
            start_ms = None

    return srt.compose(subtitles)

def export_to_srt(path: str, result: TranscriptionResult):
    """将转录结果保存为 SRT 文件"""
    if not result.results:
        with open(path, "w", encoding="utf-8") as f: f.write("")
        return
    
    content = results_to_srt(result.results)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"✅ 已生成字幕文件: {path}")

def export_to_json(path: str, result: TranscriptionResult):
    """将转录结果保存为 JSON 格式的时间戳列表"""
    data = [
        {
            "text": r.text,
            "start": round(r.start, 3),
            "is_hotword": r.is_hotword
        }
        for r in result.results
    ]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"✅ 已导出时间戳: {path}")

def export_to_txt(path: str, result: TranscriptionResult):
    """将转录结果保存为普通文本"""
    final_text = itn(result.text)
    # 按标点换行
    formatted_text = re.sub(r'([，。？！：])', r'\1\n', final_text)
    with open(path, "w", encoding="utf-8") as f:
        f.write(formatted_text)
    print(f"✅ 已保存文本文件: {path}")
