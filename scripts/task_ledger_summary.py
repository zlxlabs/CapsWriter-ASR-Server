#!/usr/bin/env python3
# coding: utf-8
"""任务级 JSONL 台账只读汇总。

直接读取 ``task_ledger`` 产出的 JSONL（含按天轮转的同目录文件），按模型、
通道与状态汇总任务数、音频时长、平均/P95 ``tail_s``、平均 ``infer_s`` 与
等效 RTF（infer_s 之和 / audio_s 之和，事后计算，台账不存该比值）。
字段为 null 或缺失的行不进入该字段的均值与分位。空行与坏行跳过。

用法：``python3 scripts/task_ledger_summary.py <tasks.jsonl> [--json]``
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _percentile(values: list[float], ratio: float) -> float | None:
    """最近秩分位：空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(ratio * (len(ordered) - 1))))
    return ordered[index]


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _load(path: Path) -> tuple[list[dict], int]:
    """读主文件与同目录按天轮转文件，返回 (记录, 跳过的坏行数)。"""
    files = [path]
    files.extend(sorted(path.parent.glob(path.name + ".*")))
    rows: list[dict] = []
    bad = 0
    for candidate in files:
        if not candidate.is_file():
            continue
        with candidate.open(encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                if isinstance(item, dict):
                    rows.append(item)
                else:
                    bad += 1
    return rows, bad


def _bucket() -> dict:
    return {
        "count": 0,
        "audio_s": 0.0,
        "infer_s": 0.0,
        "infer_samples": 0,
        "tail_samples": [],
    }


def _number(row: dict, name: str) -> float | None:
    value = row.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _absorb(bucket: dict, row: dict) -> None:
    bucket["count"] += 1
    audio = _number(row, "audio_s")
    if audio is not None:
        bucket["audio_s"] += audio
    infer = _number(row, "infer_s")
    if infer is not None:
        bucket["infer_s"] += infer
        bucket["infer_samples"] += 1
    tail = _number(row, "tail_s")
    if tail is not None:
        bucket["tail_samples"].append(tail)


def _finalize(bucket: dict) -> dict:
    audio = bucket["audio_s"]
    infer_total = bucket["infer_s"]
    return {
        "count": bucket["count"],
        "audio_s": round(audio, 6),
        "tail_s_avg": _round(_mean(bucket["tail_samples"])),
        "tail_s_p95": _round(_percentile(bucket["tail_samples"], 0.95)),
        "infer_s_avg": _round(
            None if bucket["infer_samples"] == 0
            else infer_total / bucket["infer_samples"]
        ),
        "rtf": _round(None if audio <= 0 or bucket["infer_samples"] == 0 else infer_total / audio),
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def summarize(path: Path) -> dict:
    rows, bad_lines = _load(path)
    tasks = [row for row in rows if row.get("event") == "task"]
    by_model: dict[tuple, dict] = {}
    by_owner: dict[tuple, dict] = {}
    by_status: dict[str, dict] = {}
    by_code: dict[tuple, int] = {}
    for row in tasks:
        status = row.get("status") or "unknown"
        _absorb(by_model.setdefault((row.get("model"), status), _bucket()), row)
        _absorb(by_owner.setdefault((row.get("owner_kind"), status), _bucket()), row)
        _absorb(by_status.setdefault(status, _bucket()), row)
        code = row.get("code")
        if code:
            by_code[(status, code)] = by_code.get((status, code), 0) + 1
    return {
        "file": str(path),
        "tasks": len(tasks),
        "node_starts": sum(row.get("event") == "node_start" for row in rows),
        "bad_lines": bad_lines,
        "by_model": [
            {"model": model, "status": status, **_finalize(bucket)}
            for (model, status), bucket in sorted(by_model.items(), key=_sort_key)
        ],
        "by_owner_kind": [
            {"owner_kind": owner, "status": status, **_finalize(bucket)}
            for (owner, status), bucket in sorted(by_owner.items(), key=_sort_key)
        ],
        "by_status": [
            {"status": status, **_finalize(bucket)}
            for status, bucket in sorted(by_status.items())
        ],
        "by_code": [
            {"status": status, "code": code, "count": count}
            for (status, code), count in sorted(by_code.items())
        ],
    }


def _sort_key(item: tuple) -> tuple:
    key, _bucket = item
    return tuple("" if part is None else str(part) for part in key)


def _render_text(summary: dict) -> str:
    lines = [
        f"文件: {summary['file']}",
        f"任务: {summary['tasks']}  节点启动: {summary['node_starts']}  "
        f"坏行: {summary['bad_lines']}",
        "",
        "按状态",
    ]
    lines.extend(_table(
        summary["by_status"],
        ("status", "count", "audio_s", "tail_s_avg", "tail_s_p95", "infer_s_avg", "rtf"),
    ))
    lines.append("")
    lines.append("按模型")
    lines.extend(_table(
        summary["by_model"],
        ("model", "status", "count", "audio_s", "tail_s_avg", "tail_s_p95",
         "infer_s_avg", "rtf"),
    ))
    lines.append("")
    lines.append("按通道")
    lines.extend(_table(
        summary["by_owner_kind"],
        ("owner_kind", "status", "count", "audio_s", "tail_s_avg", "tail_s_p95",
         "infer_s_avg", "rtf"),
    ))
    lines.append("")
    lines.append("失败/拒绝原因")
    if summary["by_code"]:
        lines.extend(_table(summary["by_code"], ("status", "code", "count")))
    else:
        lines.append("（无）")
    return "\n".join(lines)


def _table(rows: list[dict], columns: tuple[str, ...]) -> list[str]:
    rendered = [[_cell(row.get(column)) for column in columns] for row in rows]
    widths = [
        max([len(column)] + [len(line[index]) for line in rendered])
        for index, column in enumerate(columns)
    ]
    head = "  ".join(column.ljust(widths[index]) for index, column in enumerate(columns))
    body = [
        "  ".join(line[index].ljust(widths[index]) for index in range(len(columns)))
        for line in rendered
    ]
    return [head, *body] if rows else ["（无）"]


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="汇总任务级 JSONL 台账（只读）")
    parser.add_argument("ledger", type=Path, help="tasks.jsonl 路径（含同目录轮转文件）")
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    args = parser.parse_args(argv)
    if not args.ledger.is_file():
        print(f"台账文件不存在: {args.ledger}", file=sys.stderr)
        return 1
    summary = summarize(args.ledger)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(_render_text(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
