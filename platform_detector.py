"""Platform detection and supported/restricted source classification."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from urllib.parse import urlparse


class Platform(StrEnum):
    """Normalized media platforms handled by Sukuna Downloader."""

    YOUTUBE = "youtube"
    YOUTUBE_SHORTS = "youtube_shorts"
    INSTAGRAM_REELS = "instagram_reels"
    INSTAGRAM = "instagram"
    PINTEREST = "pinterest"
    TIKTOK = "tiktok"
    FACEBOOK = "facebook"
    TWITTER_X = "twitter_x"
    REDDIT = "reddit"
    DIRECT_MEDIA = "direct_media"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class PlatformInfo:
    """Detection metadata for a user-supplied URL."""

    platform: Platform
    display_name: str
    is_supported: bool
    supports_audio_extraction: bool = False
    supports_gallery_dl: bool = False
    is_direct_media: bool = False
    reason: str | None = None


DIRECT_VIDEO_EXTENSIONS = frozenset({".mp4", ".m4v", ".mov", ".webm", ".mkv"})
DIRECT_AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".wav", ".flac"})
DIRECT_MEDIA_EXTENSIONS = DIRECT_VIDEO_EXTENSIONS | DIRECT_AUDIO_EXTENSIONS

_DRM_AND_SUBSCRIPTION_DOMAINS = (
    "netflix.com",
    "disneyplus.com",
    "hulu.com",
    "primevideo.com",
    "hbomax.com",
    "max.com",
    "spotify.com",
    "open.spotify.com",
    "music.apple.com",
    "tv.apple.com",
    "crunchyroll.com",
    "onlyfans.com",
    "patreon.com",
    "tidal.com",
    "deezer.com",
    "peacocktv.com",
    "paramountplus.com",
)


def _matches_domain(hostname: str, domains: tuple[str, ...]) -> bool:
    host = hostname.lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _is_pinterest_domain(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if host == "pin.it" or host.endswith(".pin.it"):
        return True
    parts = host.split(".")
    return "pinterest" in parts


def detect_platform(url: str) -> PlatformInfo:
    """Inspect a validated HTTP/HTTPS URL and classify its media platform."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.lower()
    ext = PurePosixPath(path).suffix.lower()

    if _matches_domain(host, _DRM_AND_SUBSCRIPTION_DOMAINS):
        return PlatformInfo(
            platform=Platform.UNSUPPORTED,
            display_name="Restricted / DRM Platform",
            is_supported=False,
            reason=(
                "This site uses DRM, paid subscriptions, or strict access controls. "
                "Sukuna Downloader only supports public, non-DRM media."
            ),
        )

    # Check direct media file links before domain matching (handles CDN links too).
    if ext in DIRECT_MEDIA_EXTENSIONS:
        is_audio = ext in DIRECT_AUDIO_EXTENSIONS
        return PlatformInfo(
            platform=Platform.DIRECT_MEDIA,
            display_name="Direct Audio" if is_audio else "Direct Video",
            is_supported=True,
            supports_audio_extraction=not is_audio,
            supports_gallery_dl=False,
            is_direct_media=True,
        )

    if _matches_domain(
        host,
        ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    ):
        is_shorts = "/shorts/" in path
        return PlatformInfo(
            platform=Platform.YOUTUBE_SHORTS if is_shorts else Platform.YOUTUBE,
            display_name="YouTube Shorts" if is_shorts else "YouTube",
            is_supported=True,
            supports_audio_extraction=True,
            supports_gallery_dl=False,
        )

    if _matches_domain(host, ("instagram.com", "instagr.am")):
        if "/stories/" in path:
            return PlatformInfo(
                platform=Platform.INSTAGRAM,
                display_name="Instagram",
                is_supported=True,
                supports_audio_extraction=False,
                supports_gallery_dl=True,
                reason="Note: Instagram Stories frequently require login and may not be accessible publicly.",
            )
        is_reel = "/reel/" in path or "/reels/" in path
        return PlatformInfo(
            platform=Platform.INSTAGRAM_REELS if is_reel else Platform.INSTAGRAM,
            display_name="Instagram Reels" if is_reel else "Instagram",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=True,
        )

    if _is_pinterest_domain(host):
        return PlatformInfo(
            platform=Platform.PINTEREST,
            display_name="Pinterest",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=True,
        )

    if _matches_domain(host, ("tiktok.com",)):
        return PlatformInfo(
            platform=Platform.TIKTOK,
            display_name="TikTok",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=False,
        )

    if _matches_domain(host, ("facebook.com", "fb.watch", "fb.com")):
        return PlatformInfo(
            platform=Platform.FACEBOOK,
            display_name="Facebook",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=False,
        )

    if _matches_domain(host, ("twitter.com", "x.com", "vxtwitter.com", "fxtwitter.com")):
        return PlatformInfo(
            platform=Platform.TWITTER_X,
            display_name="X / Twitter",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=True,
        )

    if _matches_domain(host, ("reddit.com", "redd.it")):
        return PlatformInfo(
            platform=Platform.REDDIT,
            display_name="Reddit",
            is_supported=True,
            supports_audio_extraction=False,
            supports_gallery_dl=True,
        )

    return PlatformInfo(
        platform=Platform.UNSUPPORTED,
        display_name=host or "Unknown Website",
        is_supported=False,
        reason=(
            f"The website '{host or 'unknown'}' is not on Sukuna Downloader's supported platform list.\n\n"
            "Supported sources:\n"
            "• YouTube & YouTube Shorts (video & audio)\n"
            "• Instagram Reels & public videos\n"
            "• Pinterest, TikTok, Facebook (public), X/Twitter, Reddit\n"
            "• Direct .mp4 / .mp3 / .m4a / .webm media links"
        ),
    )


SUPPORTED_PLATFORMS_SUMMARY = (
    "• YouTube (Videos, Shorts & MP3/M4A Audio)\n"
    "• Instagram (Reels & public videos)\n"
    "• Pinterest (Public videos)\n"
    "• TikTok (Public videos)\n"
    "• Facebook (Public videos)\n"
    "• X / Twitter (Public videos)\n"
    "• Reddit (Public videos)\n"
    "• Direct media URLs (.mp4, .mp3, .m4a, .webm, etc.)"
)
