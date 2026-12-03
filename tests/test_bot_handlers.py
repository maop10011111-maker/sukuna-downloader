"""Tests for Telegram bot startup, handlers, UI callbacks, and Telegram connection behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram import Bot, User
from telegram.error import InvalidToken

import bot
from config import Config
from downloader import DownloadOption, DownloadResult, MediaInfo
from platform_detector import detect_platform


def _make_update(text: str | None = None, user_id: int = 777, chat_id: int = 777):
    message = MagicMock()
    message.text = text
    message.chat_id = chat_id
    message.message_id = 10
    message.chat = MagicMock()
    message.chat.send_action = AsyncMock()
    message.reply_text = AsyncMock()
    message.reply_photo = AsyncMock()
    message.reply_video = AsyncMock()
    message.reply_audio = AsyncMock()
    message.reply_document = AsyncMock()
    message.edit_text = AsyncMock()
    message.edit_caption = AsyncMock()
    message.delete = AsyncMock()

    user = SimpleNamespace(id=user_id, username="tester")
    return SimpleNamespace(effective_message=message, effective_user=user, callback_query=None)


def test_main_exits_nonzero_when_bot_token_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    orig_from_env = Config.from_env
    monkeypatch.setattr(
        bot.Config,
        "from_env",
        classmethod(lambda cls, **kw: orig_from_env(require_token=True, load_env_file=False)),
    )
    assert bot.main() == 1


def test_build_application_wires_all_handlers(tmp_path: Path) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)
    assert "state" in app.bot_data
    # Group 0 holds CommandHandlers, CallbackQueryHandler, MessageHandler
    assert len(app.handlers[0]) == 7
    assert len(app.error_handlers) == 1


@pytest.mark.asyncio
async def test_telegram_connection_get_me_offline_and_invalid_token_handling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)
    assert app.bot.token == cfg.bot_token

    # Verify mocked Telegram get_me connection returns expected bot identity
    monkeypatch.setattr(
        type(app.bot),
        "get_me",
        AsyncMock(return_value=User(id=123456789, first_name="Sukuna Downloader", is_bot=True, username="sukunadownloder_bot")),
    )
    me = await app.bot.get_me()
    assert me.username == "sukunadownloder_bot"

    # Verify InvalidToken is raised cleanly when initializing a Bot with an empty/bad token
    with pytest.raises(InvalidToken):
        await Bot(token="").initialize()


@pytest.mark.asyncio
async def test_health_server_responds_200(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)

    # Pick an ephemeral free port by binding temporarily then checking health server on a high port
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    monkeypatch.setenv("PORT", str(port))
    await bot._post_init(app)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"http://127.0.0.1:{port}/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
    finally:
        await bot._post_shutdown(app)


@pytest.mark.asyncio
async def test_command_handlers_respond_cleanly(tmp_path: Path) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)
    context = SimpleNamespace(application=app)

    for handler_fn, expected in [
        (bot.start_command, "SUKUNA DOWNLOADER"),
        (bot.help_command, "How to Use Sukuna Downloader"),
        (bot.about_command, "Sukuna Downloader"),
        (bot.settings_command, "Download Settings"),
        (bot.cancel_command, "no active or queued downloads"),
    ]:
        upd = _make_update()
        await handler_fn(upd, context)
        upd.effective_message.reply_text.assert_awaited_once()
        sent_text = upd.effective_message.reply_text.call_args.args[0]
        assert expected in sent_text


@pytest.mark.asyncio
async def test_invalid_url_message_shows_clear_error(tmp_path: Path) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)
    context = SimpleNamespace(application=app)

    upd = _make_update(text="not a link")
    await bot.handle_url_message(upd, context)
    sent = upd.effective_message.reply_text.call_args.args[0]
    assert "Invalid link" in sent


@pytest.mark.asyncio
async def test_url_handler_and_callback_download_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = Config(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        download_dir=tmp_path,
    )
    app = bot.build_application(cfg)
    state: bot.BotState = app.bot_data["state"]
    context = SimpleNamespace(application=app)

    monkeypatch.setattr(
        "bot.validate_url_async",
        lambda url, check_dns=True: asyncio.sleep(0, result=type("V", (), {"url": url})()),
    )

    yt_info = detect_platform("https://www.youtube.com/watch?v=demo")
    media_info = MediaInfo(
        url="https://www.youtube.com/watch?v=demo",
        platform_info=yt_info,
        title="Demo Clip",
        duration=125.0,
        thumbnail_url="https://i.ytimg.com/vi/demo/hqdefault.jpg",
        available_heights=[720],
        options=[
            DownloadOption(key="best", label="Best Quality", kind="video"),
            DownloadOption(key="720", label="720p", kind="video", height=720),
            DownloadOption(key="mp3", label="MP3", kind="audio"),
        ],
    )

    state.downloader.extract_media_info = AsyncMock(return_value=media_info)

    upd = _make_update(text="https://www.youtube.com/watch?v=demo", user_id=555)
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()
    upd.effective_message.reply_text = AsyncMock(return_value=status_msg)

    photo_msg = MagicMock()
    photo_msg.message_id = 99
    photo_msg.chat = upd.effective_message.chat
    photo_msg.reply_video = AsyncMock()
    photo_msg.edit_caption = AsyncMock()
    photo_msg.delete = AsyncMock()
    upd.effective_message.reply_photo = AsyncMock(return_value=photo_msg)

    await bot.handle_url_message(upd, context)
    assert len(state.sessions) == 1
    token = next(iter(state.sessions))

    # Prepare a real temp file for download_media return value
    job_dir = tmp_path / "u_555_testjob"
    job_dir.mkdir(parents=True)
    media_file = job_dir / "demo.mp4"
    media_file.write_bytes(b"fake_mp4_payload")

    download_result = DownloadResult(
        file_path=media_file,
        job_dir=job_dir,
        title="Demo Clip",
        media_type="video",
        file_size=media_file.stat().st_size,
        duration=125,
    )
    state.downloader.download_media = AsyncMock(return_value=download_result)

    query = MagicMock()
    query.data = f"dl:{token}:720"
    query.from_user = SimpleNamespace(id=555)
    query.message = photo_msg
    query.answer = AsyncMock()

    cb_update = SimpleNamespace(callback_query=query, effective_user=query.from_user)
    await bot.handle_callback(cb_update, context)
    await asyncio.sleep(0.05)

    photo_msg.reply_video.assert_awaited_once()
    assert not job_dir.exists()
