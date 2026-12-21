# Kinozal Bot

Telegram bot for searching movies and managing torrents. Searches movies via TMDB, downloads torrents from Kinozal/Rutracker, manages downloads through qBittorrent, and refreshes Plex library.

## Features

- Movie and TV series search (TMDB)
- qBittorrent download management (start, pause, delete, status)
- Plex library refresh after downloads
- Two modes: polling (development) and webhook (production)

## Screenshots

| Movie Search | Season Selection | Torrent List |
|:---:|:---:|:---:|
| ![](screenshots/search.png) | ![](screenshots/series_seasons.png) | ![](screenshots/torrents_list.png) |

| Download | Management | Download Details |
|:---:|:---:|:---:|
| ![](screenshots/download.png) | ![](screenshots/management.png) | ![](screenshots/management_detail.png) |

## Quick Start

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- Docker and Docker Compose
- Telegram Bot Token ([BotFather](https://t.me/BotFather))
- qBittorrent with Web UI enabled

### 1. Clone the repository

```bash
git clone https://github.com/nidzhat/kinozal-bot.git
cd kinozal-bot
```

### 2. Configure environment variables

```bash
cp example.env .env
```

Open `.env` and fill in the required variables:

| Variable | Description | Required |
|---|---|:---:|
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather | yes |
| `QBT_HOST` | qBittorrent Web UI address | yes |
| `QBT_PORT` | qBittorrent Web UI port | yes |
| `QBT_USERNAME` | qBittorrent login | yes |
| `QBT_PASSWORD` | qBittorrent password | yes |
| `TMDB_API_TOKEN` | TMDB API token | yes |
| `KINOZAL_USERNAME` / `KINOZAL_PASSWORD` | Kinozal credentials | if `USE_KINOZAL=1` |
| `RUTRACKER_USERNAME` / `RUTRACKER_PASSWORD` | Rutracker credentials | if `USE_RUTRACKER=1` |
| `BROWSER_PROFILE_DIR` | Chromium profile with the tracker cookies (default `/data/profile`) | no |
| `BROWSER_LOGIN_TIMEOUT_SECONDS` | Whole browser login deadline, seconds (default 300) | no |
| `TRACKER_PROXY_URL` | Proxy for Chromium and httpx tracker requests | yes in production |
| `RUTRACKER_URL` | RuTracker domain (default `rutracker.net`, the official mirror; `rutracker.org` is much slower from some regions) | no |
| `PLEX_URL` / `PLEX_TOKEN` | Plex for library refresh | no |

#### Cloudflare challenge on tracker login

Kinozal and RuTracker sit behind Cloudflare. For a login the bot starts Chromium
(with Xvfb + `xdotool`) inside its own container, opens the login page through
the browser UI and waits for the challenge. It clicks the Turnstile checkbox
with a native X11 click (`xdotool`), fills the credentials and submits the form,
then copies the cookies and `User-Agent` into the `TrackerSession`. Chromium is
started with software WebGL enabled: Cloudflare's challenge does not complete
without WebGL, and Playwright's synthetic mouse clicks are rejected on the
challenge page.

Chromium and `httpx` share `TRACKER_PROXY_URL`, so Cloudflare sees one egress IP
for the browser, clearances and requests. Cloudflare serves Turnstile assets
from the IPv6-only `brunhild.challenges.cloudflare.com`, so the homeserver runs
a host-network `tracker-proxy` (gost) that routes that host over Cloudflare WARP
while tracker traffic still exits from the homeserver's public IP. The profile in
`BROWSER_PROFILE_DIR` keeps the cookies (they last about a year), so most logins
finish in seconds without a browser challenge prompt.

No noVNC, manual captcha solving or captcha service is involved.

### 3. Run locally

```bash
uv sync
uv run uvicorn src.bot.main:app --reload --host 0.0.0.0 --port 8000
```

Make sure `USE_POLLING=true` is set in `.env` for local development.

### 4. Run qBittorrent (if you don't have one)

```bash
docker compose -f docker-compose-qbt.yaml up -d
```

## Production

### Docker Compose

```bash
docker compose up -d --build
```

The bot is built from the Dockerfile and runs alongside Redis.

### Secrets via Infisical

In production, environment variables are fetched via [Infisical](https://infisical.com/) at container startup. Fill these in the `.env` on the server:

```
INFISICAL_TOKEN=<machine identity token>
PROJECT_ID=<infisical project id>
INFISICAL_ENV=prod
```

All other secrets are stored in Infisical and injected automatically via `infisical run`.

### CI/CD

On push to `master`, GitHub Actions automatically:
1. Copies project files to the server via SCP
2. Builds the Docker image and restarts the container

## Bot Commands

| Command | Description |
|---|---|
| `/start` | Start the bot |
| `/search <title>` | Search for a movie or TV series |
| `/status` | Check current download status |
| `/refresh_plex` | Refresh Plex library |
| `/help` | Show available commands |

## Tech Stack

- **Python 3.12**, **FastAPI**, **Aiogram 3**
- **Redis** — caching
- **qBittorrent** — torrent management
- **TMDB** — movie search
- **Plex** — media server
- **Infisical** — secrets management
- **Docker Compose** — deployment
