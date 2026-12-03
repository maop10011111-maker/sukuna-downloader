"""Sukuna Downloader (@sukunadownloder_bot) — Telegram Bot entry point and handlers."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from telegram import InlineKeyboardMarkup, InputFile, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BOT_NAME, BOT_USERNAME, BOT_VERSION, REPO_URL, Config, ConfigError
from downloader import (
    DownloaderError,
    DownloadManager,
    DownloadResult,
    DownloadTimeoutError,
    FileTooLargeError,
    MediaInfo,
    NetworkDownloadError,
    OptionKey,
    QueueLimitError,
    RestrictedMediaError,
    UnsupportedMediaError,
    is_ffmpeg_available,
)
from keyboards import (
    build_active_download_keyboard,
    build_quality_keyboard,
    build_settings_keyboard,
    build_welcome_keyboard,
)
from platform_detector import SUPPORTED_PLATFORMS_SUMMARY, detect_platform
from progress import DownloadCancelledError
from utils import (
    PreferencesStore,
    SlidingWindowRateLimiter,
    URLValidationError,
    cleanup_stale_downloads,
    extract_first_url,
    format_bytes,
    format_duration,
    setup_logging,
    validate_url_async,
)

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 900  # 15 minutes


@dataclass(slots=True)
class PendingSession:
    """Stores extracted MediaInfo between URL submission and button click."""

    token: str
    user_id: int
    chat_id: int
    media_info: MediaInfo
    has_photo: bool = False
    created_at: float = field(default_factory=time.monotonic)
    consumed: bool = False


class BotState:
    """Shared runtime state attached to application.bot_data."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.downloader = DownloadManager(config)
        self.rate_limiter = SlidingWindowRateLimiter(
            max_requests=config.rate_limit_requests,
            window_seconds=config.rate_limit_window_seconds,
        )
        self.preferences = PreferencesStore()
        self.sessions: dict[str, PendingSession] = {}
        self.background_tasks: set[asyncio.Task[None]] = set()

    def prune_sessions(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, sess in self.sessions.items()
            if (now - sess.created_at) > SESSION_TTL_SECONDS
        ]
        for key in expired:
            self.sessions.pop(key, None)

    def create_session(self, user_id: int, chat_id: int, media_info: MediaInfo) -> PendingSession:
        self.prune_sessions()
        token = secrets.token_urlsafe(8)
        session = PendingSession(
            token=token,
            user_id=user_id,
            chat_id=chat_id,
            media_info=media_info,
        )
        self.sessions[token] = session
        return session


def _get_state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.application.bot_data["state"]


def _welcome_text() -> str:
    return (
        "<b>SUKUNA DOWNLOADER</b>\n\n"
        "Welcome! Send me a supported public media link and choose your preferred quality or audio format.\n\n"
        "<b>Quick tips:</b>\n"
        "• Paste any public YouTube, Shorts, Instagram, Pinterest, TikTok, Facebook, X/Twitter, Reddit, or direct MP4/MP3 URL.\n"
        "• Use /settings to configure default quality and delivery mode.\n"
        "• Use /cancel anytime to stop an active download."
    )


def _help_text(config: Config) -> str:
    return (
        "<b>How to Use Sukuna Downloader</b>\n\n"
        "1. Copy a public media link.\n"
        "2. Paste and send it in this chat.\n"
        "3. Pick a video quality or audio format from the buttons.\n"
        "4. Wait for the download and upload to complete.\n\n"
        "<b>Commands:</b>\n"
        "/start — Welcome screen\n"
        "/help — Usage guide\n"
        "/settings — Default quality &amp; format preferences\n"
        "/cancel — Cancel your current or queued download\n"
        "/about — Bot details &amp; limits\n\n"
        f"<b>Upload Limit:</b> Standard Telegram bots support files up to {config.max_file_size_mb} MB.\n"
        "<b>Note:</b> Private accounts, paywalled content, and DRM-protected platforms are not supported."
    )


def _about_text(config: Config) -> str:
    ffmpeg_status = "Available" if is_ffmpeg_available() else "Unavailable"
    return (
        f"<b>{html.escape(BOT_NAME)}</b> ({html.escape(BOT_USERNAME)})\n"
        f"Version: <code>{BOT_VERSION}</code>\n\n"
        "<b>Powered by:</b>\n"
        "• python-telegram-bot (async)\n"
        "• yt-dlp &amp; gallery-dl\n"
        f"• FFmpeg ({ffmpeg_status})\n\n"
        f"<b>Max file size:</b> {config.max_file_size_mb} MB\n"
        f"<b>Source:</b> {html.escape(REPO_URL)}\n\n"
        "Built for public, non-DRM media downloads with automatic temporary file cleanup."
    )


def _media_card_text(info: MediaInfo) -> str:
    safe_title = html.escape(info.title[:180] + ("…" if len(info.title) > 180 else ""))
    lines = [
        f"<b>Title:</b> {safe_title}",
        f"<b>Platform:</b> {html.escape(info.platform_info.display_name)}",
        f"<b>Duration:</b> {format_duration(info.duration)}",
    ]
    if info.uploader:
        lines.append(f"<b>Creator:</b> {html.escape(info.uploader[:80])}")
    if info.platform_info.reason:
        lines.append(f"\n<i>{html.escape(info.platform_info.reason)}</i>")
    lines.append("\nSelect a download option below:")
    return "\n".join(lines)


async def _safe_edit_status(
    message: Message,
    text: str,
    *,
    is_photo: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> None:
    """Safely update either a text message or a photo caption without raising UI errors."""
    try:
        if is_photo:
            await message.edit_caption(
                caption=text[:1024],
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
        else:
            await message.edit_text(
                text=text[:4096],
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        logger.debug("Ignoring Telegram BadRequest during status edit: %s", exc)
    except RetryAfter as exc:
        logger.warning("Telegram flood control hit; skipping update for %.1fs", exc.retry_after)
    except TelegramError as exc:
        logger.debug("Telegram error during status edit: %s", exc)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    await update.effective_message.reply_text(
        _welcome_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=build_welcome_keyboard(),
        disable_web_page_preview=True,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    state = _get_state(context)
    await update.effective_message.reply_text(
        _help_text(state.config),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    state = _get_state(context)
    await update.effective_message.reply_text(
        _about_text(state.config),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None or update.effective_user is None:
        return
    state = _get_state(context)
    prefs = state.preferences.get(update.effective_user.id)
    await update.effective_message.reply_text(
        "<b>Download Settings</b>\n\n"
        "Choose your default video quality, audio format, and Telegram delivery mode:",
        parse_mode=ParseMode.HTML,
        reply_markup=build_settings_keyboard(prefs),
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None or update.effective_user is None:
        return
    state = _get_state(context)
    user_id = update.effective_user.id
    cancelled = await state.downloader.cancel_user_jobs(user_id)

    removed_sessions = 0
    for key in [k for k, s in state.sessions.items() if s.user_id == user_id]:
        state.sessions.pop(key, None)
        removed_sessions += 1

    if cancelled > 0:
        await update.effective_message.reply_text(
            f"Cancellation requested for {cancelled} active/queued download(s). Temporary files will be cleaned up."
        )
    elif removed_sessions > 0:
        await update.effective_message.reply_text("Cleared your pending media selection.")
    else:
        await update.effective_message.reply_text("You have no active or queued downloads.")


async def handle_url_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or not message.text:
        return

    raw_text = message.text.strip()
    extracted = extract_first_url(raw_text)
    if not extracted:
        await message.reply_text(
            "Invalid link. Please send a valid public http:// or https:// media URL.\n"
            "Use /help to see supported platforms."
        )
        return

    state = _get_state(context)
    allowed, retry_after = await state.rate_limiter.check(user.id)
    if not allowed:
        await message.reply_text(
            f"Too many requests. Please wait {int(retry_after) + 1} seconds before sending another link."
        )
        return

    try:
        validated = await validate_url_async(extracted, check_dns=True)
    except URLValidationError as exc:
        await message.reply_text(f"Invalid link: {exc}")
        return

    platform_info = detect_platform(validated.url)
    if not platform_info.is_supported:
        await message.reply_text(
            f"Unsupported website\n\n{platform_info.reason or 'This platform is not supported.'}"
        )
        return

    status_msg = await message.reply_text(
        f"Detected platform: {platform_info.display_name}\nFetching media details..."
    )

    try:
        media_info = await state.downloader.extract_media_info(validated.url, platform_info)
    except RestrictedMediaError as exc:
        await _safe_edit_status(status_msg, f"Restricted content: {exc}")
        return
    except UnsupportedMediaError as exc:
        await _safe_edit_status(status_msg, f"Unsupported or unavailable media: {exc}")
        return
    except FileTooLargeError as exc:
        await _safe_edit_status(status_msg, f"File too large: {exc}")
        return
    except DownloadTimeoutError as exc:
        await _safe_edit_status(status_msg, f"Request timed out: {exc}")
        return
    except NetworkDownloadError as exc:
        await _safe_edit_status(status_msg, f"Network error: {exc}")
        return
    except DownloaderError as exc:
        await _safe_edit_status(status_msg, f"Download error: {exc}")
        return

    prefs = state.preferences.get(user.id)
    available_keys = {opt.key for opt in media_info.options}

    # If user configured a fixed default quality in /settings and it is available, start immediately.
    if prefs.default_quality != "ask" and prefs.default_quality in available_keys:
        await _execute_download_flow(
            status_message=status_msg,
            is_photo=False,
            user_id=user.id,
            chat_id=message.chat_id,
            media_info=media_info,
            option_key=prefs.default_quality,
            state=state,
            reply_to_message=message,
        )
        return

    session = state.create_session(user.id, message.chat_id, media_info)
    caption_html = _media_card_text(media_info)
    keyboard = build_quality_keyboard(session.token, media_info)

    # Try showing thumbnail cleanly; fall back to text message if thumbnail cannot be sent.
    if media_info.thumbnail_url:
        try:
            await validate_url_async(media_info.thumbnail_url, check_dns=True)
            photo_msg = await message.reply_photo(
                photo=media_info.thumbnail_url,
                caption=caption_html[:1024],
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            session.has_photo = True
            with contextlib.suppress(TelegramError):
                await status_msg.delete()
            logger.debug("Presented thumbnail media card %s", photo_msg.message_id)
            return
        except (URLValidationError, TelegramError) as exc:
            logger.debug("Thumbnail display skipped, falling back to text card: %s", exc)

    await _safe_edit_status(
        status_msg,
        caption_html,
        is_photo=False,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None or not query.data:
        return

    state = _get_state(context)
    data = query.data

    if data.startswith("nav:"):
        await query.answer()
        action = data.split(":", 1)[1]
        if action == "help":
            await query.edit_message_text(
                _help_text(state.config),
                parse_mode=ParseMode.HTML,
                reply_markup=build_welcome_keyboard(),
                disable_web_page_preview=True,
            )
        elif action == "about":
            await query.edit_message_text(
                _about_text(state.config),
                parse_mode=ParseMode.HTML,
                reply_markup=build_welcome_keyboard(),
                disable_web_page_preview=True,
            )
        elif action == "platforms":
            await query.edit_message_text(
                f"<b>Supported Platforms</b>\n\n{html.escape(SUPPORTED_PLATFORMS_SUMMARY)}",
                parse_mode=ParseMode.HTML,
                reply_markup=build_welcome_keyboard(),
            )
        elif action == "settings":
            prefs = state.preferences.get(user.id)
            await query.edit_message_text(
                "<b>Download Settings</b>\n\n"
                "Choose your default video quality, audio format, and Telegram delivery mode:",
                parse_mode=ParseMode.HTML,
                reply_markup=build_settings_keyboard(prefs),
            )
        elif action == "close":
            with contextlib.suppress(TelegramError):
                await query.delete_message()
        return

    if data.startswith("set:"):
        await query.answer("Settings updated")
        _, kind, value = data.split(":", 2)
        if kind == "q" and value in {"ask", "best", "1080", "720", "480", "360"}:
            prefs = state.preferences.set_quality(user.id, value)  # type: ignore[arg-type]
        elif kind == "a" and value in {"mp3", "m4a", "best_audio"}:
            prefs = state.preferences.set_audio(user.id, value)  # type: ignore[arg-type]
        elif kind == "doc":
            prefs = state.preferences.toggle_send_as_document(user.id)
        else:
            prefs = state.preferences.get(user.id)

        await query.edit_message_reply_markup(reply_markup=build_settings_keyboard(prefs))
        return

    if data.startswith("cancel_session:"):
        token = data.split(":", 1)[1]
        session = state.sessions.get(token)
        if session and session.user_id != user.id:
            await query.answer("Only the user who sent this link can cancel it.", show_alert=True)
            return
        state.sessions.pop(token, None)
        await query.answer("Cancelled")
        if query.message:
            await _safe_edit_status(
                query.message,
                "Selection cancelled.",
                is_photo=bool(session and session.has_photo),
                reply_markup=None,
            )
        return

    if data.startswith("cancel_job:"):
        job_id = data.split(":", 1)[1]
        ok = await state.downloader.cancel_job(user.id, job_id)
        if ok:
            await query.answer("Cancelling download...")
        else:
            await query.answer("This download has already finished or been cancelled.")
        return

    if data.startswith("dl:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            await query.answer("Invalid selection.", show_alert=True)
            return
        _, token, option_key = parts
        state.prune_sessions()
        session = state.sessions.get(token)
        if session is None:
            await query.answer("This selection expired. Please send the link again.", show_alert=True)
            return
        if session.user_id != user.id:
            await query.answer("Only the user who requested this link can start it.", show_alert=True)
            return
        if session.consumed:
            await query.answer("Download already started for this selection.")
            return
        if option_key not in {opt.key for opt in session.media_info.options}:
            await query.answer("That option is not available for this media.", show_alert=True)
            return

        session.consumed = True
        state.sessions.pop(token, None)
        await query.answer("Starting download...")

        if query.message is None:
            return

        # Run download flow asynchronously so concurrent updates/cancels remain responsive.
        task = asyncio.create_task(
            _execute_download_flow(
                status_message=query.message,
                is_photo=session.has_photo,
                user_id=user.id,
                chat_id=session.chat_id,
                media_info=session.media_info,
                option_key=option_key,  # type: ignore[arg-type]
                state=state,
                reply_to_message=query.message,
            )
        )
        state.background_tasks.add(task)
        task.add_done_callback(state.background_tasks.discard)


async def _execute_download_flow(
    *,
    status_message: Message,
    is_photo: bool,
    user_id: int,
    chat_id: int,
    media_info: MediaInfo,
    option_key: OptionKey,
    state: BotState,
    reply_to_message: Message,
) -> None:
    job_id = uuid.uuid4().hex[:12]
    cancel_markup = build_active_download_keyboard(job_id)

    async def on_progress(text: str) -> None:
        await _safe_edit_status(
            status_message,
            text,
            is_photo=is_photo,
            reply_markup=cancel_markup,
        )

    await on_progress(f"Title: {media_info.title}\nPreparing download...")

    result: DownloadResult | None = None
    try:
        result = await state.downloader.download_media(
            user_id=user_id,
            media_info=media_info,
            option_key=option_key,
            on_progress=on_progress,
            job_id=job_id,
        )

        await _safe_edit_status(
            status_message,
            f"Title: {media_info.title}\nUploading to Telegram ({format_bytes(result.file_size)})...",
            is_photo=is_photo,
            reply_markup=None,
        )

        prefs = state.preferences.get(user_id)
        await _upload_result_to_telegram(
            reply_to_message=reply_to_message,
            result=result,
            send_as_document=prefs.send_as_document,
            platform_name=media_info.platform_info.display_name,
        )

        try:
            await status_message.delete()
        except TelegramError:
            await _safe_edit_status(
                status_message,
                f"Done: {media_info.title}",
                is_photo=is_photo,
                reply_markup=None,
            )

    except DownloadCancelledError:
        await _safe_edit_status(
            status_message,
            "Download cancelled. Temporary files have been removed.",
            is_photo=is_photo,
            reply_markup=None,
        )
    except QueueLimitError as exc:
        await _safe_edit_status(
            status_message,
            f"Queue limit reached: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except FileTooLargeError as exc:
        await _safe_edit_status(
            status_message,
            f"File too large: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except RestrictedMediaError as exc:
        await _safe_edit_status(
            status_message,
            f"Restricted media: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except UnsupportedMediaError as exc:
        await _safe_edit_status(
            status_message,
            f"Unsupported media: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except DownloadTimeoutError as exc:
        await _safe_edit_status(
            status_message,
            f"Timeout: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except NetworkDownloadError as exc:
        await _safe_edit_status(
            status_message,
            f"Network error: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except (TimedOut, NetworkError) as exc:
        logger.warning("Telegram upload network/timeout error for chat %s: %s", chat_id, exc)
        await _safe_edit_status(
            status_message,
            "Telegram upload failed due to a network timeout. Please try again or pick a smaller quality.",
            is_photo=is_photo,
            reply_markup=None,
        )
    except TelegramError as exc:
        logger.error("Telegram upload failed for chat %s: %s", chat_id, exc)
        await _safe_edit_status(
            status_message,
            "Telegram upload failed. The file may exceed Telegram's bot limits or format constraints.",
            is_photo=is_photo,
            reply_markup=None,
        )
    except DownloaderError as exc:
        await _safe_edit_status(
            status_message,
            f"Download failed: {exc}",
            is_photo=is_photo,
            reply_markup=None,
        )
    except Exception:
        logger.exception("Unexpected error during download flow for chat %s", chat_id)
        await _safe_edit_status(
            status_message,
            "An unexpected error occurred while processing your download.",
            is_photo=is_photo,
            reply_markup=None,
        )
    finally:
        if result is not None:
            result.cleanup()


async def _upload_result_to_telegram(
    *,
    reply_to_message: Message,
    result: DownloadResult,
    send_as_document: bool,
    platform_name: str,
) -> None:
    """Send downloaded media file to Telegram using the appropriate media method."""
    caption = f"{result.title[:180]}\nPlatform: {platform_name}\nVia {BOT_USERNAME}"
    chat = reply_to_message.chat
    payload = await asyncio.to_thread(result.file_path.read_bytes)
    media_input = InputFile(payload, filename=result.file_path.name)

    if result.media_type == "audio":
        await chat.send_action(ChatAction.UPLOAD_VOICE)
        await reply_to_message.reply_audio(
            audio=media_input,
            title=result.title[:100],
            performer=result.performer[:80] if result.performer else None,
            duration=result.duration,
            caption=caption[:1024],
            read_timeout=120,
            write_timeout=120,
        )
        return

    if result.media_type == "photo" and not send_as_document:
        await chat.send_action(ChatAction.UPLOAD_PHOTO)
        await reply_to_message.reply_photo(
            photo=media_input,
            caption=caption[:1024],
            read_timeout=120,
            write_timeout=120,
        )
        return

    if result.media_type == "video" and not send_as_document:
        await chat.send_action(ChatAction.UPLOAD_VIDEO)
        await reply_to_message.reply_video(
            video=media_input,
            duration=result.duration,
            supports_streaming=True,
            caption=caption[:1024],
            read_timeout=120,
            write_timeout=120,
        )
        return

    await chat.send_action(ChatAction.UPLOAD_DOCUMENT)
    await reply_to_message.reply_document(
        document=media_input,
        caption=caption[:1024],
        read_timeout=120,
        write_timeout=120,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global Telegram error handler that logs failures safely without crashing polling."""
    logger.error("Unhandled Telegram update error: %s", context.error, exc_info=context.error)


async def _start_health_server_if_configured(application: Application) -> None:
    """Start a minimal HTTP /health endpoint when PORT is provided by PaaS hosts."""
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw:
        return
    try:
        port = int(port_raw)
    except ValueError:
        logger.warning("Ignoring invalid PORT value for health server.")
        return

    async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            body = b'{"status":"ok","bot":"sukuna-downloader"}'
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(response)
            await writer.drain()
        except (OSError, TimeoutError) as exc:
            logger.debug("Health check client read/write closed: %s", exc)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_server(_handle_client, host="0.0.0.0", port=port)
    application.bot_data["health_server"] = server
    logger.info("Health check HTTP server listening on 0.0.0.0:%d", port)


async def _post_init(application: Application) -> None:
    state: BotState = application.bot_data["state"]
    removed = cleanup_stale_downloads(state.config.download_dir, max_age_seconds=0)
    if removed:
        logger.info("Cleaned up %d leftover download folder(s) on startup.", removed)
    await _start_health_server_if_configured(application)
    logger.info("%s (%s) initialized successfully.", BOT_NAME, BOT_USERNAME)


async def _post_shutdown(application: Application) -> None:
    server = application.bot_data.get("health_server")
    if server is not None:
        server.close()
        try:
            await server.wait_closed()
        except OSError as exc:
            logger.debug("Health server shutdown notice: %s", exc)
    state: BotState = application.bot_data["state"]
    cleanup_stale_downloads(state.config.download_dir, max_age_seconds=0)
    state.config.cleanup_cookies_file()
    logger.info("%s shut down cleanly.", BOT_NAME)


def build_application(config: Config) -> Application[Any, Any, Any, Any, Any, Any]:
    """Build and wire the python-telegram-bot Application without starting network I/O."""
    builder = (
        ApplicationBuilder()
        .token(config.bot_token)
        .concurrent_updates(True)
        .connect_timeout(20.0)
        .read_timeout(60.0)
        .write_timeout(120.0)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
    )
    if config.telegram_api_base_url:
        builder = builder.base_url(f"{config.telegram_api_base_url}/bot")

    application = builder.build()
    application.bot_data["state"] = BotState(config)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("about", about_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url_message))
    application.add_error_handler(error_handler)

    return application


def main() -> int:
    """Load configuration, initialize logging, and start Telegram polling."""
    try:
        config = Config.from_env(require_token=True)
    except ConfigError as exc:
        setup_logging("INFO")
        logger.error("Configuration error: %s", exc)
        return 1

    secrets_to_mask = (config.bot_token, config.ytdlp_cookies_content or "")
    setup_logging(config.log_level, secrets=secrets_to_mask)

    logger.info("Starting %s (%s)...", BOT_NAME, BOT_USERNAME)
    if not is_ffmpeg_available():
        logger.warning(
            "FFmpeg was not found on PATH. Video/audio merging and MP3/M4A extraction will be unavailable."
        )

    application = build_application(config)
    application.run_polling(drop_pending_updates=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
