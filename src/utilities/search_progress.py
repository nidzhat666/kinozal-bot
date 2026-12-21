"""Live status of a torrent search in one Telegram message.

While the trackers are searched the message is edited every couple of
seconds: per tracker it shows whether a login (Cloudflare challenge) is
running, how many queries are done, how many results came back and how long
it took. Edits are throttled and skipped when the text did not change, so the
bot stays well below Telegram's edit rate limits.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from utilities.logger_utils import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from aiogram.types import InlineKeyboardMarkup, Message

    from torrents.interfaces import TorrentProviderProtocol

logger = get_logger(__name__)

PROVIDER_TITLES = {"kinozal": "Kinozal", "rutracker": "RuTracker"}

_TICK_SECONDS = 2.0
_MIN_EDIT_INTERVAL_SECONDS = 1.0
_ERROR_MAX_LENGTH = 80


def provider_title(name: str) -> str:
    return PROVIDER_TITLES.get(name, name)


def format_duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} с"
    if seconds < 60:
        return f"{int(seconds)} с"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} мин {rest} с"


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    # Provider errors repeat their own prefix ("Failed to authenticate on X: X: ...").
    text = text.rsplit(": ", 1)[-1] if len(text) > _ERROR_MAX_LENGTH else text
    if len(text) > _ERROR_MAX_LENGTH:
        text = text[: _ERROR_MAX_LENGTH - 1] + "…"
    return text


@dataclass(slots=True)
class ProviderProgress:
    provider: TorrentProviderProtocol
    total_queries: int
    started_at: float
    done_queries: int = 0
    failed_queries: int = 0
    found: int = 0
    finished_at: float | None = None
    error: str | None = None

    @property
    def title(self) -> str:
        return provider_title(self.provider.name)

    @property
    def finished(self) -> bool:
        return self.finished_at is not None

    @property
    def succeeded(self) -> bool:
        return self.done_queries > self.failed_queries

    def elapsed(self, now: float) -> float:
        return (self.finished_at or now) - self.started_at

    def render(self, now: float) -> str:
        elapsed = format_duration(self.elapsed(now))
        if self.finished:
            if not self.succeeded:
                return f"❌ {self.title} — ошибка за {elapsed}: {self.error or 'неизвестно'}"
            if self.found == 0:
                return f"➖ {self.title} — ничего не нашёл ({elapsed})"
            return f"✅ {self.title} — {self.found} шт. за {elapsed}"

        if getattr(self.provider, "login_in_progress", False):
            state = "вход на трекер (Cloudflare)…"
            icon = "🔐"
        else:
            state = "ищу…"
            icon = "⏳"
        details = []
        if self.total_queries > 1:
            details.append(f"запросы {self.done_queries}/{self.total_queries}")
        if self.found:
            details.append(f"уже {self.found} шт.")
        suffix = f" ({', '.join(details)})" if details else ""
        return f"{icon} {self.title} — {state}{suffix} {elapsed}"

    def summary(self) -> str:
        """One-line result for the final message."""
        elapsed = format_duration(self.elapsed(self.finished_at or self.started_at))
        if not self.succeeded:
            return f"❌ {self.title}: ошибка за {elapsed} — {self.error or 'неизвестно'}"
        return f"{'✅' if self.found else '➖'} {self.title}: {self.found} шт. за {elapsed}"


_live: dict[tuple[int, int], SearchProgress] = {}


def release_message(chat_id: int, message_id: int) -> bool:
    """Stop live updates of a search message; the user took it over (pressed a button).

    Returns True when a live search owned that message.
    """
    progress = _live.pop((chat_id, message_id), None)
    if progress is None:
        return False
    progress._stopped = True
    progress.released = True
    return True


def _message_key(message: Message) -> tuple[int, int] | None:
    chat = getattr(message, "chat", None)
    message_id = getattr(message, "message_id", None)
    if chat is None or message_id is None:
        return None
    return (chat.id, message_id)


class SearchProgress:
    """Edits ``message`` with the live search status until ``stop`` is called.

    Before any results exist the message shows only the per-tracker status.
    Once ``show_results`` is called (some tracker finished first) the message
    shows those results with their buttons, and the status of the trackers
    still searching stays below them until the search ends.
    """

    def __init__(
        self,
        message: Message,
        provider_queries: Sequence[tuple[TorrentProviderProtocol, int]],
        *,
        header: str,
        clock: Callable[[], float] = perf_counter,
    ) -> None:
        self._message = message
        self._header = header
        self._clock = clock
        now = clock()
        self._started_at = now
        self.providers: dict[str, ProviderProgress] = {
            provider.name: ProviderProgress(provider, total, started_at=now)
            for provider, total in provider_queries
        }
        self._body: str | None = None
        self._reply_markup: InlineKeyboardMarkup | None = None
        self._markup_dirty = False
        self._last_text: str | None = None
        self._last_edit_at = 0.0
        self._ticker: asyncio.Task[None] | None = None
        self._pending: set[asyncio.Task[None]] = set()
        self._edit_lock = asyncio.Lock()
        self._stopped = False
        self.released = False

    @property
    def all_finished(self) -> bool:
        return all(p.finished for p in self.providers.values())

    def render(self) -> str:
        now = self._clock()
        status = [p.render(now) for p in self.providers.values()]
        elapsed = f"⏱ {format_duration(now - self._started_at)}"
        if self._body is not None:
            return "\n".join([self._body, "", elapsed, *status])
        return "\n".join([self._header, elapsed, "", *status])

    def summary(self) -> str:
        return "\n".join(p.summary() for p in self.providers.values())

    async def start(self) -> None:
        if (key := _message_key(self._message)) is not None:
            previous = _live.get(key)
            if previous is not None:
                previous._stopped = True
            _live[key] = self
        await self._flush(force=True)
        self._ticker = asyncio.get_running_loop().create_task(self._tick())

    async def show_results(self, body: str, reply_markup: InlineKeyboardMarkup) -> None:
        """Show results found so far; the remaining trackers keep updating below."""
        self._body = body
        self._reply_markup = reply_markup
        self._markup_dirty = True
        await self._flush(force=True)

    async def stop(self) -> None:
        """Stop editing; after this the caller owns the message again."""
        self._stopped = True
        if (key := _message_key(self._message)) is not None and _live.get(key) is self:
            del _live[key]
        if self._ticker is not None:
            self._ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None
        # Wait for an edit already in flight so it cannot overwrite the result.
        async with self._edit_lock:
            pass

    def record_result(self, provider_name: str, count: int) -> None:
        progress = self.providers[provider_name]
        progress.done_queries += 1
        progress.found += count
        self._maybe_finish(progress)

    def record_failure(self, provider_name: str, exc: BaseException) -> None:
        progress = self.providers[provider_name]
        progress.done_queries += 1
        progress.failed_queries += 1
        progress.error = _short_error(exc)
        self._maybe_finish(progress)

    def _maybe_finish(self, progress: ProviderProgress) -> None:
        if progress.done_queries >= progress.total_queries:
            progress.finished_at = self._clock()
        # Show the change right away (throttled) instead of waiting for a tick.
        task = asyncio.get_running_loop().create_task(self._flush())
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(_TICK_SECONDS)
            await self._flush()

    async def _flush(self, *, force: bool = False) -> None:
        async with self._edit_lock:
            if self._stopped:
                return
            now = self._clock()
            if not force and now - self._last_edit_at < _MIN_EDIT_INTERVAL_SECONDS:
                return
            text = self.render()
            if text == self._last_text and not self._markup_dirty:
                return
            try:
                await self._message.edit_text(text, reply_markup=self._reply_markup)
            except TelegramRetryAfter as exc:
                # Back off; the next tick retries with fresher text.
                self._last_edit_at = now + exc.retry_after
                return
            except TelegramBadRequest as exc:
                logger.bind(component="utility", operation="search_progress").debug(
                    "Progress edit skipped", error_message=str(exc)
                )
            self._last_text = text
            self._last_edit_at = now
            self._markup_dirty = False
