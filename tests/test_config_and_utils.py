"""Tests for configuration loading, secret redaction, URL/SSRF validation, and utilities."""

from __future__ import annotations

import logging
import socket
from pathlib import Path

import pytest

from config import Config, ConfigError, SecretRedactingFilter, redact_secrets
from utils import (
    PreferencesStore,
    SlidingWindowRateLimiter,
    URLValidationError,
    cleanup_stale_downloads,
    extract_first_url,
    format_bytes,
    format_duration,
    parse_and_validate_url,
    resolve_and_verify_public_host,
    safe_job_dir,
    sanitize_filename,
)


def test_missing_bot_token_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="BOT_TOKEN is missing"):
        Config.from_env(require_token=True, load_env_file=False)


def test_placeholder_bot_token_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "your_bot_token_here")
    with pytest.raises(ConfigError, match="BOT_TOKEN is missing"):
        Config.from_env(require_token=True, load_env_file=False)


def test_invalid_integer_env_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
    monkeypatch.setenv("MAX_CONCURRENT_DOWNLOADS", "abc")
    with pytest.raises(ConfigError, match="MAX_CONCURRENT_DOWNLOADS"):
        Config.from_env(require_token=True, load_env_file=False)


def test_secret_redaction_and_logging_filter() -> None:
    fake_token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
    msg = f"Failed POST https://api.telegram.org/bot{fake_token}/sendVideo"
    masked = redact_secrets(msg, (fake_token,))
    assert fake_token not in masked
    assert "bot[REDACTED]" in masked

    log_filter = SecretRedactingFilter((fake_token,))
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Token leak %s",
        args=(fake_token,),
        exc_info=None,
    )
    assert log_filter.filter(record)
    assert fake_token not in record.getMessage()


def test_cookies_content_ephemeral_file_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
    monkeypatch.setenv("DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setenv("YTDLP_COOKIES_CONTENT", "# Netscape HTTP Cookie File\n")
    cfg = Config.from_env(require_token=True, load_env_file=False)
    cookies_path = cfg.get_cookies_file()
    assert cookies_path is not None
    assert cookies_path.is_file()
    assert "Netscape" in cookies_path.read_text(encoding="utf-8")
    cfg.cleanup_cookies_file()
    assert not cookies_path.exists()


@pytest.mark.parametrize(
    "raw_url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "http://example.com/video.mp4",
        "https://x.com/user/status/12345",
    ],
)
def test_valid_urls_pass_syntax_check(raw_url: str) -> None:
    validated = parse_and_validate_url(raw_url)
    assert validated.url.startswith(("http://", "https://"))


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "not a url",
        "file:///etc/passwd",
        "ftp://example.com/file.mp4",
        "javascript:alert(1)",
        "C:\\Windows\\System32\\cmd.exe",
        "https://user:pass@youtube.com/watch?v=1",
        "http://localhost:8080/video.mp4",
        "http://127.0.0.1/secret.mp4",
        "http://[::1]/secret.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.mp4",
        "http://192.168.1.10/video.mp4",
        "http://100.64.0.1/cgnat.mp4",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://intranet.local/video.mp4",
    ],
)
def test_invalid_or_ssrf_urls_rejected(bad_url: str) -> None:
    with pytest.raises(URLValidationError):
        parse_and_validate_url(bad_url)


def test_dns_ssrf_blocks_private_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(host: str, port: int, type: int = 0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.10.25", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(URLValidationError, match="private or internal"):
        resolve_and_verify_public_host("evil-rebind.example.com", 443)


def test_dns_ssrf_allows_public_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(host: str, port: int, type: int = 0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    ips = resolve_and_verify_public_host("example.com", 443)
    assert ips == ["93.184.216.34"]


def test_extract_first_url() -> None:
    assert (
        extract_first_url("Check this out: https://youtu.be/dQw4w9WgXcQ).")
        == "https://youtu.be/dQw4w9WgXcQ"
    )
    assert extract_first_url("hello world") is None


def test_safe_filename_and_job_dir(tmp_path: Path) -> None:
    assert sanitize_filename("../../etc/passwd") == "___etc_passwd"
    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename('My Video: "Test"?*') == "My Video_ _Test___"

    job_dir = safe_job_dir(tmp_path, 12345, "../escape/job_1")
    assert job_dir.exists()
    assert job_dir.is_relative_to(tmp_path.resolve())


def test_cleanup_stale_downloads(tmp_path: Path) -> None:
    stale = tmp_path / "u_123_abc"
    stale.mkdir()
    (stale / "temp.mp4").write_bytes(b"123")
    unrelated = tmp_path / "keep_me"
    unrelated.mkdir()

    removed = cleanup_stale_downloads(tmp_path, max_age_seconds=0)
    assert removed == 1
    assert not stale.exists()
    assert unrelated.exists()


def test_formatters() -> None:
    assert format_duration(165) == "02:45"
    assert format_duration(3661) == "01:01:01"
    assert format_duration(None) == "Unknown"
    assert format_bytes(1024 * 1024) == "1.0 MB"


@pytest.mark.asyncio
async def test_sliding_window_rate_limiter() -> None:
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
    assert (await limiter.check(42))[0] is True
    assert (await limiter.check(42))[0] is True
    allowed, retry_after = await limiter.check(42)
    assert allowed is False
    assert retry_after > 0
    assert (await limiter.check(99))[0] is True


def test_preferences_store() -> None:
    store = PreferencesStore()
    prefs = store.get(1)
    assert prefs.default_quality == "ask"
    assert prefs.default_audio == "mp3"
    assert prefs.send_as_document is False
    store.set_quality(1, "720")
    store.set_audio(1, "m4a")
    store.toggle_send_as_document(1)
    assert prefs.default_quality == "720"
    assert prefs.default_audio == "m4a"
    assert prefs.send_as_document is True
