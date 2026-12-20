import asyncio
import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

# Initialize logging configuration FIRST
from bot.logger_config import setup_logging

setup_logging()

import structlog
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, Update
from fastapi import FastAPI
from sulguk import AiogramSulgukMiddleware

from bot.config import (
    BASE_URL,
    LOGIN_NOTIFY_CHAT_ID,
    TELEGRAM_BOT_TOKEN,
    USE_POLLING,
    WEBHOOK_PATH,
)
from bot.constants import REFRESH_PLEX_COMMAND, STATUS_COMMAND
from handlers import (
    delete_torrent_handler,
    magnet_link_handler,
    movie_download_handler,
    pause_torrent_handler,
    refresh_plex_handler,
    search_handler,
    start_torrent_handler,
    torrent_detailed_handler,
    torrents_statuses_handler,
)
from torrents.browser_login import set_login_notifier

logger = structlog.get_logger(__name__)

# Initialize Bot and Dispatcher
bot = Bot(token=TELEGRAM_BOT_TOKEN)
bot.session.middleware(AiogramSulgukMiddleware())

dp = Dispatcher()

# Updates handled in the background, so a handler that waits for a manual
# captcha does not hold the webhook request open (Telegram would resend it).
_update_tasks: set[asyncio.Task[None]] = set()


async def _send_login_notice(text: str) -> None:
    await bot.send_message(int(LOGIN_NOTIFY_CHAT_ID), text, disable_web_page_preview=True)


if LOGIN_NOTIFY_CHAT_ID:
    set_login_notifier(_send_login_notice)

# Register routers
dp.include_routers(
    movie_download_handler.router,
    torrents_statuses_handler.router,
    torrent_detailed_handler.router,
    pause_torrent_handler.router,
    start_torrent_handler.router,
    delete_torrent_handler.router,
    refresh_plex_handler.router,
    magnet_link_handler.router,
    search_handler.router,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Manages the lifespan of the application.
    Handles startup (webhook/polling setup) and shutdown (cleanup) events.
    """
    # Startup
    logger.info("Starting up application...")

    # Set bot commands for menu
    await bot.set_my_commands(
        [
            BotCommand(command=f"/{STATUS_COMMAND}", description="qBittorrent Status"),
            BotCommand(command=f"/{REFRESH_PLEX_COMMAND}", description="Refresh Plex libraries"),
        ]
    )

    polling_task = None

    if USE_POLLING:
        logger.info("🚀 USE_POLLING=True. Starting in POLLING mode...")
        await bot.delete_webhook(drop_pending_updates=True)
        # Start polling as a background task
        # handle_signals=False is required as Uvicorn handles system signals
        polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    elif BASE_URL:
        webhook_uri = f"{BASE_URL}{WEBHOOK_PATH}"
        logger.info(f"🌍 Setting webhook to {webhook_uri}")
        await bot.set_webhook(webhook_uri)
    else:
        logger.warning("⚠️ BASE_URL is not set and USE_POLLING=False. Bot will not receive updates.")

    yield

    # Shutdown
    logger.info("Shutting down application...")

    if polling_task:
        logger.info("Stopping polling task...")
        polling_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling_task
    else:
        logger.info("Deleting webhook...")
        await bot.delete_webhook()

    await bot.session.close()
    logger.info("Bot session closed.")


app = FastAPI(lifespan=lifespan)


async def _feed_update(telegram_update: Update) -> None:
    try:
        await dp.feed_update(bot, telegram_update)
    except Exception:
        logger.exception("Failed to process update", update_id=telegram_update.update_id)


@app.post(WEBHOOK_PATH)
async def bot_webhook(update: dict) -> None:
    """
    Webhook endpoint to receive updates from Telegram.
    """
    telegram_update = Update.model_validate(update, context={"bot": bot})
    task = asyncio.create_task(_feed_update(telegram_update))
    _update_tasks.add(task)
    task.add_done_callback(_update_tasks.discard)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """
    Health check endpoint to verify service status.
    """
    return {"status": "ok"}
