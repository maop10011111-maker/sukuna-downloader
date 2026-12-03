"""Telegram inline keyboard builders for Sukuna Downloader."""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from downloader import DownloadOption, MediaInfo
from utils import UserPreferences, format_bytes


def build_welcome_keyboard() -> InlineKeyboardMarkup:
    """Build main menu keyboard for /start."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Help & Guide", callback_data="nav:help"),
                InlineKeyboardButton("Settings", callback_data="nav:settings"),
            ],
            [
                InlineKeyboardButton("Supported Platforms", callback_data="nav:platforms"),
                InlineKeyboardButton("About Bot", callback_data="nav:about"),
            ],
        ]
    )


def build_quality_keyboard(session_token: str, media_info: MediaInfo) -> InlineKeyboardMarkup:
    """Build inline download options keyboard showing only actually available qualities."""
    rows: list[list[InlineKeyboardButton]] = []

    video_options: list[DownloadOption] = [
        opt for opt in media_info.options if opt.kind == "video"
    ]
    audio_options: list[DownloadOption] = [
        opt for opt in media_info.options if opt.kind == "audio"
    ]

    best_opt = next((opt for opt in video_options if opt.key == "best"), None)
    if best_opt is not None:
        size_hint = f" (~{format_bytes(best_opt.estimated_bytes)})" if best_opt.estimated_bytes else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"Best Quality{size_hint}",
                    callback_data=f"dl:{session_token}:best",
                )
            ]
        )

    tiered_video = [opt for opt in video_options if opt.key != "best"]
    for idx in range(0, len(tiered_video), 2):
        pair = tiered_video[idx : idx + 2]
        row: list[InlineKeyboardButton] = []
        for opt in pair:
            size_hint = f" ({format_bytes(opt.estimated_bytes)})" if opt.estimated_bytes else ""
            row.append(
                InlineKeyboardButton(
                    f"{opt.label}{size_hint}",
                    callback_data=f"dl:{session_token}:{opt.key}",
                )
            )
        rows.append(row)

    if audio_options:
        mp_pair = [opt for opt in audio_options if opt.key in {"mp3", "m4a"}]
        if mp_pair:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"Extract {opt.label}" if opt.key in {"mp3", "m4a"} else opt.label,
                        callback_data=f"dl:{session_token}:{opt.key}",
                    )
                    for opt in mp_pair
                ]
            )
        other_audio = [opt for opt in audio_options if opt.key not in {"mp3", "m4a"}]
        for opt in other_audio:
            rows.append(
                [
                    InlineKeyboardButton(
                        opt.label,
                        callback_data=f"dl:{session_token}:{opt.key}",
                    )
                ]
            )

    rows.append([InlineKeyboardButton("Cancel", callback_data=f"cancel_session:{session_token}")])
    return InlineKeyboardMarkup(rows)


def build_active_download_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """Build inline keyboard shown while a download is queued or running."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Cancel Download", callback_data=f"cancel_job:{job_id}")]]
    )


def build_settings_keyboard(prefs: UserPreferences) -> InlineKeyboardMarkup:
    """Build interactive /settings inline keyboard."""
    qualities = [
        ("ask", "Ask"),
        ("best", "Best"),
        ("1080", "1080p"),
        ("720", "720p"),
        ("480", "480p"),
        ("360", "360p"),
    ]
    q_row1 = [
        InlineKeyboardButton(
            f"✓ {label}" if prefs.default_quality == key else label,
            callback_data=f"set:q:{key}",
        )
        for key, label in qualities[:3]
    ]
    q_row2 = [
        InlineKeyboardButton(
            f"✓ {label}" if prefs.default_quality == key else label,
            callback_data=f"set:q:{key}",
        )
        for key, label in qualities[3:]
    ]

    audios = [("mp3", "MP3"), ("m4a", "M4A"), ("best_audio", "Best Audio")]
    a_row = [
        InlineKeyboardButton(
            f"✓ {label}" if prefs.default_audio == key else label,
            callback_data=f"set:a:{key}",
        )
        for key, label in audios
    ]

    doc_label = (
        "Send Video As: Document (Original)"
        if prefs.send_as_document
        else "Send Video As: Streamable Video"
    )

    return InlineKeyboardMarkup(
        [
            q_row1,
            q_row2,
            a_row,
            [InlineKeyboardButton(doc_label, callback_data="set:doc:toggle")],
            [InlineKeyboardButton("Close", callback_data="nav:close")],
        ]
    )
