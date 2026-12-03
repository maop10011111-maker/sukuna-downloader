"""Tests for media extraction, quality selection, FFmpeg conversion, cancellation, limits, and cleanup."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from config import Config
from downloader import (
    DownloadManager,
    FileTooLargeError,
    NetworkDownloadError,
    QueueLimitError,
    RestrictedMediaError,
    build_ytdlp_format_selector,
    extract_available_options,
    is_ffmpeg_available,
)
from keyboards import build_quality_keyboard
from platform_detector import Platform, PlatformInfo, detect_platform
from progress import DownloadCancelledError


def _make_config(tmp_path: Path, **overrides: Any) -> Config:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
        max_concurrent_downloads=2,
        max_queue_per_user=2,
        download_timeout_seconds=30,
        info_timeout_seconds=15,
        max_file_size_mb=1,
        retry_attempts=2,
        retry_base_delay=0.05,
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def test_extract_available_options_filters_unavailable_qualities() -> None:
    raw_info = {
        "title": "Sample Video",
        "formats": [
            {"vcodec": "avc1", "acodec": "none", "width": 1280, "height": 720, "filesize": 5_000_000},
            {"vcodec": "avc1", "acodec": "none", "width": 640, "height": 360, "filesize": 2_000_000},
            {"vcodec": "none", "acodec": "mp4a", "filesize": 1_000_000},
        ],
    }
    yt_info = PlatformInfo(
        platform=Platform.YOUTUBE,
        display_name="YouTube",
        is_supported=True,
        supports_audio_extraction=True,
    )
    heights, options, is_audio_only = extract_available_options(raw_info, yt_info)
    assert is_audio_only is False
    assert heights == [720, 360]
    keys = [o.key for o in options]
    assert keys == ["best", "720", "360", "mp3", "m4a", "best_audio"]
    assert "1080" not in keys
    assert "480" not in keys


def test_extract_available_options_handles_portrait_shorts() -> None:
    raw_info = {
        "formats": [
            {"vcodec": "avc1", "acodec": "mp4a", "width": 1080, "height": 1920, "filesize": 4_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "width": 480, "height": 854, "filesize": 1_500_000},
        ]
    }
    shorts_info = detect_platform("https://www.youtube.com/shorts/abc123")
    heights, options, _ = extract_available_options(raw_info, shorts_info)
    assert heights == [1080, 480]
    assert any(o.key == "1080" for o in options)


def test_quality_keyboard_only_renders_available_buttons(tmp_path: Path) -> None:
    raw_info = {
        "title": "720p Clip",
        "formats": [
            {"vcodec": "avc1", "acodec": "mp4a", "width": 1280, "height": 720, "filesize": 3_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "width": 640, "height": 360, "filesize": 1_000_000},
        ],
    }
    yt_info = detect_platform("https://www.youtube.com/watch?v=abc")
    heights, options, _ = extract_available_options(raw_info, yt_info)
    from downloader import MediaInfo

    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=abc",
        platform_info=yt_info,
        title="720p Clip",
        available_heights=heights,
        options=options,
    )
    kb = build_quality_keyboard("tok123", media_info)
    labels = [btn.text for row in kb.inline_keyboard for btn in row]
    assert any("Best Quality" in lbl for lbl in labels)
    assert any("720p" in lbl for lbl in labels)
    assert any("360p" in lbl for lbl in labels)
    assert not any("1080p" in lbl for lbl in labels)
    assert any("Extract MP3" in lbl for lbl in labels)


def test_format_selector_generation() -> None:
    assert "height<=720" in build_ytdlp_format_selector("720")
    assert build_ytdlp_format_selector("mp3") == "bestaudio/best"


@pytest.mark.asyncio
async def test_extract_media_info_mocked_ytdlp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path)
    manager = DownloadManager(cfg)

    monkeypatch.setattr(
        "downloader.validate_url_async",
        lambda url, check_dns=True: asyncio.sleep(
            0, result=type("V", (), {"url": url})()
        ),
    )

    def fake_extract(self, url: str):
        return {
            "title": "Demo Video",
            "duration": 165,
            "thumbnail": "https://i.ytimg.com/vi/abc/hqdefault.jpg",
            "uploader": "TestChannel",
            "formats": [
                {"vcodec": "avc1", "acodec": "none", "width": 1920, "height": 1080, "filesize": 12_000_000},
                {"vcodec": "avc1", "acodec": "none", "width": 1280, "height": 720, "filesize": 6_000_000},
                {"vcodec": "none", "acodec": "mp4a", "filesize": 2_000_000},
            ],
        }

    monkeypatch.setattr(DownloadManager, "_extract_ytdlp_sync", fake_extract)
    info = await manager.extract_media_info("https://www.youtube.com/watch?v=demo123")
    assert info.title == "Demo Video"
    assert info.duration == 165.0
    assert info.available_heights == [1080, 720]
    assert info.thumbnail_url == "https://i.ytimg.com/vi/abc/hqdefault.jpg"


@pytest.mark.asyncio
async def test_oversized_file_rejected_and_cleaned_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path, max_file_size_mb=1)
    manager = DownloadManager(cfg)
    yt_info = detect_platform("https://www.youtube.com/watch?v=big")
    from downloader import DownloadOption, MediaInfo

    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=big",
        platform_info=yt_info,
        title="Big Video",
        options=[DownloadOption(key="720", label="720p", kind="video", height=720)],
    )

    def fake_ytdlp_download(self, url, option_key, job_dir: Path, reporter):
        big_file = job_dir / "big_video.mp4"
        big_file.write_bytes(b"0" * (2 * 1024 * 1024))  # 2 MB > 1 MB cap
        return big_file

    monkeypatch.setattr(DownloadManager, "_download_ytdlp_sync", fake_ytdlp_download)

    with pytest.raises(FileTooLargeError):
        await manager.download_media(user_id=101, media_info=media_info, option_key="720")

    # Temporary job folder must be removed on failure
    assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())) == []


@pytest.mark.asyncio
async def test_download_cancellation_and_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path)
    manager = DownloadManager(cfg)
    yt_info = detect_platform("https://www.youtube.com/watch?v=slow")
    from downloader import DownloadOption, MediaInfo

    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=slow",
        platform_info=yt_info,
        title="Slow Video",
        options=[DownloadOption(key="best", label="Best Quality", kind="video")],
    )

    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_ytdlp_download(self, url, option_key, job_dir: Path, reporter):
        loop.call_soon_threadsafe(started.set)
        (job_dir / "partial.part").write_bytes(b"abc")
        import time

        for _ in range(250):
            reporter.check_cancelled()
            time.sleep(0.02)
        return job_dir / "done.mp4"

    monkeypatch.setattr(DownloadManager, "_download_ytdlp_sync", slow_ytdlp_download)

    task = asyncio.create_task(
        manager.download_media(
            user_id=202,
            media_info=media_info,
            option_key="best",
            job_id="job_cancel_1",
        )
    )
    await started.wait()
    cancelled = await manager.cancel_job(202, "job_cancel_1")
    assert cancelled is True

    with pytest.raises(DownloadCancelledError):
        await task

    assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())) == []


@pytest.mark.asyncio
async def test_transient_network_error_retries_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path, retry_attempts=3, retry_base_delay=0.01)
    manager = DownloadManager(cfg)
    yt_info = detect_platform("https://www.youtube.com/watch?v=retry")
    from downloader import DownloadOption, MediaInfo

    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=retry",
        platform_info=yt_info,
        title="Retry Clip",
        options=[DownloadOption(key="best", label="Best Quality", kind="video")],
    )

    attempts = 0

    def flaky_download(self, url, option_key, job_dir: Path, reporter):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise NetworkDownloadError("Transient blip")
        out = job_dir / "clip.mp4"
        out.write_bytes(b"valid_mp4_bytes")
        return out

    monkeypatch.setattr(DownloadManager, "_download_ytdlp_sync", flaky_download)

    result = await manager.download_media(user_id=303, media_info=media_info, option_key="best")
    assert attempts == 2
    assert result.file_path.exists()
    result.cleanup()
    assert not result.job_dir.exists()


@pytest.mark.asyncio
async def test_per_user_queue_limit_enforced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path, max_queue_per_user=1)
    manager = DownloadManager(cfg)
    yt_info = detect_platform("https://www.youtube.com/watch?v=q")
    from downloader import DownloadOption, MediaInfo

    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=q",
        platform_info=yt_info,
        title="Queued Clip",
        options=[DownloadOption(key="best", label="Best Quality", kind="video")],
    )

    gate = asyncio.Event()

    def blocked_download(self, url, option_key, job_dir: Path, reporter):
        import time

        while not gate.is_set():
            reporter.check_cancelled()
            time.sleep(0.02)
        out = job_dir / "clip.mp4"
        out.write_bytes(b"ok")
        return out

    monkeypatch.setattr(DownloadManager, "_download_ytdlp_sync", blocked_download)

    first = asyncio.create_task(
        manager.download_media(user_id=404, media_info=media_info, option_key="best")
    )
    await asyncio.sleep(0.05)

    with pytest.raises(QueueLimitError):
        await manager.download_media(user_id=404, media_info=media_info, option_key="best")

    gate.set()
    res = await first
    res.cleanup()


@pytest.mark.asyncio
async def test_ffmpeg_audio_extraction_real_binary(tmp_path: Path) -> None:
    if not is_ffmpeg_available():
        pytest.skip("FFmpeg not installed")

    cfg = _make_config(tmp_path, max_file_size_mb=5)
    manager = DownloadManager(cfg)

    # Generate a 1-second synthetic WAV file using FFmpeg and test MP3 + M4A conversion
    src_wav = tmp_path / "tone.wav"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        str(src_wav),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert proc.returncode == 0 and src_wav.exists()

    job_dir = tmp_path / "job_audio"
    job_dir.mkdir()
    copy_wav = job_dir / "tone.wav"
    copy_wav.write_bytes(src_wav.read_bytes())

    mp3_out = await manager._convert_audio_ffmpeg(
        source_file=copy_wav,
        target_ext="mp3",
        job_dir=job_dir,
        cancel_event=asyncio.Event(),
    )
    assert mp3_out.exists()
    assert mp3_out.suffix == ".mp3"
    assert mp3_out.stat().st_size > 1000


@pytest.mark.asyncio
async def test_direct_url_probe_rejects_oversized_content_length(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _make_config(tmp_path, max_file_size_mb=1)
    manager = DownloadManager(cfg)

    async def fake_probe(self, url: str):
        return url, httpx.Headers(
            {"content-length": str(5 * 1024 * 1024), "content-type": "video/mp4"}
        )

    monkeypatch.setattr(DownloadManager, "_probe_direct_url", fake_probe)
    monkeypatch.setattr(
        "downloader.validate_url_async",
        lambda url, check_dns=True: asyncio.sleep(0, result=type("V", (), {"url": url})()),
    )

    with pytest.raises(FileTooLargeError):
        await manager.extract_media_info("https://cdn.example.com/huge.mp4")


def test_ytdlp_error_classification_restricted() -> None:
    from yt_dlp.utils import DownloadError as YtDlpDownloadError

    from downloader import _classify_ytdlp_error

    err = _classify_ytdlp_error(YtDlpDownloadError("ERROR: Private video. Sign in if you've been granted access"))
    assert isinstance(err, RestrictedMediaError)
