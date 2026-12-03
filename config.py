"""Application configuration and secret-safe settings management."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BOT_NAME = "Sukuna Downloader"
BOT_USERNAME = "@sukunadownloder_bot"
BOT_VERSION = "1.0.0"
REPO_URL = "https://github.com/maop10011111-maker/sukuna-downloader"

_TOKEN_URL_RE = re.compile(r"(bot)(\d+:[A-Za-z0-9_-]{20,})")


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def _parse_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer.") from exc
    if value < minimum:
        raise ConfigError(f"Environment variable {name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ConfigError(f"Environment variable {name} must be <= {maximum}.")
    return value


def _parse_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be a number.") from exc
    if value < minimum:
        raise ConfigError(f"Environment variable {name} must be >= {minimum}.")
    return value


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Environment variable {name} must be a boolean (true/false).")


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask Telegram bot tokens and explicit secrets from log strings."""
    if not text:
        return text
    masked = _TOKEN_URL_RE.sub(r"\1[REDACTED]", text)
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in masked:
            masked = masked.replace(secret, "[REDACTED]")
    return masked


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips sensitive tokens before records are emitted."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(v, self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(arg, self._secrets) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        return True


@dataclass(slots=True)
class Config:
    """Runtime settings loaded from environment variables."""

    bot_token: str = ""
    download_dir: Path = field(default_factory=lambda: Path("downloads").resolve())
    max_concurrent_downloads: int = 3
    max_queue_per_user: int = 3
    download_timeout_seconds: int = 300
    info_timeout_seconds: int = 30
    max_file_size_mb: int = 49
    rate_limit_requests: int = 6
    rate_limit_window_seconds: int = 60
    retry_attempts: int = 3
    retry_base_delay: float = 1.5
    ytdlp_cookies_file: Path | None = None
    ytdlp_cookies_content: str | None = None
    allow_gallery_dl: bool = True
    telegram_api_base_url: str | None = None
    log_level: str = "INFO"
    _ephemeral_cookies_path: Path | None = field(default=None, repr=False)

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @classmethod
    def from_env(cls, *, require_token: bool = True, load_env_file: bool = True) -> Config:
        """Build validated Config from process environment variables."""
        if load_env_file:
            load_dotenv(override=False)

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if require_token:
            if not bot_token or bot_token in {"your_bot_token_here", "CHANGE_ME"}:
                raise ConfigError(
                    "BOT_TOKEN is missing. Set BOT_TOKEN in your environment or .env file."
                )
            if ":" not in bot_token or len(bot_token) < 20:
                raise ConfigError("BOT_TOKEN format appears invalid.")

        raw_download_dir = os.getenv("DOWNLOAD_DIR", "downloads").strip() or "downloads"
        download_dir = Path(raw_download_dir).expanduser().resolve()

        cookies_file_raw = os.getenv("YTDLP_COOKIES_FILE", "").strip()
        cookies_file: Path | None = None
        if cookies_file_raw:
            candidate = Path(cookies_file_raw).expanduser().resolve()
            if candidate.is_file():
                cookies_file = candidate

        cookies_content_raw = os.getenv("YTDLP_COOKIES_CONTENT", "").strip()
        cookies_content = cookies_content_raw if cookies_content_raw else None

        api_base_raw = os.getenv("TELEGRAM_API_BASE_URL", "").strip()
        api_base = api_base_raw.rstrip("/") if api_base_raw else None

        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigError(f"Unsupported LOG_LEVEL: {log_level}")

        return cls(
            bot_token=bot_token,
            download_dir=download_dir,
            max_concurrent_downloads=_parse_int("MAX_CONCURRENT_DOWNLOADS", 3, minimum=1, maximum=20),
            max_queue_per_user=_parse_int("MAX_QUEUE_PER_USER", 3, minimum=1, maximum=10),
            download_timeout_seconds=_parse_int("DOWNLOAD_TIMEOUT_SECONDS", 300, minimum=15, maximum=3600),
            info_timeout_seconds=_parse_int("INFO_TIMEOUT_SECONDS", 30, minimum=5, maximum=180),
            max_file_size_mb=_parse_int("MAX_FILE_SIZE_MB", 49, minimum=1, maximum=2000),
            rate_limit_requests=_parse_int("RATE_LIMIT_REQUESTS", 6, minimum=1, maximum=100),
            rate_limit_window_seconds=_parse_int("RATE_LIMIT_WINDOW_SECONDS", 60, minimum=5, maximum=3600),
            retry_attempts=_parse_int("RETRY_ATTEMPTS", 3, minimum=1, maximum=6),
            retry_base_delay=_parse_float("RETRY_BASE_DELAY", 1.5, minimum=0.1),
            ytdlp_cookies_file=cookies_file,
            ytdlp_cookies_content=cookies_content,
            allow_gallery_dl=_parse_bool("ALLOW_GALLERY_DL", True),
            telegram_api_base_url=api_base,
            log_level=log_level,
        )

    def ensure_download_dir(self) -> Path:
        """Ensure the root download directory exists."""
        self.download_dir.mkdir(parents=True, exist_ok=True)
        return self.download_dir

    def get_cookies_file(self) -> Path | None:
        """Return an existing cookies file path, materializing env content if configured."""
        if self.ytdlp_cookies_file and self.ytdlp_cookies_file.is_file():
            return self.ytdlp_cookies_file
        if self.ytdlp_cookies_content:
            if self._ephemeral_cookies_path and self._ephemeral_cookies_path.is_file():
                return self._ephemeral_cookies_path
            fd, temp_name = tempfile.mkstemp(prefix="sukuna_cookies_", suffix=".txt")
            with contextlib.suppress(OSError):
                os.chmod(temp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(self.ytdlp_cookies_content)
            self._ephemeral_cookies_path = Path(temp_name)
            return self._ephemeral_cookies_path
        return None

    def cleanup_cookies_file(self) -> None:
        """Remove any temporary cookies file created from YTDLP_COOKIES_CONTENT."""
        if self._ephemeral_cookies_path and self._ephemeral_cookies_path.exists():
            try:
                self._ephemeral_cookies_path.unlink()
            except OSError:
                pass
            finally:
                self._ephemeral_cookies_path = None
