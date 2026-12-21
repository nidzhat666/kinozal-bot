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
RUTRACKER_URL = "rutracker.org"

# Tracker login goes through a Chromium the bot starts on demand. Cloudflare
# Turnstile is solved by 2captcha through our own proxy, so the solver, the
# browser and httpx share one egress IP. Chromium runs only during a login; its
# profile (cookies) persists here.
BROWSER_EXECUTABLE = os.getenv("BROWSER_EXECUTABLE", "chromium")
BROWSER_PROFILE_DIR = os.getenv("BROWSER_PROFILE_DIR", "/data/profile")
BROWSER_LOGIN_TIMEOUT_SECONDS = float(os.getenv("BROWSER_LOGIN_TIMEOUT_SECONDS", "300"))
TRACKER_PROXY_URL = os.getenv("TRACKER_PROXY_URL")
TWOCAPTCHA_API_KEY = os.getenv("TWOCAPTCHA_API_KEY")
TWOCAPTCHA_PROXY_URL = os.getenv("TWOCAPTCHA_PROXY_URL")
TWOCAPTCHA_TIMEOUT_SECONDS = float(os.getenv("TWOCAPTCHA_TIMEOUT_SECONDS", "180"))
TWOCAPTCHA_POLL_INTERVAL_SECONDS = float(os.getenv("TWOCAPTCHA_POLL_INTERVAL_SECONDS", "5"))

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
