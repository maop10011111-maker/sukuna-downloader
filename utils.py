"""Security, URL/SSRF validation, safe paths, rate limiting, and formatting utilities."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import shutil
import socket
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse, urlunparse

from config import SecretRedactingFilter

MAX_URL_LENGTH = 2048
_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_RE = re.compile(r"[<>:\"/\\|?*\x00-\x1f]")
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
    }
)
_BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".arpa", ".lan", ".home")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


class URLValidationError(ValueError):
    """Raised when a URL fails syntax, scheme, or SSRF validation."""


@dataclass(frozen=True, slots=True)
class ValidatedURL:
    """Normalized and validated HTTP/HTTPS URL."""

    url: str
    scheme: str
    hostname: str
    port: int | None
    path: str


def setup_logging(level: str = "INFO", secrets: tuple[str, ...] = ()) -> None:
    """Configure root logging with secret redaction and clean formatting."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SecretRedactingFilter(secrets)

    for handler in root.handlers:
        handler.setFormatter(formatter)
        handler.filters = [f for f in handler.filters if not isinstance(f, SecretRedactingFilter)]
        handler.addFilter(redactor)

    # Reduce noise from verbose HTTP/Telegram polling logs while keeping errors visible.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def extract_first_url(text: str) -> str | None:
    """Extract the first HTTP/HTTPS URL from arbitrary message text."""
    if not text:
        return None
    match = _URL_EXTRACT_RE.search(text.strip())
    if not match:
        return None
    return match.group(0).rstrip(".,);]>\"'")


def is_public_ip(ip_str: str) -> bool:
    """Return True only when ip_str is a publicly routable global IP address."""
    try:
        addr = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False

    return not (isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK)


def parse_and_validate_url(raw_url: str) -> ValidatedURL:
    """Validate URL structure, scheme, credentials, port, and static hostname rules."""
    if not raw_url or not isinstance(raw_url, str):
        raise URLValidationError("Please provide a valid http:// or https:// link.")

    cleaned = raw_url.strip()
    if len(cleaned) > MAX_URL_LENGTH:
        raise URLValidationError("The URL is too long (maximum 2048 characters).")

    if _CONTROL_CHARS_RE.search(cleaned):
        raise URLValidationError("The URL contains invalid control characters.")

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise URLValidationError(
            "Only public http:// and https:// links are supported."
        )

    if parsed.username is not None or parsed.password is not None:
        raise URLValidationError("URLs containing embedded credentials are not allowed.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise URLValidationError("The URL is missing a valid domain name.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise URLValidationError("The URL contains an invalid port number.") from exc

    if port is not None and not (1 <= port <= 65535):
        raise URLValidationError("The URL port must be between 1 and 65535.")

    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise URLValidationError("Local, internal, or metadata hosts are not allowed.")

    # Reject literal IPs that are private/loopback/reserved immediately without DNS.
    try:
        ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        # Domain name: verify basic label sanity.
        if "." not in hostname:
            raise URLValidationError("Please send a full public domain URL.") from None
    else:
        if not is_public_ip(hostname.strip("[]")):
            raise URLValidationError("Private, loopback, or reserved IP addresses are not allowed.")

    normalized = urlunparse(
        (
            scheme,
            parsed.netloc,
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        )
    )
    return ValidatedURL(
        url=normalized,
        scheme=scheme,
        hostname=hostname,
        port=port,
        path=parsed.path or "/",
    )


def resolve_and_verify_public_host(hostname: str, port: int | None = None) -> list[str]:
    """Resolve hostname via DNS and verify every returned IP is publicly routable."""
    # If literal IP, validate directly.
    stripped = hostname.strip("[]")
    try:
        ipaddress.ip_address(stripped)
    except ValueError:
        pass
    else:
        if not is_public_ip(stripped):
            raise URLValidationError("Private or reserved IP addresses are blocked.")
        return [stripped]

    target_port = port or 443
    try:
        infos = socket.getaddrinfo(hostname, target_port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise URLValidationError(
            f"Could not resolve host '{hostname}'. Please check the link and try again."
        ) from exc

    resolved_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if not is_public_ip(ip_str):
            raise URLValidationError(
                "Blocked request: destination resolves to a private or internal network address."
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise URLValidationError(f"Host '{hostname}' did not resolve to any valid IP address.")
    return resolved_ips


async def validate_url_async(raw_url: str, *, check_dns: bool = True) -> ValidatedURL:
    """Validate URL syntax and optionally perform non-blocking DNS SSRF verification."""
    validated = parse_and_validate_url(raw_url)
    if check_dns:
        await asyncio.to_thread(resolve_and_verify_public_host, validated.hostname, validated.port)
    return validated


def sanitize_filename(name: str, *, fallback: str = "media", max_length: int = 90) -> str:
    """Generate a safe cross-platform filename stem or filename without path traversal."""
    if not name or not isinstance(name, str):
        return fallback

    cleaned = _UNSAFE_FILENAME_RE.sub("_", name)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    cleaned = cleaned.replace("..", "_")

    if not cleaned:
        cleaned = fallback

    stem, dot, ext = cleaned.partition(".")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    cleaned = f"{stem}{dot}{ext}" if dot else stem

    if len(cleaned) > max_length:
        if dot and len(ext) <= 10:
            keep = max(1, max_length - len(ext) - 1)
            cleaned = f"{stem[:keep]}.{ext}"
        else:
            cleaned = cleaned[:max_length].rstrip(" .")

    return cleaned or fallback


def safe_job_dir(base_dir: Path, user_id: int, job_id: str) -> Path:
    """Create and return a path-traversal-safe directory for a single download job."""
    safe_user = sanitize_filename(str(abs(int(user_id))), fallback="0", max_length=24)
    safe_job = re.sub(r"[^A-Za-z0-9_-]", "", job_id)[:32] or "job"
    base_resolved = base_dir.resolve()
    target = (base_resolved / f"u_{safe_user}_{safe_job}").resolve()
    if not target.is_relative_to(base_resolved) or target == base_resolved:
        raise ValueError("Unsafe job directory path detected.")
    target.mkdir(parents=True, exist_ok=True)
    return target


def cleanup_path(target: Path | None) -> None:
    """Safely delete a temporary file or directory tree."""
    if target is None:
        return
    try:
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_stale_downloads(base_dir: Path, *, max_age_seconds: int = 3600) -> int:
    """Remove leftover temporary job directories older than max_age_seconds (or all if 0)."""
    if not base_dir.exists():
        return 0
    now = time.time()
    removed = 0
    base_resolved = base_dir.resolve()
    for entry in base_resolved.iterdir():
        if not entry.name.startswith("u_"):
            continue
        try:
            age = now - entry.stat().st_mtime
            if max_age_seconds <= 0 or age >= max_age_seconds:
                cleanup_path(entry)
                removed += 1
        except OSError:
            continue
    return removed


def format_duration(seconds: float | None) -> str:
    """Format duration in seconds to MM:SS or HH:MM:SS."""
    if seconds is None or seconds < 0:
        return "Unknown"
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_bytes(num_bytes: float | None) -> str:
    """Format byte counts into human-readable units."""
    if num_bytes is None or num_bytes < 0:
        return "Unknown"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


class SlidingWindowRateLimiter:
    """Async-safe per-user sliding window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1, window_seconds)
        self._buckets: dict[int, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(self, user_id: int) -> tuple[bool, float]:
        """Record a request if permitted; otherwise return (False, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        async with self._lock:
            bucket = self._buckets[user_id]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(0.5, (bucket[0] + self.window_seconds) - now)
                return False, retry_after
            bucket.append(now)
            return True, 0.0


QualityPreference = Literal["ask", "best", "1080", "720", "480", "360"]
AudioPreference = Literal["mp3", "m4a", "best_audio"]


@dataclass(slots=True)
class UserPreferences:
    """Per-user download defaults configured via /settings."""

    default_quality: QualityPreference = "ask"
    default_audio: AudioPreference = "mp3"
    send_as_document: bool = False


class PreferencesStore:
    """Thread/async-friendly in-memory per-user settings store."""

    def __init__(self) -> None:
        self._prefs: dict[int, UserPreferences] = {}

    def get(self, user_id: int) -> UserPreferences:
        if user_id not in self._prefs:
            self._prefs[user_id] = UserPreferences()
        return self._prefs[user_id]

    def set_quality(self, user_id: int, quality: QualityPreference) -> UserPreferences:
        prefs = self.get(user_id)
        prefs.default_quality = quality
        return prefs

    def set_audio(self, user_id: int, audio: AudioPreference) -> UserPreferences:
        prefs = self.get(user_id)
        prefs.default_audio = audio
        return prefs

    def toggle_send_as_document(self, user_id: int) -> UserPreferences:
        prefs = self.get(user_id)
        prefs.send_as_document = not prefs.send_as_document
        return prefs
