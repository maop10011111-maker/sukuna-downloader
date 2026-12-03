"""Download progress formatting, throttling, and cancellation signaling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from utils import format_bytes, format_duration

logger = logging.getLogger(__name__)


class DownloadCancelledError(Exception):
    """Raised immediately when a user cancels an active download."""


def render_progress_bar(percent: float, width: int = 12) -> str:
    """Render a clean Unicode progress bar."""
    clamped = max(0.0, min(100.0, percent))
    filled = round((clamped / 100.0) * width)
    return f"[{'█' * filled}{'░' * (width - filled)}] {clamped:5.1f}%"


def format_progress_text(
    *,
    stage: str,
    downloaded_bytes: int | None = None,
    total_bytes: int | None = None,
    speed_bps: float | None = None,
    eta_seconds: float | None = None,
    title: str | None = None,
) -> str:
    """Build a concise user-facing progress status message."""
    lines: list[str] = []
    if title:
        lines.append(f"Title: {title}")
    lines.append(stage)

    if total_bytes and total_bytes > 0 and downloaded_bytes is not None:
        pct = (downloaded_bytes / total_bytes) * 100.0
        lines.append(render_progress_bar(pct))
        size_line = f"{format_bytes(downloaded_bytes)} / {format_bytes(total_bytes)}"
        if speed_bps and speed_bps > 0:
            size_line += f" • {format_bytes(speed_bps)}/s"
        if eta_seconds is not None and eta_seconds >= 0:
            size_line += f" • ETA {format_duration(eta_seconds)}"
        lines.append(size_line)
    elif downloaded_bytes is not None and downloaded_bytes > 0:
        detail = f"Downloaded: {format_bytes(downloaded_bytes)}"
        if speed_bps and speed_bps > 0:
            detail += f" • {format_bytes(speed_bps)}/s"
        lines.append(detail)

    return "\n".join(lines)


ProgressCallback = Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class ProgressReporter:
    """Thread-safe bridge from worker threads (yt-dlp/httpx) to async Telegram UI updates."""

    loop: asyncio.AbstractEventLoop
    cancel_event: asyncio.Event
    on_update: ProgressCallback | None = None
    title: str | None = None
    min_interval_seconds: float = 1.8
    _last_sent_at: float = field(default=0.0, init=False)
    _last_text: str = field(default="", init=False)

    def check_cancelled(self) -> None:
        """Raise DownloadCancelledError if cancellation was requested."""
        if self.cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled by user.")

    def emit_stage(self, stage: str, *, force: bool = True) -> None:
        """Schedule a stage-only progress message update from any thread or coroutine."""
        text = format_progress_text(stage=stage, title=self.title)
        self._dispatch(text, force=force)

    def ytdlp_hook(self, status_dict: dict) -> None:
        """Synchronous yt-dlp progress hook executed in a worker thread."""
        self.check_cancelled()
        status = status_dict.get("status")
        if status == "downloading":
            downloaded = status_dict.get("downloaded_bytes")
            total = status_dict.get("total_bytes") or status_dict.get("total_bytes_estimate")
            speed = status_dict.get("speed")
            eta = status_dict.get("eta")
            text = format_progress_text(
                stage="Downloading media...",
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed_bps=speed,
                eta_seconds=eta,
                title=self.title,
            )
            self._dispatch(text, force=False)
        elif status == "finished":
            text = format_progress_text(
                stage="Processing media with FFmpeg...",
                title=self.title,
            )
            self._dispatch(text, force=True)

    def emit_bytes(
        self,
        downloaded_bytes: int,
        total_bytes: int | None,
        speed_bps: float | None = None,
    ) -> None:
        """Emit byte-level progress from direct HTTP streaming."""
        self.check_cancelled()
        text = format_progress_text(
            stage="Downloading direct media...",
            downloaded_bytes=downloaded_bytes,
            total_bytes=total_bytes,
            speed_bps=speed_bps,
            title=self.title,
        )
        self._dispatch(text, force=False)

    def _dispatch(self, text: str, *, force: bool) -> None:
        if self.on_update is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_sent_at) < self.min_interval_seconds:
            return
        if text == self._last_text and not force:
            return
        self._last_sent_at = now
        self._last_text = text

        async def _safe_call() -> None:
            try:
                await self.on_update(text)
            except Exception as exc:
                # Progress UI updates must never crash an active download.
                logger.debug("Ignoring progress update error: %s", exc)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self.loop:
            self.loop.create_task(_safe_call())
        elif self.loop.is_running():
            asyncio.run_coroutine_threadsafe(_safe_call(), self.loop)
