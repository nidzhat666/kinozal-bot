import os

from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
KINOZAL_CREDENTIALS = {
    "username": os.getenv("KINOZAL_USERNAME"),
    "password": os.getenv("KINOZAL_PASSWORD"),
}
RUTRACKER_CREDENTIALS = {
    "username": os.getenv("RUTRACKER_USERNAME"),
    "password": os.getenv("RUTRACKER_PASSWORD"),
}
KINOZAL_URL = "kinozal.guru"
# rutracker.net is the official mirror of rutracker.org (same accounts and
# database). From the homeserver (AZ) rutracker.org answers in 20-40 s and
# sometimes times out, rutracker.net in under a second. Set RUTRACKER_URL to
# switch back if the mirror breaks.
RUTRACKER_URL = os.getenv("RUTRACKER_URL", "rutracker.net")

# Tracker login starts Chromium on demand (Xvfb + xdotool); its profile keeps
# the tracker cookies between logins. Chromium and httpx share TRACKER_PROXY_URL
# so Cloudflare sees one egress IP for the browser, cookies and requests.
BROWSER_EXECUTABLE = os.getenv("BROWSER_EXECUTABLE", "chromium")
BROWSER_PROFILE_DIR = os.getenv("BROWSER_PROFILE_DIR", "/data/profile")
BROWSER_LOGIN_TIMEOUT_SECONDS = float(os.getenv("BROWSER_LOGIN_TIMEOUT_SECONDS", "300"))
TRACKER_PROXY_URL = os.getenv("TRACKER_PROXY_URL")

QBT_CREDENTIALS = {"username": os.getenv("QBT_USERNAME"), "password": os.getenv("QBT_PASSWORD")}
QBT_HOST = os.getenv("QBT_HOST")
QBT_PORT = os.getenv("QBT_PORT")
LOCAL_BUILD = os.getenv("LOCAL_BUILD", 0)

REDIS_HOST = os.getenv("REDIS_HOST")
REDIS_PORT = os.getenv("REDIS_PORT")
REDIS_DB = os.getenv("REDIS_DB")

PLEX_URL = os.getenv("PLEX_URL")
PLEX_TOKEN = os.getenv("PLEX_TOKEN")

TMDB_API_URL = os.getenv("TMDB_API_URL", "https://api.themoviedb.org/3")
TMDB_API_TOKEN = os.getenv("TMDB_API_TOKEN")

BASE_URL = os.getenv("BASE_URL")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook")
WEB_SERVER_HOST = os.getenv("WEB_SERVER_HOST", "0.0.0.0")
WEB_SERVER_PORT = int(os.getenv("WEB_SERVER_PORT", 8000))

USE_POLLING = os.getenv("USE_POLLING", "False").lower() in ("true", "1", "yes")

USE_KINOZAL = os.getenv("USE_KINOZAL", "1").lower() in ("true", "1", "yes")
USE_RUTRACKER = os.getenv("USE_RUTRACKER", "1").lower() in ("true", "1", "yes")

LOG_FORMAT = os.getenv("LOG_FORMAT", "json").lower()  # json or console
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_DEV_MODE = os.getenv("LOG_DEV_MODE", "False").lower() in ("true", "1", "yes")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
