# coding: utf-8
"""真实 WS、TaskHandler 子进程与 JSON final/error 发布契约。"""

from __future__ import annotations

import uuid

import numpy as np
import pytest
import websockets

from config_server import ServerConfig
from core.server.connection import ws_recv
from core.server.connection.segmenter import CutFinder
from tests.harness.client import collect_terminal, send_audio, transcribe
from tests.harness.server import ObservedTaskQueue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fake_asr_server",
    [
        {
            "supports_timestamps": True,
            "result_text": "三百",
            "result_tokens": ["三", "百"],
            "result_timestamps": [0.1, 0.2],
        }
    ],
    indirect=True,
)
async def test_file_short_eof_publishes_final_contract_payload(fake_asr_server):
    task_id = str(uuid.uuid4())
    samples = np.zeros(round(5.05 * 16000), dtype=np.float32)

    async with websockets.connect(
        fake_asr_server.url, max_size=None, ping_interval=None, open_timeout=5
    ) as websocket:
        await send_audio(
            websocket,
            samples,
            task_id=task_id,
            source="file",
            seg_duration=5.0,
            seg_overlap=0.0,
            chunk_seconds=5.05,
            final_frame_seconds=0.05,
        )
        messages, closed = await collect_terminal(websocket, task_id=task_id, timeout=5)

    assert not closed
    final = messages[-1]
    assert final["type"] == "result"
    assert final["is_final"] is True
    assert "".join(final["tokens"]) == final["text_accu"]
    assert len(final["tokens"]) == len(final["timestamps"])
    assert final["text_accu"] == "三百"
    assert final["tokens"] == ["三", "百"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fake_asr_server",
    [{
        "supports_timestamps": True,
        "result_text": "继续继续",
        "result_tokens": list("继续继续"),
        "result_timestamps": [0.125, 0.25, 5.125, 5.25],
    }],
    indirect=True,
)
async def test_file_mixed_cuts_publish_exact_duration_and_deduplicate_only_hard_cut(
    fake_asr_server, monkeypatch,
):
    decisions = iter([(6.0, True), (5.0, False), (6.0, True)])

    class Finder(CutFinder):
        def _get_vad(self):
            return None

        def open_search(self, start_sample, mode):
            session = super().open_search(start_sample, mode)
            session.pick = lambda *_: next(decisions)
            return session

    monkeypatch.setattr(ws_recv, "get_cut_finder", Finder)
    monkeypatch.setattr(ServerConfig, "seg_cut_snap", True)
    monkeypatch.setattr(ServerConfig, "seg_search_after", 1.0)
    monkeypatch.setattr(ws_recv.shared_segmenter, "effective_max_cut", lambda: 6.0)
    monkeypatch.setattr(ServerConfig, "aligner_backend", "gguf")
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    tasks = []
    real_put = ObservedTaskQueue.put

    def record_put(queue, task):
        tasks.append(task)
        return real_put(queue, task)

    monkeypatch.setattr(ObservedTaskQueue, "put", record_put)
    sample_rate = 16000
    samples = np.arange(22.5 * sample_rate, dtype=np.float32) / (32 * sample_rate)
    messages = await transcribe(
        fake_asr_server.url, samples, task_id=str(uuid.uuid4()), source="file",
        seg_duration=5.0, seg_overlap=2.0, chunk_seconds=22.5,
    )

    assert [len(t.data) // 4 for t in tasks] == [96000, 112000, 96000, 88000]
    assert [t.data for t in tasks] == [
        samples[:6 * sample_rate].tobytes(),
        samples[6 * sample_rate:13 * sample_rate].tobytes(),
        samples[11 * sample_rate:17 * sample_rate].tobytes(),
        samples[17 * sample_rate:].tobytes(),
    ]
    assert [(t.offset, t.overlap, t.trailing_overlap, t.is_final) for t in tasks] == [
        (0.0, 0.0, 0.0, False), (6.0, 0.0, 2.0, False),
        (11.0, 2.0, 0.0, False), (17.0, 0.0, 0.0, True),
    ]
    assert [message["duration"] for message in messages[:-1]] == [6.0, 11.0, 17.0]
    final = messages[-1]
    assert final["duration"] == len(samples) / sample_rate
    assert final["text"] == final["text_accu"] == "继续" * 7
    assert "".join(final["tokens"]) == final["text_accu"]
    assert len(final["tokens"]) == len(final["timestamps"])
    assert final["timestamps"] == [
        0.125, 0.25, 5.125, 5.25, 6.125, 6.25, 11.125, 11.25,
        16.125, 16.25, 17.125, 17.25, 22.125, 22.25,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fake_asr_server",
    [
        {
            "supports_timestamps": True,
            "result_text": "错误数组",
            "result_tokens": ["错", "误"],
            "result_timestamps": [0.1],
        }
    ],
    indirect=True,
)
async def test_file_raw_mismatch_publishes_error_without_successful_final(
    fake_asr_server,
):
    task_id = str(uuid.uuid4())
    samples = np.zeros(1600, dtype=np.float32)

    async with websockets.connect(
        fake_asr_server.url, max_size=None, ping_interval=None, open_timeout=5
    ) as websocket:
        await send_audio(
            websocket,
            samples,
            task_id=task_id,
            source="file",
            seg_duration=5.0,
            seg_overlap=0.0,
            chunk_seconds=0.1,
            final_frame_seconds=0.1,
        )
        messages, _ = await collect_terminal(websocket, task_id=task_id, timeout=5)

    errors = [message for message in messages if message.get("type") == "error"]
    assert errors and errors[0]["code"] == "inference_failed"
    assert not any(message.get("is_final") for message in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fake_asr_server",
    [
        {
            "supports_timestamps": True,
            "result_text": "正文",
            "result_tokens": ["正", "文"],
            "result_timestamps": [0.1, 0.2],
            "break_final_sync": True,
        }
    ],
    indirect=True,
)
async def test_file_missing_final_sync_publishes_error_without_successful_final(
    fake_asr_server, monkeypatch,
):
    monkeypatch.setattr(ServerConfig, "format_spell", True)
    task_id = str(uuid.uuid4())
    samples = np.zeros(1600, dtype=np.float32)

    async with websockets.connect(
        fake_asr_server.url, max_size=None, ping_interval=None, open_timeout=5
    ) as websocket:
        await send_audio(
            websocket,
            samples,
            task_id=task_id,
            source="file",
            seg_duration=5.0,
            seg_overlap=0.0,
            chunk_seconds=0.1,
            final_frame_seconds=0.1,
        )
        messages, _ = await collect_terminal(websocket, task_id=task_id, timeout=5)

    errors = [message for message in messages if message.get("type") == "error"]
    assert errors and errors[0]["code"] == "inference_failed"
    assert not any(message.get("is_final") for message in messages)
