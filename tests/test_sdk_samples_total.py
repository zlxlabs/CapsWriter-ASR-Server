"""SDK 实际压缩字节流与样本数声明的回归测试。"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import shutil
import struct
import subprocess
import time
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
import websockets
from websockets.datastructures import Headers

from core.server.connection.audio_decoder import AudioDecoder
from sdk.capswriter_asr import AsrError, Transcript, transcribe_file
from sdk.capswriter_asr import client as sdk_client


# 关键不变式 1、6（docs/sessions/261001-samples-total-source/design.md）依赖真实 ffmpeg 锁定：
# 缺少 ffmpeg 时必须明确失败，禁止静默 skip 导致不变式未被真正验证（#75）。
if shutil.which("ffmpeg") is None:
    pytest.fail(
        "测试环境缺少 ffmpeg：本文件锁定 design.md 关键不变式 1/6，缺 ffmpeg 必须失败而非 skip",
        pytrace=False,
    )



def _run_ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _iter_boxes(data: bytearray, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size = struct.unpack_from(">I", data, offset)[0]
        box_type = bytes(data[offset + 4:offset + 8])
        header_size = 8
        if size == 1:
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header_size = 16
        elif size == 0:
            size = end - offset
        box_end = offset + size
        if box_end > end or size < header_size:
            raise AssertionError(f"无效 MP4 box: {box_type!r} @{offset}")
        yield offset, header_size, box_type, box_end
        offset = box_end


def _shorten_mp4_header(path: Path) -> None:
    data = bytearray(path.read_bytes())
    containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
    duration_offsets = {b"mvhd": (16, 20), b"mdhd": (16, 20), b"tkhd": (24, 28)}

    def visit(start: int, end: int) -> None:
        for offset, header_size, box_type, box_end in _iter_boxes(data, start, end):
            payload = offset + header_size
            if box_type in duration_offsets:
                version = data[payload]
                offset_v0, offset_v1 = duration_offsets[box_type]
                duration_offset = offset_v0 if version == 0 else offset_v1
                width = 4 if version == 0 else 8
                duration = int.from_bytes(
                    data[payload + duration_offset:payload + duration_offset + width],
                    "big",
                )
                data[payload + duration_offset:payload + duration_offset + width] = (
                    (duration // 2).to_bytes(width, "big")
                )
            if box_type in containers:
                visit(payload, box_end)

    visit(0, len(data))
    path.write_bytes(data)


@pytest.fixture(scope="module")
def shortened_mp4(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("samples-total") / "shortened.mp4"
    _run_ffmpeg(
        "-f", "lavfi",
        "-i", "sine=frequency=440:duration=60",
        "-ar", "48000",
        "-ac", "2",
        "-c:a", "aac",
        "-b:a", "128k",
        str(path),
    )
    _shorten_mp4_header(path)
    return path


@pytest.fixture(scope="module")
def mismatched_tracks_mp4(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("samples-total") / "mismatched-tracks.mp4"
    _run_ffmpeg(
        "-f", "lavfi",
        "-i", "color=c=black:s=32x32:r=1:d=300",
        "-f", "lavfi",
        "-i", "sine=frequency=440:duration=60",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-map", "0:v",
        "-map", "1:a",
        str(path),
    )
    return path


def _decoded_sample_count(path: Path) -> int:
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(path), "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert len(result.stdout) % 2 == 0
    return len(result.stdout) // 2


@asynccontextmanager
async def _capture_server(on_final=None):
    state = {"frames": [], "errors": []}

    async def process_request(connection, request):
        path = request.path if hasattr(request, "path") else connection
        if path != "/health":
            return None
        headers = Headers()
        headers["Content-Type"] = "application/json"
        body = json.dumps({
            "protocol_version": 2,
            "encodings": ["flac", "ogg_opus", "f32le", "s16le"],
        }).encode()
        if hasattr(request, "path"):
            from websockets.http11 import Response

            return Response(200, HTTPStatus.OK.phrase, headers, body)
        return HTTPStatus.OK, headers, body

    async def receive(ws):
        async for message in ws:
            frame = json.loads(message)
            state["frames"].append(frame)
            if frame["is_final"]:
                if on_final is not None:
                    on_final()
                await ws.send(json.dumps({
                    "type": "result",
                    "task_id": frame["task_id"],
                    "is_final": True,
                    "text": "ok",
                    "duration": 0.0,
                }))
                return

    async with websockets.serve(
        receive,
        "127.0.0.1",
        0,
        process_request=process_request,
        ping_interval=None,
        max_size=None,
        max_queue=None,
    ) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}", state


async def _server_decoded_samples(frames, encoding):
    async with AudioDecoder(encoding) as decoder:
        async def feed():
            for frame in frames:
                await decoder.feed(base64.b64decode(frame["data"]))
            await decoder.finish()

        async def consume():
            async for _ in decoder.pcm_chunks():
                pass

        await asyncio.gather(feed(), consume())
        return decoder.samples_emitted


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", ["shortened", "mismatched"])
@pytest.mark.parametrize("encoding", ["flac", "ogg_opus"])
async def test_compressed_samples_total_matches_actual_sent_stream(
    fixture_name, encoding, shortened_mp4, mismatched_tracks_mp4,
):
    path = {
        "shortened": shortened_mp4,
        "mismatched": mismatched_tracks_mp4,
    }[fixture_name]
    expected_samples = _decoded_sample_count(path)

    async with _capture_server() as (url, state):
        transcript = await transcribe_file(path, url, encoding=encoding)

    assert isinstance(transcript, Transcript)
    assert transcript.text == "ok"
    assert not state["errors"]
    assert state["frames"][-1]["is_final"] is True
    assert state["frames"][-1]["samples_total"] == expected_samples
    assert await _server_decoded_samples(state["frames"], encoding) == expected_samples
    assert all(not frame["is_final"] and "samples_total" not in frame for frame in state["frames"][:-1])
    assert all(frame["encoding"] == encoding for frame in state["frames"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", ["shortened", "mismatched"])
@pytest.mark.parametrize("encoding,sample_width", [("f32le", 4), ("s16le", 2)])
async def test_raw_samples_total_matches_sent_bytes(
    fixture_name, encoding, sample_width, shortened_mp4, mismatched_tracks_mp4,
):
    path = {
        "shortened": shortened_mp4,
        "mismatched": mismatched_tracks_mp4,
    }[fixture_name]

    async with _capture_server() as (url, state):
        transcript = await transcribe_file(path, url, encoding=encoding)

    sent_payload_bytes = sum(
        len(base64.b64decode(frame["data"]))
        for frame in state["frames"]
    )
    assert isinstance(transcript, Transcript)
    assert sent_payload_bytes > 0
    assert state["frames"][-1]["samples_total"] == sent_payload_bytes // sample_width
    assert await _server_decoded_samples(state["frames"], encoding) == sent_payload_bytes // sample_width


@pytest.mark.asyncio
@pytest.mark.parametrize("at_deadline", [False, True])
async def test_deadline_uses_decoded_sample_count(monkeypatch, mismatched_tracks_mp4, at_deadline):
    expected_samples = _decoded_sample_count(mismatched_tracks_mp4)
    duration = expected_samples / 16000
    assert duration < 61  # The video track, and thus the container, lasts 300 seconds.
    clock = 1000.0
    expected_deadline = clock + (duration * 4 + 120)
    monkeypatch.setattr(sdk_client, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock))

    def release_result():
        nonlocal clock
        clock = expected_deadline if at_deadline else math.nextafter(expected_deadline, -math.inf)

    async with _capture_server(on_final=release_result) as (url, state):
        if at_deadline:
            with pytest.raises(AsrError) as caught:
                await transcribe_file(mismatched_tracks_mp4, url, encoding="flac")
            assert caught.value.code == "timeout"
            assert f"自动预算 {duration * 4 + 120:.0f} 秒（音频 {duration:.1f} 秒）" in caught.value.message
        else:
            transcript = await transcribe_file(mismatched_tracks_mp4, url, encoding="flac")
            assert transcript.text == "ok"
    assert state["frames"][-1]["samples_total"] == expected_samples


@pytest.mark.asyncio
async def test_flac_preserves_pcm_below_the_16_bit_quantization_step(tmp_path):
    source = tmp_path / "quiet-24-bit.wav"
    samples = np.array([1, -1, 3, -3] * 80, dtype=np.int32) << 8
    sf.write(source, samples, 16000, subtype="PCM_24")
    async with _capture_server() as (url, state):
        await transcribe_file(source, url, encoding="flac")
    payload = b"".join(base64.b64decode(frame["data"]) for frame in state["frames"])
    decoded = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "flac", "-i", "pipe:0",
         "-f", "s32le", "pipe:1"],
        input=payload, capture_output=True, check=True,
    )
    np.testing.assert_array_equal(np.frombuffer(decoded.stdout, dtype="<i4"), samples)
    assert state["frames"][-1]["samples_total"] == len(samples)


@pytest.mark.asyncio
async def test_short_opus_samples_include_resampler_safe_padding(tmp_path):
    source = tmp_path / "tiny.wav"
    sf.write(source, np.zeros(24, dtype=np.int16), 16000)
    async with _capture_server() as (url, state):
        transcript = await transcribe_file(source, url, encoding="ogg_opus")
    assert isinstance(transcript, Transcript)
    assert state["frames"][-1]["samples_total"] == 320
    assert await _server_decoded_samples(state["frames"], "ogg_opus") == 320


@pytest.mark.asyncio
async def test_transcription_never_shells_out_to_ffprobe(
    monkeypatch, tmp_path,
):
    """声明值只能来自自己发出的字节流；任何 ffprobe 探测都是回归。

    假 ffprobe 一旦被调用就退出码 1 并输出 N/A（旧实现的失败形态），
    因此若有人重新引入「读容器时长」路径，本用例会变红而不是静默通过。
    """
    source = tmp_path / "source.wav"
    sf.write(source, np.zeros(16000, dtype=np.float32), 16000, subtype="FLOAT")
    tool_dir = tmp_path / "probe"
    tool_dir.mkdir()
    ffprobe = tool_dir / "ffprobe"
    ffprobe.write_text(
        "#!/bin/sh\nprintf 'ffprobe-was-called\\n' >> \"$CAPSWRITER_FFPROBE_CALL_LOG\"\n"
        "printf 'N/A\\n'\nexit 1\n",
        encoding="utf-8",
    )
    ffprobe.chmod(0o755)
    call_log = tmp_path / "ffprobe-calls.log"
    monkeypatch.setenv("PATH", f"{tool_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CAPSWRITER_FFPROBE_CALL_LOG", str(call_log))

    async with _capture_server() as (url, state):
        transcript = await transcribe_file(source, url, encoding="flac")

    assert transcript.text == "ok"
    assert state["frames"][-1]["is_final"] is True
    assert state["frames"][-1]["samples_total"] == 16000
    assert not call_log.exists(), "SDK 不得调用 ffprobe 探测音频时长"
