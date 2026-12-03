"""Async multi-platform download engine powered by yt-dlp, gallery-dl, httpx, and FFmpeg."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
import yt_dlp
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from config import Config
from platform_detector import (
    DIRECT_AUDIO_EXTENSIONS,
    PlatformInfo,
    detect_platform,
)
from progress import DownloadCancelledError, ProgressCallback, ProgressReporter
from utils import (
    cleanup_path,
    format_bytes,
    safe_job_dir,
    sanitize_filename,
    validate_url_async,
)

logger = logging.getLogger(__name__)

STANDARD_HEIGHTS = (1080, 720, 480, 360)
MAX_DIRECT_REDIRECTS = 5
DIRECT_CHUNK_SIZE = 64 * 1024

OptionKey = Literal["best", "1080", "720", "480", "360", "mp3", "m4a", "best_audio"]


class DownloaderError(Exception):
    """Base user-facing downloader error."""


class UnsupportedMediaError(DownloaderError):
    """Raised when the URL or platform cannot be downloaded."""


class RestrictedMediaError(DownloaderError):
    """Raised when media is DRM-protected, private, paywalled, or login-restricted."""


class FileTooLargeError(DownloaderError):
    """Raised when media exceeds Telegram's configured file-size limit."""

    def __init__(self, message: str, *, file_size: int | None = None, max_size: int | None = None) -> None:
        super().__init__(message)
        self.file_size = file_size
        self.max_size = max_size


class NetworkDownloadError(DownloaderError):
    """Raised on transient network failures (eligible for automatic retries)."""


class DownloadTimeoutError(DownloaderError):
    """Raised when info extraction or downloading exceeds configured timeout."""


class QueueLimitError(DownloaderError):
    """Raised when a user already has too many queued/active downloads."""


@dataclass(frozen=True, slots=True)
class DownloadOption:
    """Single selectable quality or audio extraction choice."""

    key: OptionKey
    label: str
    kind: Literal["video", "audio"]
    height: int | None = None
    estimated_bytes: int | None = None


@dataclass(slots=True)
class MediaInfo:
    """Extracted metadata and available download options for a URL."""

    url: str
    platform_info: PlatformInfo
    title: str
    duration: float | None = None
    thumbnail_url: str | None = None
    uploader: str | None = None
    is_audio_only: bool = False
    available_heights: list[int] = field(default_factory=list)
    options: list[DownloadOption] = field(default_factory=list)
    backend: Literal["yt-dlp", "gallery-dl", "direct"] = "yt-dlp"


@dataclass(slots=True)
class DownloadResult:
    """Completed local download ready to be uploaded to Telegram."""

    file_path: Path
    job_dir: Path
    title: str
    media_type: Literal["video", "audio", "document", "photo"]
    file_size: int
    duration: int | None = None
    performer: str | None = None

    def cleanup(self) -> None:
        """Delete temporary files and the isolated job directory."""
        cleanup_path(self.job_dir)


@dataclass(slots=True)
class ActiveJob:
    """Tracks an active or queued download so it can be cancelled on demand."""

    job_id: str
    user_id: int
    url: str
    cancel_event: asyncio.Event
    task: asyncio.Task[Any] | None = None
    status: str = "queued"


def is_ffmpeg_available() -> bool:
    """Return True if FFmpeg binary is available on PATH."""
    return shutil.which("ffmpeg") is not None


def _classify_ytdlp_error(exc: Exception) -> DownloaderError:
    """Map raw yt-dlp error strings to clear user-facing exception types."""
    msg = str(exc)
    lower = msg.lower()

    restricted_markers = (
        "private",
        "login",
        "sign in",
        "cookies",
        "drm",
        "protected",
        "members-only",
        "members only",
        "subscriber",
        "paywall",
        "age-restricted",
        "confirm your age",
        "403 forbidden",
        "http error 401",
        "http error 403",
        "account is private",
        "not available in your country",
    )
    if any(marker in lower for marker in restricted_markers):
        return RestrictedMediaError(
            "This media is private, DRM-protected, age/login-restricted, or unavailable publicly. "
            "Sukuna Downloader only accesses public, unrestricted media."
        )

    unsupported_markers = (
        "unsupported url",
        "no video formats found",
        "unable to extract",
        "video unavailable",
        "this video is unavailable",
        "http error 404",
        "not found",
        "removed by the uploader",
    )
    if any(marker in lower for marker in unsupported_markers):
        return UnsupportedMediaError(
            "Could not find downloadable public media at this link. "
            "It may be deleted, private, or from an unsupported page."
        )

    network_markers = (
        "timed out",
        "timeout",
        "connection",
        "temporarily unavailable",
        "http error 429",
        "too many requests",
        "http error 5",
        "urlopen error",
        "name resolution",
        "ssl",
        "eof",
        "reset by peer",
    )
    if any(marker in lower for marker in network_markers):
        return NetworkDownloadError(
            "A temporary network error occurred while reaching the media server."
        )

    return DownloaderError("Failed to process this media link.")


def extract_available_options(
    raw_info: dict[str, Any],
    platform_info: PlatformInfo,
) -> tuple[list[int], list[DownloadOption], bool]:
    """Compute available video heights and selectable download options from yt-dlp info."""
    formats = raw_info.get("formats") or []
    best_audio_size: int | None = None
    best_video_size: int | None = None
    has_video = False
    has_audio = False

    # Map standard tiers (1080, 720, 480, 360) -> max estimated size for that tier.
    tier_sizes: dict[int, int | None] = {}

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        proto = str(fmt.get("protocol") or "").lower()
        if proto == "mhtml":
            continue

        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        size_int = int(size) if isinstance(size, (int, float)) and size > 0 else None

        if acodec and acodec != "none":
            has_audio = True
            if (
                vcodec in (None, "none")
                and size_int is not None
                and (best_audio_size is None or size_int > best_audio_size)
            ):
                best_audio_size = size_int

        if vcodec and vcodec != "none":
            has_video = True
            w = fmt.get("width") or 0
            h = fmt.get("height") or 0
            effective_h = min(int(w), int(h)) if (w and h) else int(h or 0)

            combined_est = size_int
            if acodec in (None, "none") and size_int is not None and best_audio_size is not None:
                combined_est = size_int + best_audio_size

            if combined_est is not None and (best_video_size is None or combined_est > best_video_size):
                best_video_size = combined_est

            if effective_h > 0:
                for tier in STANDARD_HEIGHTS:
                    if abs(effective_h - tier) <= 40:
                        existing = tier_sizes.get(tier)
                        if tier not in tier_sizes or (
                            combined_est is not None and (existing is None or combined_est > existing)
                        ):
                            tier_sizes[tier] = combined_est

    # Some extractors expose a single top-level media entry with no formats list.
    if not formats and raw_info.get("url"):
        ext = f".{str(raw_info.get('ext') or '').lower().lstrip('.')}"
        if ext in DIRECT_AUDIO_EXTENSIONS:
            has_audio = True
        else:
            has_video = True
            has_audio = True

    is_audio_only = has_audio and not has_video
    available_heights = [tier for tier in STANDARD_HEIGHTS if tier in tier_sizes]
    options: list[DownloadOption] = []

    if has_video:
        options.append(
            DownloadOption(
                key="best",
                label="Best Quality",
                kind="video",
                height=None,
                estimated_bytes=best_video_size,
            )
        )
        for tier in available_heights:
            options.append(
                DownloadOption(
                    key=str(tier),  # type: ignore[arg-type]
                    label=f"{tier}p",
                    kind="video",
                    height=tier,
                    estimated_bytes=tier_sizes.get(tier),
                )
            )

    if platform_info.supports_audio_extraction or is_audio_only:
        options.append(DownloadOption(key="mp3", label="MP3", kind="audio"))
        options.append(DownloadOption(key="m4a", label="M4A", kind="audio"))
        options.append(
            DownloadOption(
                key="best_audio",
                label="Best Audio",
                kind="audio",
                estimated_bytes=best_audio_size,
            )
        )

    return available_heights, options, is_audio_only


def build_ytdlp_format_selector(option_key: OptionKey) -> str:
    """Return a clean yt-dlp format selector string for the chosen quality."""
    if option_key in {"mp3", "m4a", "best_audio"}:
        return "bestaudio/best"
    if option_key == "best":
        return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
    height = int(option_key)
    # Match either landscape height<=H or portrait width<=H so Shorts/Reels respect tier caps.
    return (
        f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[width<={height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}][ext=mp4]/best[height<={height}]/best"
    )


class DownloadManager:
    """Manages media info extraction, queued/concurrent downloads, retries, and cleanup."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.config.ensure_download_dir()
        self._global_semaphore = asyncio.Semaphore(config.max_concurrent_downloads)
        self._user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._user_queue_counts: dict[int, int] = defaultdict(int)
        self._jobs_by_user: dict[int, dict[str, ActiveJob]] = defaultdict(dict)
        self._jobs_lock = asyncio.Lock()

    def _base_ytdlp_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "color": "never",
            "socket_timeout": 20,
            "retries": 0,
            "windowsfilenames": True,
            "ignoreconfig": True,
        }
        cookies_path = self.config.get_cookies_file()
        if cookies_path is not None:
            opts["cookiefile"] = str(cookies_path)
        return opts

    async def extract_media_info(self, url: str, platform_info: PlatformInfo | None = None) -> MediaInfo:
        """Inspect URL and return title, thumbnail, duration, and genuinely available options."""
        validated = await validate_url_async(url, check_dns=True)
        info_cls = platform_info or detect_platform(validated.url)
        if not info_cls.is_supported:
            raise UnsupportedMediaError(info_cls.reason or "This website is not supported.")

        if info_cls.is_direct_media:
            return await self._extract_direct_media_info(validated.url, info_cls)

        try:
            raw_info = await asyncio.wait_for(
                asyncio.to_thread(self._extract_ytdlp_sync, validated.url),
                timeout=self.config.info_timeout_seconds,
            )
        except TimeoutError as exc:
            raise DownloadTimeoutError(
                "Timed out while fetching media details. Please try again shortly."
            ) from exc
        except UnsupportedMediaError:
            if info_cls.supports_gallery_dl and self.config.allow_gallery_dl:
                return MediaInfo(
                    url=validated.url,
                    platform_info=info_cls,
                    title=f"{info_cls.display_name} Media",
                    options=[DownloadOption(key="best", label="Best Quality", kind="video")],
                    backend="gallery-dl",
                )
            raise

        if raw_info is None:
            raise UnsupportedMediaError("Unable to retrieve media details from this link.")

        if raw_info.get("entries"):
            entries = [e for e in raw_info["entries"] if isinstance(e, dict)]
            if not entries:
                raise UnsupportedMediaError("No downloadable items found in this link.")
            raw_info = entries[0]

        available_heights, options, is_audio_only = extract_available_options(raw_info, info_cls)
        if not options:
            if info_cls.supports_gallery_dl and self.config.allow_gallery_dl:
                return MediaInfo(
                    url=validated.url,
                    platform_info=info_cls,
                    title=str(raw_info.get("title") or f"{info_cls.display_name} Media"),
                    thumbnail_url=raw_info.get("thumbnail"),
                    uploader=raw_info.get("uploader") or raw_info.get("channel"),
                    options=[DownloadOption(key="best", label="Best Quality", kind="video")],
                    backend="gallery-dl",
                )
            raise UnsupportedMediaError("No compatible video or audio streams were found.")

        title = str(raw_info.get("title") or "Untitled Media").strip()
        duration = raw_info.get("duration")
        thumb = raw_info.get("thumbnail")
        uploader = raw_info.get("uploader") or raw_info.get("channel") or raw_info.get("creator")

        return MediaInfo(
            url=validated.url,
            platform_info=info_cls,
            title=title,
            duration=float(duration) if isinstance(duration, (int, float)) else None,
            thumbnail_url=str(thumb) if isinstance(thumb, str) and thumb.startswith("http") else None,
            uploader=str(uploader) if uploader else None,
            is_audio_only=is_audio_only,
            available_heights=available_heights,
            options=options,
            backend="yt-dlp",
        )

    def _extract_ytdlp_sync(self, url: str) -> dict[str, Any] | None:
        opts = self._base_ytdlp_opts()
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                return ydl.extract_info(url, download=False)
            except YtDlpDownloadError as exc:
                raise _classify_ytdlp_error(exc) from exc

    async def _extract_direct_media_info(self, url: str, platform_info: PlatformInfo) -> MediaInfo:
        """Probe a direct media link with SSRF-checked redirects and Content-Length inspection."""
        final_url, headers = await self._probe_direct_url(url)
        content_length_raw = headers.get("content-length")
        size_bytes = int(content_length_raw) if content_length_raw and content_length_raw.isdigit() else None
        content_type = (headers.get("content-type") or "").split(";")[0].strip().lower()

        if content_type and not (
            content_type.startswith(("video/", "audio/"))
            or content_type == "application/octet-stream"
        ):
            raise UnsupportedMediaError(
                f"Direct URL returned '{content_type}' instead of a video or audio file."
            )

        if size_bytes is not None and size_bytes > self.config.max_file_size_bytes:
            raise FileTooLargeError(
                f"This file is {format_bytes(size_bytes)}, which exceeds Telegram's "
                f"{self.config.max_file_size_mb} MB upload limit.",
                file_size=size_bytes,
                max_size=self.config.max_file_size_bytes,
            )

        path_name = Path(urlparse(final_url).path).name or "direct_media"
        ext = Path(path_name).suffix.lower()
        is_audio = ext in DIRECT_AUDIO_EXTENSIONS or content_type.startswith("audio/")
        title = sanitize_filename(Path(path_name).stem, fallback="Direct Media")

        options: list[DownloadOption] = []
        if is_audio:
            options.append(
                DownloadOption(
                    key="best_audio",
                    label="Best Audio",
                    kind="audio",
                    estimated_bytes=size_bytes,
                )
            )
            if is_ffmpeg_available():
                options.append(DownloadOption(key="mp3", label="MP3", kind="audio"))
                options.append(DownloadOption(key="m4a", label="M4A", kind="audio"))
        else:
            options.append(
                DownloadOption(
                    key="best",
                    label="Best Quality",
                    kind="video",
                    estimated_bytes=size_bytes,
                )
            )
            if is_ffmpeg_available():
                options.append(DownloadOption(key="mp3", label="MP3", kind="audio"))
                options.append(DownloadOption(key="m4a", label="M4A", kind="audio"))

        return MediaInfo(
            url=final_url,
            platform_info=platform_info,
            title=title,
            is_audio_only=is_audio,
            options=options,
            backend="direct",
        )

    async def _probe_direct_url(self, url: str) -> tuple[str, httpx.Headers]:
        """Follow redirects manually while running SSRF DNS checks on every hop."""
        current_url = url
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=10.0),
            follow_redirects=False,
            headers={"User-Agent": "SukunaDownloader/1.0"},
        ) as client:
            for _ in range(MAX_DIRECT_REDIRECTS + 1):
                await validate_url_async(current_url, check_dns=True)
                try:
                    resp = await client.head(current_url)
                    if resp.status_code == 405:
                        async with client.stream("GET", current_url) as get_resp:
                            resp_headers = get_resp.headers
                            status = get_resp.status_code
                            location = get_resp.headers.get("location")
                    else:
                        resp_headers = resp.headers
                        status = resp.status_code
                        location = resp.headers.get("location")
                except httpx.RequestError as exc:
                    raise NetworkDownloadError("Could not reach the direct media URL.") from exc

                if status in {301, 302, 303, 307, 308} and location:
                    current_url = urljoin(current_url, location)
                    continue

                if status >= 400:
                    if status in {401, 403}:
                        raise RestrictedMediaError("Access to this direct media link was denied.")
                    if status == 404:
                        raise UnsupportedMediaError("The direct media file was not found (404).")
                    if status >= 500 or status == 429:
                        raise NetworkDownloadError(f"Remote server returned HTTP {status}.")
                    raise DownloaderError(f"Remote server returned HTTP {status}.")

                return current_url, resp_headers

        raise NetworkDownloadError("Too many redirects while resolving direct media link.")

    async def get_user_active_count(self, user_id: int) -> int:
        async with self._jobs_lock:
            return len(self._jobs_by_user.get(user_id, {}))

    async def cancel_job(self, user_id: int, job_id: str) -> bool:
        """Cancel a specific download job owned by user_id."""
        async with self._jobs_lock:
            job = self._jobs_by_user.get(user_id, {}).get(job_id)
            if job is None:
                return False
            job.cancel_event.set()
            if job.task is not None and job.status == "queued":
                job.task.cancel()
            return True

    async def cancel_user_jobs(self, user_id: int) -> int:
        """Cancel all queued and active jobs for a user; returns count cancelled."""
        async with self._jobs_lock:
            jobs = list(self._jobs_by_user.get(user_id, {}).values())
            for job in jobs:
                job.cancel_event.set()
                if job.task is not None and job.status == "queued":
                    job.task.cancel()
            return len(jobs)

    async def download_media(
        self,
        *,
        user_id: int,
        media_info: MediaInfo,
        option_key: OptionKey,
        on_progress: ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> DownloadResult:
        """Queue and execute a download with per-user queue, concurrency cap, retries, and cleanup."""
        assigned_job_id = job_id or uuid.uuid4().hex[:12]
        cancel_event = asyncio.Event()
        current_task = asyncio.current_task()
        job = ActiveJob(
            job_id=assigned_job_id,
            user_id=user_id,
            url=media_info.url,
            cancel_event=cancel_event,
            task=current_task,
            status="queued",
        )

        async with self._jobs_lock:
            pending = self._user_queue_counts[user_id]
            if pending >= self.config.max_queue_per_user:
                raise QueueLimitError(
                    f"You already have {pending} downloads active or queued. "
                    "Wait for one to finish or use /cancel."
                )
            self._user_queue_counts[user_id] += 1
            self._jobs_by_user[user_id][assigned_job_id] = job

        loop = asyncio.get_running_loop()
        reporter = ProgressReporter(
            loop=loop,
            cancel_event=cancel_event,
            on_update=on_progress,
            title=media_info.title,
        )
        job_dir: Path | None = None

        try:
            if pending > 0:
                reporter.emit_stage(f"Queued (position {pending + 1})...", force=True)

            async with self._user_locks[user_id]:
                reporter.check_cancelled()
                reporter.emit_stage("Waiting for available download slot...", force=True)

                async with self._global_semaphore:
                    reporter.check_cancelled()
                    async with self._jobs_lock:
                        job.status = "running"

                    job_dir = safe_job_dir(self.config.download_dir, user_id, assigned_job_id)
                    result = await self._run_with_retries(
                        media_info=media_info,
                        option_key=option_key,
                        job_dir=job_dir,
                        reporter=reporter,
                    )
                    return result

        except asyncio.CancelledError as exc:
            cleanup_path(job_dir)
            raise DownloadCancelledError("Download cancelled by user.") from exc
        except Exception:
            cleanup_path(job_dir)
            raise
        finally:
            async with self._jobs_lock:
                self._user_queue_counts[user_id] = max(0, self._user_queue_counts[user_id] - 1)
                self._jobs_by_user[user_id].pop(assigned_job_id, None)
                if not self._jobs_by_user[user_id]:
                    self._jobs_by_user.pop(user_id, None)

    @staticmethod
    def _clear_dir_contents(directory: Path) -> None:
        for child in directory.iterdir():
            cleanup_path(child)

    @staticmethod
    def _safe_target_file(job_dir: Path, filename: str) -> Path:
        base = job_dir.resolve()
        candidate = (base / filename).resolve()
        if not candidate.is_relative_to(base):
            raise DownloaderError("Unsafe target path.")
        return candidate

    async def _run_with_retries(
        self,
        *,
        media_info: MediaInfo,
        option_key: OptionKey,
        job_dir: Path,
        reporter: ProgressReporter,
    ) -> DownloadResult:
        last_error: Exception | None = None
        for attempt in range(1, self.config.retry_attempts + 1):
            reporter.check_cancelled()
            # Clean partial files from failed retry attempts before retrying.
            await asyncio.to_thread(self._clear_dir_contents, job_dir)

            try:
                return await asyncio.wait_for(
                    self._execute_single_attempt(
                        media_info=media_info,
                        option_key=option_key,
                        job_dir=job_dir,
                        reporter=reporter,
                    ),
                    timeout=self.config.download_timeout_seconds,
                )
            except TimeoutError as exc:
                raise DownloadTimeoutError(
                    f"Download timed out after {self.config.download_timeout_seconds} seconds."
                ) from exc
            except DownloadCancelledError:
                raise
            except NetworkDownloadError as exc:
                last_error = exc
                if attempt >= self.config.retry_attempts:
                    raise
                delay = self.config.retry_base_delay * (2 ** (attempt - 1))
                logger.warning(
                    "Transient download error on attempt %d/%d; retrying in %.1fs",
                    attempt,
                    self.config.retry_attempts,
                    delay,
                )
                reporter.emit_stage(
                    f"Temporary network error. Retrying ({attempt}/{self.config.retry_attempts - 1})...",
                    force=True,
                )
                await asyncio.sleep(delay)

        raise last_error or NetworkDownloadError("Download failed after retries.")

    async def _execute_single_attempt(
        self,
        *,
        media_info: MediaInfo,
        option_key: OptionKey,
        job_dir: Path,
        reporter: ProgressReporter,
    ) -> DownloadResult:
        if media_info.backend == "direct":
            return await self._download_direct(
                media_info=media_info,
                option_key=option_key,
                job_dir=job_dir,
                reporter=reporter,
            )

        if media_info.backend == "gallery-dl":
            return await self._download_gallery_dl(
                media_info=media_info,
                job_dir=job_dir,
                reporter=reporter,
            )

        reporter.emit_stage("Starting download...", force=True)
        try:
            downloaded_path = await asyncio.to_thread(
                self._download_ytdlp_sync,
                media_info.url,
                option_key,
                job_dir,
                reporter,
            )
        except UnsupportedMediaError:
            if media_info.platform_info.supports_gallery_dl and self.config.allow_gallery_dl:
                return await self._download_gallery_dl(
                    media_info=media_info,
                    job_dir=job_dir,
                    reporter=reporter,
                )
            raise

        return self._finalize_downloaded_file(
            file_path=downloaded_path,
            job_dir=job_dir,
            media_info=media_info,
            option_key=option_key,
        )

    def _download_ytdlp_sync(
        self,
        url: str,
        option_key: OptionKey,
        job_dir: Path,
        reporter: ProgressReporter,
    ) -> Path:
        reporter.check_cancelled()
        is_audio = option_key in {"mp3", "m4a", "best_audio"}
        opts = self._base_ytdlp_opts()
        opts.update(
            {
                "format": build_ytdlp_format_selector(option_key),
                "outtmpl": str(job_dir / "%(title).80B [%(id).20s].%(ext)s"),
                "progress_hooks": [reporter.ytdlp_hook],
                "max_filesize": self.config.max_file_size_bytes * 2 if is_audio else self.config.max_file_size_bytes + 5 * 1024 * 1024,
            }
        )

        if is_audio:
            if option_key in {"mp3", "m4a"}:
                if not is_ffmpeg_available():
                    raise DownloaderError(
                        "FFmpeg is required for MP3/M4A conversion but is not installed on the server."
                    )
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": option_key,
                        "preferredquality": "192",
                    }
                ]
        else:
            if is_ffmpeg_available():
                opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(url, download=True)
            except DownloadCancelledError:
                raise
            except YtDlpDownloadError as exc:
                if reporter.cancel_event.is_set():
                    raise DownloadCancelledError("Download cancelled by user.") from exc
                raise _classify_ytdlp_error(exc) from exc

        reporter.check_cancelled()
        return self._pick_output_file(job_dir, preferred_info=info, is_audio=is_audio)

    async def _download_direct(
        self,
        *,
        media_info: MediaInfo,
        option_key: OptionKey,
        job_dir: Path,
        reporter: ProgressReporter,
    ) -> DownloadResult:
        """Stream a direct HTTP/HTTPS media file with SSRF redirect validation and hard size cap."""
        current_url = media_info.url
        safe_stem = sanitize_filename(media_info.title, fallback="media")

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            headers={"User-Agent": "SukunaDownloader/1.0"},
        ) as client:
            for _ in range(MAX_DIRECT_REDIRECTS + 1):
                await validate_url_async(current_url, check_dns=True)
                try:
                    async with client.stream("GET", current_url) as resp:
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            location = resp.headers.get("location")
                            if location:
                                current_url = urljoin(current_url, location)
                                continue
                        if resp.status_code >= 400:
                            if resp.status_code in {401, 403}:
                                raise RestrictedMediaError("Direct URL access denied.")
                            if resp.status_code == 404:
                                raise UnsupportedMediaError("Direct media URL returned 404 Not Found.")
                            if resp.status_code >= 500 or resp.status_code == 429:
                                raise NetworkDownloadError(f"Server returned HTTP {resp.status_code}.")
                            raise DownloaderError(f"Download failed with HTTP {resp.status_code}.")

                        content_length_raw = resp.headers.get("content-length")
                        total_bytes = (
                            int(content_length_raw)
                            if content_length_raw and content_length_raw.isdigit()
                            else None
                        )
                        is_audio_conversion = option_key in {"mp3", "m4a"}
                        hard_cap = (
                            self.config.max_file_size_bytes * 2
                            if is_audio_conversion
                            else self.config.max_file_size_bytes
                        )
                        if total_bytes is not None and total_bytes > hard_cap:
                            raise FileTooLargeError(
                                f"File size ({format_bytes(total_bytes)}) exceeds the "
                                f"{self.config.max_file_size_mb} MB Telegram limit.",
                                file_size=total_bytes,
                                max_size=self.config.max_file_size_bytes,
                            )

                        ext = Path(urlparse(current_url).path).suffix.lower()
                        if not ext:
                            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                            ext = mimetypes.guess_extension(ctype) or ".mp4"
                        target_file = await asyncio.to_thread(
                            self._safe_target_file, job_dir, f"{safe_stem}{ext}"
                        )

                        downloaded = 0
                        started = time.monotonic()
                        handle = await asyncio.to_thread(target_file.open, "wb")
                        try:
                            async for chunk in resp.aiter_bytes(DIRECT_CHUNK_SIZE):
                                reporter.check_cancelled()
                                downloaded += len(chunk)
                                if downloaded > hard_cap:
                                    raise FileTooLargeError(
                                        f"File exceeds the {self.config.max_file_size_mb} MB Telegram limit.",
                                        file_size=downloaded,
                                        max_size=self.config.max_file_size_bytes,
                                    )
                                await asyncio.to_thread(handle.write, chunk)
                                elapsed = max(0.05, time.monotonic() - started)
                                reporter.emit_bytes(downloaded, total_bytes, downloaded / elapsed)
                        finally:
                            await asyncio.to_thread(handle.close)

                        if is_audio_conversion and target_file.suffix.lower() != f".{option_key}":
                            reporter.emit_stage(f"Converting audio to {option_key.upper()} with FFmpeg...")
                            target_file = await self._convert_audio_ffmpeg(
                                source_file=target_file,
                                target_ext=option_key,
                                job_dir=job_dir,
                                cancel_event=reporter.cancel_event,
                            )

                        return self._finalize_downloaded_file(
                            file_path=target_file,
                            job_dir=job_dir,
                            media_info=media_info,
                            option_key=option_key,
                        )
                except httpx.RequestError as exc:
                    raise NetworkDownloadError("Network error while downloading direct media.") from exc

        raise NetworkDownloadError("Too many redirects while downloading direct media.")

    async def _convert_audio_ffmpeg(
        self,
        *,
        source_file: Path,
        target_ext: str,
        job_dir: Path,
        cancel_event: asyncio.Event,
    ) -> Path:
        """Convert media to MP3 or M4A via FFmpeg using strict argument lists (no shell)."""
        if not is_ffmpeg_available():
            raise DownloaderError("FFmpeg is required for audio extraction but was not found.")

        output_file = await asyncio.to_thread(
            self._safe_target_file, job_dir, f"{source_file.stem}.{target_ext}"
        )

        codec_args = (
            ["-c:a", "libmp3lame", "-q:a", "2"]
            if target_ext == "mp3"
            else ["-c:a", "aac", "-b:a", "192k"]
        )
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(source_file),
            "-vn",
            *codec_args,
            str(output_file),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        while proc.returncode is None:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                raise DownloadCancelledError("Download cancelled by user.")
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except TimeoutError:
                continue

        if proc.returncode != 0 or not output_file.exists():
            raise DownloaderError("FFmpeg audio conversion failed.")

        cleanup_path(source_file)
        return output_file

    async def _download_gallery_dl(
        self,
        *,
        media_info: MediaInfo,
        job_dir: Path,
        reporter: ProgressReporter,
    ) -> DownloadResult:
        """Fallback downloader using gallery-dl for supported public media posts."""
        reporter.emit_stage(f"Fetching media via gallery-dl ({media_info.platform_info.display_name})...")
        cmd = [
            sys.executable,
            "-m",
            "gallery_dl",
            "--no-mtime",
            "--range",
            "1",
            "--directory",
            str(job_dir),
            "--",
            media_info.url,
        ]
        cookies_path = self.config.get_cookies_file()
        if cookies_path is not None:
            cmd[3:3] = ["--cookies", str(cookies_path)]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stderr_chunks: list[bytes] = []
        while proc.returncode is None:
            if reporter.cancel_event.is_set():
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                raise DownloadCancelledError("Download cancelled by user.")
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except TimeoutError:
                continue

        if proc.stderr is not None:
            stderr_chunks.append(await proc.stderr.read())
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="ignore")

        if proc.returncode != 0:
            lower = stderr_text.lower()
            if "401" in lower or "403" in lower or "login" in lower or "private" in lower:
                raise RestrictedMediaError(
                    "This post requires login or belongs to a private account."
                )
            raise UnsupportedMediaError("Could not extract downloadable public media from this link.")

        downloaded_file = self._pick_output_file(job_dir)
        return self._finalize_downloaded_file(
            file_path=downloaded_file,
            job_dir=job_dir,
            media_info=media_info,
            option_key="best",
        )

    def _pick_output_file(
        self,
        job_dir: Path,
        *,
        preferred_info: dict[str, Any] | None = None,
        is_audio: bool = False,
    ) -> Path:
        """Select the finalized output file inside job_dir, validating containment."""
        job_resolved = job_dir.resolve()
        if preferred_info:
            requested = preferred_info.get("requested_downloads")
            if isinstance(requested, list):
                for item in requested:
                    fp = item.get("filepath") if isinstance(item, dict) else None
                    if fp:
                        candidate = Path(fp).resolve()
                        if candidate.is_file() and candidate.is_relative_to(job_resolved):
                            return candidate

        files = [
            p
            for p in job_resolved.rglob("*")
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not files:
            raise DownloaderError("Download completed, but no output file was produced.")

        if is_audio:
            audio_files = [p for p in files if p.suffix.lower() in DIRECT_AUDIO_EXTENSIONS]
            if audio_files:
                files = audio_files

        files.sort(key=lambda p: p.stat().st_size, reverse=True)
        chosen = files[0].resolve()
        if not chosen.is_relative_to(job_resolved):
            raise DownloaderError("Invalid file path outside download sandbox.")
        return chosen

    def _finalize_downloaded_file(
        self,
        *,
        file_path: Path,
        job_dir: Path,
        media_info: MediaInfo,
        option_key: OptionKey,
    ) -> DownloadResult:
        if not file_path.exists() or not file_path.is_file():
            raise DownloaderError("Downloaded file is missing.")

        file_size = file_path.stat().st_size
        if file_size <= 0:
            raise DownloaderError("Downloaded file is empty.")

        if file_size > self.config.max_file_size_bytes:
            cleanup_path(file_path)
            raise FileTooLargeError(
                f"Downloaded file is {format_bytes(file_size)}, exceeding Telegram's "
                f"{self.config.max_file_size_mb} MB bot upload limit.\n"
                "Try selecting a lower quality (like 720p, 480p, or 360p) or MP3 audio.",
                file_size=file_size,
                max_size=self.config.max_file_size_bytes,
            )

        ext = file_path.suffix.lower()
        if option_key in {"mp3", "m4a", "best_audio"} or ext in DIRECT_AUDIO_EXTENSIONS:
            media_type: Literal["video", "audio", "document", "photo"] = "audio"
        elif ext in {".jpg", ".jpeg", ".png", ".webp"}:
            media_type = "photo"
        elif ext in {".mp4", ".m4v", ".mov"}:
            media_type = "video"
        else:
            media_type = "document"

        return DownloadResult(
            file_path=file_path,
            job_dir=job_dir,
            title=media_info.title,
            media_type=media_type,
            file_size=file_size,
            duration=round(media_info.duration) if media_info.duration else None,
            performer=media_info.uploader,
        )
