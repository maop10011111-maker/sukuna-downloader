# Sukuna Downloader (`@sukunadownloder_bot`)

Production-ready, asynchronous Telegram media downloader bot built with **Python 3.11+**, **python-telegram-bot**, **yt-dlp**, **gallery-dl**, and **FFmpeg**.

- **Bot Name:** Sukuna Downloader
- **Telegram Username:** `@sukunadownloder_bot`
- **Repository:** https://github.com/maop10011111-maker/sukuna-downloader

---

## Supported Platforms

Sukuna Downloader supports **public, non-DRM** media links from:

- **YouTube** (videos, YouTube Shorts, and MP3 / M4A / Best Audio extraction)
- **Instagram** (Reels and public videos)
- **Pinterest** (public videos)
- **TikTok** (public videos)
- **Facebook** (public videos)
- **X / Twitter** (public videos)
- **Reddit** (public videos)
- **Direct Media URLs** (`.mp4`, `.m4v`, `.mov`, `.webm`, `.mkv`, `.mp3`, `.m4a`, `.aac`, `.ogg`, `.wav`, `.flac`)

> **Platform & Copyright Policy:** Sukuna Downloader detects unsupported or DRM-protected services (such as Netflix, Spotify, Apple Music, Disney+, Hulu, Prime Video, etc.) and refuses private, paywalled, or access-controlled content. It does not bypass DRM or authentication restrictions.

---

## Features & Commands

- `/start` — Welcome screen and quick navigation buttons
- `/help` — Usage instructions, supported platforms, and upload limits
- `/settings` — Configure per-user default quality, audio format, and document/video delivery mode
- `/cancel` — Cancel your active or queued download and delete temporary files
- `/about` — Version, stack, FFmpeg status, and repository info

### Reliability & Security Highlights

- **Dynamic quality options:** Only qualities actually available in the source media (`Best Quality`, `1080p`, `720p`, `480p`, `360p`) are displayed.
- **Audio extraction:** YouTube MP3, M4A, and Best Audio via FFmpeg.
- **Live progress & cancellation:** Throttled progress updates with inline **Cancel Download** button.
- **Concurrency & per-user queues:** Prevents unbounded simultaneous downloads (`MAX_CONCURRENT_DOWNLOADS`, `MAX_QUEUE_PER_USER`).
- **Automatic cleanup:** Isolated per-job temp directories deleted immediately after upload, cancellation, or error, plus startup cleanup.
- **SSRF & path protection:** Blocks non-HTTP(S) schemes, embedded URL credentials, `localhost`, metadata IPs, private/loopback/CGNAT ranges (including DNS resolution and HTTP redirect hops), and path traversal.
- **Rate limiting & retries:** Per-user sliding-window rate limiter and exponential-backoff retries for transient network errors.
- **Secret safety:** Tokens and optional cookies are read solely from environment variables and automatically redacted from logs.

---

## Simple Windows Setup

### 1. Prerequisites

1. **Python 3.11+** — Install from https://www.python.org/downloads/ (check *"Add python.exe to PATH"*).
2. **FFmpeg** — Install via Windows Package Manager (`winget`) in PowerShell:
   ```powershell
   winget install Gyan.FFmpeg
   ```
   Restart PowerShell afterward and verify:
   ```powershell
   python --version
   ffmpeg -version
   ```

### 2. Clone & Install

```powershell
cd $HOME\Desktop
git clone https://github.com/maop10011111-maker/sukuna-downloader.git
cd sukuna-downloader

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configure `.env`

Copy `.env.example` to `.env` and add your Telegram bot token:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set `BOT_TOKEN` to the token from `@BotFather`.

### 4. Run the Bot

```powershell
python bot.py
```

---

## Connecting Your Telegram Bot

1. Open Telegram and message **`@BotFather`**.
2. Create a bot with `/newbot` (or use `/mybots` -> select `@sukunadownloder_bot` -> **API Token**).
3. Copy the token (`123456789:ABC...`).
4. Paste it into `.env` as `BOT_TOKEN=...` (locally) or into your hosting provider's secret environment variables.
5. *(Optional)* In `@BotFather` -> `/setcommands`, register:
   ```text
   start - Welcome message
   help - Instructions and supported sites
   settings - Download preferences
   cancel - Cancel current download
   about - Bot information
   ```
6. Start `python bot.py` and send `/start` to `@sukunadownloder_bot` on Telegram.

---

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | — | Telegram Bot API token from `@BotFather` |
| `DOWNLOAD_DIR` | No | `./downloads` | Temporary download folder |
| `MAX_CONCURRENT_DOWNLOADS` | No | `3` | Global simultaneous downloads across all users |
| `MAX_QUEUE_PER_USER` | No | `3` | Maximum active + queued jobs per user |
| `DOWNLOAD_TIMEOUT_SECONDS` | No | `300` | Max seconds per download attempt |
| `INFO_TIMEOUT_SECONDS` | No | `30` | Max seconds for metadata extraction |
| `MAX_FILE_SIZE_MB` | No | `49` | Pre-upload size cap (standard Telegram Bot API limit is 50 MB) |
| `RATE_LIMIT_REQUESTS` | No | `6` | Max URL requests per user per window |
| `RATE_LIMIT_WINDOW_SECONDS` | No | `60` | Rate limit window in seconds |
| `RETRY_ATTEMPTS` | No | `3` | Retry attempts on transient network failures |
| `RETRY_BASE_DELAY` | No | `1.5` | Initial exponential backoff delay (seconds) |
| `YTDLP_COOKIES_FILE` | No | — | Optional path to Netscape cookies file |
| `YTDLP_COOKIES_CONTENT` | No | — | Optional raw Netscape cookies text (for PaaS secrets) |
| `ALLOW_GALLERY_DL` | No | `true` | Enable `gallery-dl` fallback on supported social sites |
| `TELEGRAM_API_BASE_URL` | No | — | Optional self-hosted Telegram Bot API URL (for >50 MB uploads) |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `PORT` | No | — | Auto-set by PaaS Web Services; enables `/health` HTTP endpoint |

---

## Docker Deployment

Run continuously on any Linux VPS, home server, or Windows Docker Desktop:

```bash
cp .env.example .env
# Edit .env and set BOT_TOKEN
docker compose up -d --build
```

View logs:

```bash
docker compose logs -f
```

---

## Hosting & Free-Tier Reality Check

> **Important:** **GitHub Actions is NOT a 24/7 hosting service.** The workflow in `.github/workflows/python-check.yml` only runs linting and automated tests on pushes/PRs.

Because `bot.py` runs as a **continuous Python polling process**, choose a host carefully if targeting **$0/month**:

| Provider | Free Plan Status | Realistic Limitations for a Polling Downloader Bot |
| --- | --- | --- |
| **Render (`render.yaml`)** | Free **Web Service** only (`512 MB RAM`). Render **Background Workers are paid-only** (`$7+/mo`). | Compatible with `render.yaml` because `bot.py` binds `$PORT` for `/health` when `PORT` is set. However, Render Free Web Services **sleep after 15 minutes without inbound HTTP requests**, pausing polling until an HTTP request wakes the service. |
| **Fly.io** | `$5/mo` free usage credit (requires card verification for ongoing personal tier). | A single `shared-cpu-1x` `256 MB` machine costs ~$2.19/mo and can stay awake 24/7 with `fly deploy --ha=false`, though 256 MB RAM is tight for heavy FFmpeg merges and outbound bandwidth caps apply. |
| **Railway** | `$5/mo` free plan usage pool after initial 30-day trial (`0.5 GB RAM`). | Sleeps after 5–10 minutes without outbound traffic; active Telegram polling keeps outbound traffic flowing, **but** heavy media downloads/CPU will exhaust the $5 monthly credit and pause the service until the next cycle. |
| **Koyeb** | 1 free Web Service (`512 MB RAM`, `0.1 vCPU`, `2 GB SSD`). | Heavy CPU throttling (`0.1 vCPU` slows FFmpeg) and scales to zero after 1 hour of inactivity. |
| **Always-Free Cloud VM / Self-Hosted** | e.g., Oracle Cloud Always Free ARM/AMD VM or a spare PC/Raspberry Pi. | Best genuinely always-on $0 Docker option if available in your region, with full FFmpeg performance and no sleep timers. |

---

## Running Automated Tests

Install test/lint dependencies inside `.venv`:

```powershell
pip install pytest pytest-asyncio ruff
ruff check .
pytest -v
```

---

## Known Limitations

1. **50 MB Telegram Bot API upload limit:** Standard Telegram bots cannot upload files larger than 50 MB (enforced safely at 49 MB by default). Raising `MAX_FILE_SIZE_MB` up to 2000 MB requires hosting your own local [Telegram Bot API Server](https://core.telegram.org/bots/api#using-a-local-bot-api-server) and setting `TELEGRAM_API_BASE_URL`.
2. **Public access only:** Some platforms (especially Instagram, Facebook, or age-gated YouTube) intermittently rate-limit datacenter IPs or require login cookies.
3. **Ephemeral settings:** User preferences configured via `/settings` are stored in memory and reset on bot restart.
