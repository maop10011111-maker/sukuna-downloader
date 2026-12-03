"""Tests for multi-platform detection and restricted/unsupported site classification."""

from __future__ import annotations

import pytest

from platform_detector import Platform, detect_platform


@pytest.mark.parametrize(
    ("url", "expected_platform", "expected_audio"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", Platform.YOUTUBE, True),
        ("https://youtu.be/dQw4w9WgXcQ", Platform.YOUTUBE, True),
        ("https://www.youtube.com/shorts/abc123XYZ", Platform.YOUTUBE_SHORTS, True),
        ("https://www.instagram.com/reel/C123456/", Platform.INSTAGRAM_REELS, False),
        ("https://www.instagram.com/p/C123456/", Platform.INSTAGRAM, False),
        ("https://www.pinterest.com/pin/123456789/", Platform.PINTEREST, False),
        ("https://pin.it/abc123", Platform.PINTEREST, False),
        ("https://www.tiktok.com/@user/video/123456", Platform.TIKTOK, False),
        ("https://www.facebook.com/watch/?v=123456", Platform.FACEBOOK, False),
        ("https://fb.watch/abc123/", Platform.FACEBOOK, False),
        ("https://x.com/user/status/123456", Platform.TWITTER_X, False),
        ("https://twitter.com/user/status/123456", Platform.TWITTER_X, False),
        ("https://www.reddit.com/r/videos/comments/abc/title/", Platform.REDDIT, False),
        ("https://cdn.example.com/media/clip.mp4", Platform.DIRECT_MEDIA, True),
        ("https://cdn.example.com/audio/song.mp3", Platform.DIRECT_MEDIA, False),
    ],
)
def test_supported_platforms_detected(
    url: str, expected_platform: Platform, expected_audio: bool
) -> None:
    info = detect_platform(url)
    assert info.is_supported is True
    assert info.platform == expected_platform
    assert info.supports_audio_extraction is expected_audio


@pytest.mark.parametrize(
    "url",
    [
        "https://www.netflix.com/watch/80000001",
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
        "https://music.apple.com/us/album/example/12345",
        "https://www.disneyplus.com/video/123",
        "https://www.crunchyroll.com/watch/123",
    ],
)
def test_drm_platforms_explicitly_rejected(url: str) -> None:
    info = detect_platform(url)
    assert info.is_supported is False
    assert info.platform == Platform.UNSUPPORTED
    assert info.reason and "DRM" in info.reason


def test_unknown_website_marked_unsupported() -> None:
    info = detect_platform("https://example.org/some-article.html")
    assert info.is_supported is False
    assert info.platform == Platform.UNSUPPORTED
    assert info.reason and "Supported sources" in info.reason
