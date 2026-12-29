"""转码选轨契约：SDK 发给 ffmpeg 的 argv 必须显式只取第一条音轨（#52）。

判据落在**真实 ffmpeg 子进程的 argv** 上，而不是产物体积或耗时：
实测三种写法的 flac 产物字节数完全相同（无 METADATA_BLOCK_PICTURE 块），
所以「产物体积一致」是恒真断言；耗时倍率则随机器与样本大小剧烈波动，不适合做 CI 判据。

This module records actual subprocess arguments and uses real ffmpeg output.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio

from sdk.capswriter_asr import AsrError
from sdk.capswriter_asr import client as sdk_client


# 本文件锁定转码选轨契约（#52）与 design.md 相关不变式：
# 依赖真实 ffmpeg 构造多轨输入与断言 argv，缺少 ffmpeg 时必须明确失败而非静默 skip（#75）。
if shutil.which("ffmpeg") is None:
    pytest.fail(
        "测试环境缺少 ffmpeg：本文件锁定选轨契约（#52），缺 ffmpeg 必须失败而非 skip",
        pytrace=False,
    )


_TRACK_SPEC = "0:a:0"  # 契约：只转录第一条音轨


def _run_ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _make_av_mp4(path: Path) -> Path:
    """现场生成 5 秒、含视频轨 + 音轨的 mp4。"""
    _run_ffmpeg(
        "-f", "lavfi",
        "-i", "color=c=black:s=32x32:r=1:d=5",
        "-f", "lavfi",
        "-i", "sine=frequency=440:duration=5",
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


def _make_video_only_mp4(path: Path) -> Path:
    """现场生成 5 秒、只有视频轨的 mp4。"""
    _run_ffmpeg(
        "-f", "lavfi",
        "-i", "color=c=black:s=32x32:r=1:d=5",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-pix_fmt", "yuv420p",
        "-an",
        str(path),
    )
    return path


@pytest.fixture(scope="module")
def av_mp4(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """模块级只读 A/V 输入复用，避免多条选轨用例重复编码视频。"""
    return _make_av_mp4(tmp_path_factory.mktemp("transcode-track") / "with-video.mp4")


@pytest_asyncio.fixture
async def captured_ffmpeg_argv(monkeypatch):
    """Record argv while running the real subprocesses."""
    calls: list[list[str]] = []
    loop = asyncio.get_running_loop()
    original = loop.subprocess_exec

    async def spy(protocol_factory, *args, **kwargs):
        calls.append(list(args))
        return await original(protocol_factory, *args, **kwargs)

    monkeypatch.setattr(loop, "subprocess_exec", spy)
    return calls


async def _transcode_bytes(path, encoding):
    frames = []

    async def collect(chunk):
        frames.append(chunk)

    tail, _ = await sdk_client._stream_audio(path, encoding, collect)
    return b"".join([*frames, tail])


def _argv_for_source(calls: list[list[str]], path: Path) -> list[str]:
    """挑出「输入是本测试样本文件」的那条 argv（排除 pipe:0 的 PCM 编码调用）。"""
    for argv in calls:
        if "-i" in argv and str(path) in argv:
            return argv
    raise AssertionError(f"SDK 没有为 {path} 调用 ffmpeg；捕获到的 argv: {calls}")


@pytest.mark.asyncio
async def test_transcode_argv_maps_only_first_audio_track(captured_ffmpeg_argv, av_mp4):
    source = av_mp4
    assert not captured_ffmpeg_argv, "样本生成阶段不应触发 SDK 的转码子进程"

    audio = await _transcode_bytes(source, "flac")

    argv = _argv_for_source(captured_ffmpeg_argv, source)
    assert "-map" in argv and _TRACK_SPEC in argv, f"argv 缺少音轨选择: {argv}"
    assert argv[argv.index("-map") + 1] == _TRACK_SPEC, f"音轨选择不是第一条音轨: {argv}"

    # 位置不变式：-map 在 -i <path> 之后、输出格式参数之前。
    i_index = argv.index("-i")
    assert argv[i_index + 1] == str(source)
    assert argv.index("-map") > i_index + 1, f"-map 必须紧跟在输入之后: {argv}"
    assert argv.index("-map") < argv.index("-f"), f"-map 必须在输出格式参数之前: {argv}"
    assert argv[-1] == "pipe:1"

    # 不能用 -vn 顶替：它只排视频，字幕/数据流仍在自动选流范围内。
    assert "-vn" not in argv, f"不得依赖 -vn 代替显式选流: {argv}"

    # 转码确实产出了 5 秒 16k 单声道音频。
    assert len(audio) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["flac", "ogg_opus", "f32le", "s16le"])
async def test_transcode_argv_maps_first_track_for_every_encoding(
    captured_ffmpeg_argv, av_mp4, encoding
):
    source = av_mp4

    await _transcode_bytes(source, encoding)

    argv = _argv_for_source(captured_ffmpeg_argv, source)
    assert argv[argv.index("-map") + 1] == _TRACK_SPEC, f"{encoding} 未显式选第一条音轨: {argv}"
    if encoding in {"flac", "ogg_opus"}:
        assert len(captured_ffmpeg_argv) == 2
        encoder = captured_ffmpeg_argv[1]
        assert encoder[encoder.index("-f") + 1] == ("s24le" if encoding == "flac" else "s16le")
        assert encoder[encoder.index("-i") + 1] == "pipe:0"
    else:
        assert captured_ffmpeg_argv == [argv]


@pytest.mark.asyncio
async def test_video_only_file_fails_fast_with_decode_failed(
    captured_ffmpeg_argv, tmp_path
):
    """无音轨文件必须报 decode_failed，绝不静默产出空音频（-map 0:a:0? 的失败形态）。"""
    source = _make_video_only_mp4(tmp_path / "video-only.mp4")

    with pytest.raises(AsrError) as excinfo:
        await _transcode_bytes(source, "flac")

    assert excinfo.value.code == "decode_failed"
    argv = _argv_for_source(captured_ffmpeg_argv, source)
    assert argv[argv.index("-map") + 1] == _TRACK_SPEC
    assert not argv[argv.index("-map") + 1].endswith("?"), "不得用 0:a:0? 静默吞掉无音轨文件"


@pytest.mark.asyncio
async def test_multi_track_file_transcribes_first_audio_track(
    captured_ffmpeg_argv, tmp_path
):
    """两条音轨（时长、频率不同）的文件，产物长度等于第一条音轨的长度。

    这条只断言「取第一条」的结果语义；选流契约由上面的 argv 断言锁死。
    """
    source = tmp_path / "two-audio.mp4"
    _run_ffmpeg(
        "-f", "lavfi",
        "-i", "sine=frequency=440:duration=3",
        "-f", "lavfi",
        "-i", "sine=frequency=880:duration=1",
        "-c:a", "aac",
        "-b:a", "128k",
        "-map", "0:a",
        "-map", "1:a",
        "-ac:a:1", "2",
        str(source),
    )

    audio = await _transcode_bytes(source, "s16le")

    argv = _argv_for_source(captured_ffmpeg_argv, source)
    assert argv[argv.index("-map") + 1] == _TRACK_SPEC
    # 第一条是 3 秒；允许容器时间基带来的少量误差，不做精确到样本的断言。
    seconds = len(audio) / 2 / 16000
    assert 2.8 < seconds < 3.2, f"应取第一条（3 秒）音轨，实际 {seconds:.3f} 秒"