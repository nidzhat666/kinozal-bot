from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class CachedAuth:
    """Run an authentication flow at most once per TTL, even under concurrency.

    Failures are cached for ``failure_cooldown`` seconds so a burst of requests
    cannot trigger a burst of logins (and paid captcha solves). Depending on the
    provider, a failure either degrades to guest access or is re-raised for
    callers arriving during the cooldown.
    """

    def __init__(
        self,
        authenticate: Callable[[], Awaitable[dict[str, str]]],
        *,
        ttl: float,
        failure_cooldown: float,
        fallback_on_failure: bool,
    ) -> None:
        self._authenticate = authenticate
        self._ttl = ttl
        self._failure_cooldown = failure_cooldown
        self._fallback_on_failure = fallback_on_failure
        self._cookies: dict[str, str] = {}
        self._failure: Exception | None = None
        self._valid_until = 0.0
        self._lock = asyncio.Lock()
        self._background: asyncio.Task[dict[str, str]] | None = None

    def _current(self) -> dict[str, str]:
        if self._failure is not None and not self._fallback_on_failure:
            raise self._failure
        return self._cookies

    async def get(self) -> dict[str, str]:
        loop = asyncio.get_running_loop()
        if loop.time() < self._valid_until:
            return self._current()

        async with self._lock:
            if loop.time() < self._valid_until:
                return self._current()

            try:
                cookies = await self._authenticate()
            except Exception as exc:
                self._cookies = {}
                self._failure = exc
                self._valid_until = loop.time() + self._failure_cooldown
                if self._fallback_on_failure:
                    return {}
                raise

            self._cookies = cookies
            self._failure = None
            self._valid_until = loop.time() + self._ttl
            return cookies

    @property
    def in_progress(self) -> bool:
        """True while a login runs (foreground ``get`` or background ``refresh``)."""
        background = self._background is not None and not self._background.done()
        return self._lock.locked() or background

    def invalidate(self) -> None:
        """Forget the cached cookies so the next ``get`` logs in again."""
        self._cookies = {}
        self._failure = None
        self._valid_until = 0.0

    def refresh(self) -> asyncio.Task[dict[str, str]]:
        """Log in again in the background; join a login that is already running.

        The task resolves to the new cookies, or ``{}`` if the login failed.
        """
        if self._background is not None and not self._background.done():
            return self._background
        self.invalidate()
        self._background = asyncio.get_running_loop().create_task(self._get_quietly())
        return self._background

    def get_nowait(self) -> dict[str, str]:
        """Return what is cached now; start a login in the background if needed.

        For requests that must not wait minutes for someone to solve a captcha
        (search). A failed background login is swallowed; callers that need the
        error use ``get``.
        """
        loop = asyncio.get_running_loop()
        if loop.time() < self._valid_until:
            return self._current()

        if self._background is None or self._background.done():
            self._background = loop.create_task(self._get_quietly())
        return self._cookies

    async def _get_quietly(self) -> dict[str, str]:
        try:
            return await self.get()
        except Exception:
            return {}
