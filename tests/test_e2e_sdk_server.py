# coding: utf-8
"""真实 SDK 到服务端与 v2 proxy 的发布边界验收。"""
from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from config_server import ServerConfig
from core.proxy.backend import BackendState
from core.proxy.proxy_server import ProxyServer
from core.server.connection import ws_recv
from tests.harness.fake_engine import ProgrammableFakeEngine
from tests.harness.server import ManagedFakeServerHarness
from tests.test_server_e2e_baseline import assert_gapless, decode_spans

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "sdk"))
from capswriter_asr import Transcript, transcribe_file


@pytest.fixture
def server_frame_observations():
    # The managed server runs in a separate process; record the actual receiver's
    # observations in shared proxies, not in the parent's private copies.
    with multiprocessing.Manager() as manager:
        yield manager.dict(), manager.dict()


@pytest.mark.asyncio
async def test_real_sdk_transcribes_90_seconds_with_all_encodings_and_proxy(
    tmp_path, monkeypatch, server_frame_observations,
):
    monkeypatch.setattr(ServerConfig, "model_type", "fake-test-engine")
    decode_stream = ProgrammableFakeEngine.decode_stream

    def decode_with_timestamps(engine, stream, *args, **kwargs):
        result = decode_stream(engine, stream, *args, **kwargs)
        result.tokens = ["x"]
        result.timestamps = [0.0]
        return result

    monkeypatch.setattr(ProgrammableFakeEngine, "decode_stream", decode_with_timestamps)
    counts, verified = server_frame_observations
    handle = ws_recv.message_handler
    verify = ws_recv._verify_samples_total

    async def track_frame(ws, msg, cache, app):
        counts[msg.task_id] = counts.get(msg.task_id, 0) + 1
        return await handle(ws, msg, cache, app)

    def check_exact(msg, record):
        verify(msg, record)
        verified[msg.task_id] = (msg.samples_total, record.samples_total)

    monkeypatch.setattr(ws_recv, "message_handler", track_frame)
    monkeypatch.setattr(ws_recv, "_verify_samples_total", check_exact)
    audio_path = tmp_path / "ninety-seconds.wav"
    samples = np.random.default_rng(249).integers(-1000, 1000, size=90 * 16000, dtype=np.int16)
    samples[:16000] = 0  # The fake engine derives the start offset from the first sample.
    sf.write(audio_path, samples, 16000)
    backend = await ManagedFakeServerHarness.start(options={"supports_timestamps": True})
    try:
        for encoding in ("flac", "ogg_opus", "s16le", "f32le"):
            transcript = await transcribe_file(
                audio_path,
                backend.url,
                encoding=encoding,
                seg_duration=100,
                seg_overlap=0,
                deadline_total=240,
            )
            assert isinstance(transcript, Transcript)
            if encoding in {"flac", "s16le"}:
                assert counts[transcript.task_id] > 1
            assert verified[transcript.task_id] == (len(samples), len(samples))
            assert_gapless(decode_spans(transcript.text), 90_000, backend.calls)

        proxy = ProxyServer(
            "127.0.0.1", 0, [BackendState(id="e2e-server", url=backend.url)]
        )
        async with proxy.serve() as listener:
            proxy_url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
            transcript = await transcribe_file(
                audio_path,
                proxy_url,
                encoding="flac",
                seg_duration=100,
                seg_overlap=0,
                deadline_total=240,
            )
        assert isinstance(transcript, Transcript)
        assert_gapless(decode_spans(transcript.text), 90_000, backend.calls)
    finally:
        await backend.stop()
