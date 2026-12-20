"""Human-in-the-loop tracker login through a Chromium shown over noVNC.

For a login the bot starts Chromium on demand (``browser_runtime``), drives it
over the Chrome DevTools Protocol, opens the tracker's login page and fills in
the credentials. If the tracker does not let it in on its own, it starts the
noVNC viewer and sends the owner a link. The owner solves the captcha; the bot
notices the authentication cookies, copies them into the ``TrackerSession``
and shuts the browser down.

The browser profile is persistent, so a later login usually finds the tracker
cookies already there and finishes in seconds without bothering anyone.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from torrents.browser_runtime import BrowserRuntime, BrowserStartError
from utilities.logger_utils import get_provider_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from playwright.async_api import Browser, Playwright
    from structlog.stdlib import BoundLogger

    from torrents.session import TrackerSession

_POLL_INTERVAL_SECONDS = 2.0
# Give a plain login (no captcha shown) a moment before pinging the owner.
_SILENT_GRACE_SECONDS = 6.0

_STEP_TIMEOUT_SECONDS = 10.0

_FILL_JS = """
(fields) => {
  let filled = 0;
  for (const [name, value] of Object.entries(fields)) {
    const input = document.querySelector(`input[name="${name}"]`);
    if (!input || input.value) continue;
    input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    filled += 1;
  }
  return filled;
}
"""

_SUBMIT_WHEN_READY_JS = """
() => {
  const password = document.querySelector('input[type="password"]');
  if (!password || !password.form) return "no-form";
  if (!password.value) return "empty";
  const form = password.form;
  const token = form.querySelector('[name="cf-turnstile-response"]')
    || document.querySelector('[name="cf-turnstile-response"]');
  if (token && !token.value) return "captcha";
  const button = form.querySelector('[type="submit"]');
  form.requestSubmit(button || undefined);
  return "submitted";
}
"""


class BrowserLoginError(Exception):
    """The browser login did not finish (timeout, browser unreachable...)."""


class _Page(Protocol):
    async def goto(self, url: str, **kwargs: object) -> object: ...
    async def evaluate(self, expression: str, arg: object = None) -> object: ...
    async def bring_to_front(self) -> None: ...
    async def close(self) -> None: ...
    def locator(self, selector: str) -> object: ...


_notifier: Callable[[str], Awaitable[None]] | None = None
_browser_lock = asyncio.Lock()


def set_login_notifier(notifier: Callable[[str], Awaitable[None]] | None) -> None:
    """Register how the owner is told to open noVNC (set by ``bot.main``)."""
    global _notifier
    _notifier = notifier


async def _notify(text: str) -> None:
    logger = get_provider_logger("browser_login")
    if _notifier is None:
        logger.warning("No login notifier configured", text=text)
        return
    try:
        await _notifier(text)
    except Exception as exc:
        logger.error("Failed to send login notification", error_message=str(exc), exc_info=True)


@dataclass(frozen=True, slots=True)
class BrowserLoginSettings:
    profile_dir: str
    novnc_url: str | None
    timeout_seconds: float
    executable: str = "chromium"
    vnc_password: str | None = None
    extra_args: tuple[str, ...] = field(default_factory=tuple)
    cdp_port: int = 9222


def configured_settings() -> BrowserLoginSettings | None:
    """Settings from the environment, or ``None`` when no Chromium is installed."""
    from bot.config import (
        BROWSER_EXECUTABLE,
        BROWSER_LOGIN_TIMEOUT_SECONDS,
        BROWSER_PROFILE_DIR,
        NOVNC_PUBLIC_URL,
        VNC_PASSWORD,
    )

    if not shutil.which(BROWSER_EXECUTABLE):
        return None
    return BrowserLoginSettings(
        profile_dir=BROWSER_PROFILE_DIR,
        novnc_url=NOVNC_PUBLIC_URL,
        timeout_seconds=BROWSER_LOGIN_TIMEOUT_SECONDS,
        executable=BROWSER_EXECUTABLE,
        vnc_password=VNC_PASSWORD,
    )


def _cookie_matches_host(domain: str, host: str) -> bool:
    domain = domain.lstrip(".")
    return host == domain or host.endswith(f".{domain}")


def _matching(cookies: list[dict], names: tuple[str, ...]) -> bool:
    present = {cookie["name"] for cookie in cookies if cookie.get("value")}
    return all(name in present for name in names)


def _adopt(session: TrackerSession, cookies: list[dict], user_agent: str | None) -> dict[str, str]:
    for cookie in cookies:
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain", ""),
            path=cookie.get("path", "/"),
        )
    if user_agent:
        # cf_clearance is bound to the User-Agent that earned it.
        session.user_agent = user_agent
    return session.cookie_dict()


async def _fill_credentials(page: _Page, credential_fields: dict[str, str]) -> None:
    # Set the values from JS: Playwright's fill() waits for animation frames,
    # which Chromium does not draw for a window it thinks is hidden (Xvfb, no
    # window manager), so it hung until its timeout and left the form empty.
    try:
        await asyncio.wait_for(page.evaluate(_FILL_JS, credential_fields), _STEP_TIMEOUT_SECONDS)
    except Exception:  # the page may navigate under us; retried next tick
        return


async def wait_for_login(
    *,
    page: _Page,
    read_cookies: Callable[[], Awaitable[list[dict]]],
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    tracker_title: str,
    novnc_url: str | None,
    timeout_seconds: float,
    on_human_needed: Callable[[], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] | None = None,
) -> list[dict]:
    """Poll the page until the tracker issues its auth cookies.

    Fills in the credentials whenever the form shows up (also after a
    Cloudflare interstitial), submits the form once on its own when the captcha
    is solved, and pings the owner if that is not enough.
    """
    clock = clock or asyncio.get_running_loop().time
    started = clock()
    auto_submitted = False
    notified = False

    while True:
        cookies = await asyncio.wait_for(read_cookies(), _STEP_TIMEOUT_SECONDS)
        if _matching(cookies, success_cookie_names):
            return cookies

        elapsed = clock() - started
        if elapsed >= timeout_seconds:
            raise BrowserLoginError(
                f"{tracker_title}: captcha was not solved within {int(timeout_seconds)} s"
            )

        await _fill_credentials(page, credential_fields)
        if not auto_submitted:
            try:
                state = await asyncio.wait_for(
                    page.evaluate(_SUBMIT_WHEN_READY_JS), _STEP_TIMEOUT_SECONDS
                )
            except Exception:
                state = "navigating"
            # Submit at most once: a rejected login re-renders the form, and
            # looping on it could lock the account.
            auto_submitted = state == "submitted"

        if not notified and elapsed >= _SILENT_GRACE_SECONDS:
            notified = True
            if on_human_needed is not None:
                await on_human_needed()
            minutes = max(1, int(timeout_seconds // 60))
            link = novnc_url or "(NOVNC_PUBLIC_URL не задан)"
            await _notify(
                f"🔐 {tracker_title} просит капчу.\n\n"
                f"Открой {link}\n"
                "и пройди проверку: логин и пароль уже введены, форма отправится сама "
                "(или нажми «Вход»).\n\n"
                f"Жду {minutes} мин, потом продолжу."
            )

        await sleep(_POLL_INTERVAL_SECONDS)


async def login_in_browser(
    *,
    settings: BrowserLoginSettings,
    session: TrackerSession,
    tracker_title: str,
    base_url: str,
    login_url: str,
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    fresh: bool = False,
) -> dict[str, str]:
    """Log in through an on-demand browser and copy its cookies into ``session``.

    With ``fresh`` the tracker's cookies are wiped from the browser first, for
    when the bot found that the stored ones no longer work.
    """
    # One login at a time: noVNC shows a single window, so a second tracker's
    # tab would hide behind the first. The next one starts (and pings) after.
    async with _browser_lock:
        return await _login_in_browser(
            settings=settings,
            session=session,
            tracker_title=tracker_title,
            base_url=base_url,
            login_url=login_url,
            credential_fields=credential_fields,
            success_cookie_names=success_cookie_names,
            fresh=fresh,
        )


async def _login_in_browser(
    *,
    settings: BrowserLoginSettings,
    session: TrackerSession,
    tracker_title: str,
    base_url: str,
    login_url: str,
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    fresh: bool,
) -> dict[str, str]:
    from playwright.async_api import async_playwright

    logger = get_provider_logger("browser_login").bind(tracker=tracker_title)
    host = urlsplit(base_url).hostname or ""

    runtime = BrowserRuntime(
        profile_dir=settings.profile_dir,
        executable=settings.executable,
        vnc_password=settings.vnc_password,
        extra_args=settings.extra_args,
        cdp_port=settings.cdp_port,
    )
    try:
        async with runtime, async_playwright() as playwright:
            browser = await _connect(playwright, runtime.cdp_url)
            try:
                return await _drive(
                    browser,
                    runtime=runtime,
                    settings=settings,
                    session=session,
                    tracker_title=tracker_title,
                    host=host,
                    login_url=login_url,
                    credential_fields=credential_fields,
                    success_cookie_names=success_cookie_names,
                    fresh=fresh,
                    logger=logger,
                )
            finally:
                # Close Chromium from inside so the cookies are written to disk.
                await _close_browser(browser)
    except BrowserStartError as exc:
        raise BrowserLoginError(f"Browser did not start: {exc}") from exc


async def _drive(
    browser: Browser,
    *,
    runtime: BrowserRuntime,
    settings: BrowserLoginSettings,
    session: TrackerSession,
    tracker_title: str,
    host: str,
    login_url: str,
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    fresh: bool,
    logger: BoundLogger,
) -> dict[str, str]:
    context = browser.contexts[0] if browser.contexts else await browser.new_context()

    async def read_cookies() -> list[dict]:
        # All of the tracker's cookies, whatever their path: RuTracker sets
        # bb_session on /forum/, which cookies(base_url) would skip.
        return [
            cookie
            for cookie in await context.cookies()
            if _cookie_matches_host(cookie.get("domain", ""), host)
        ]

    if fresh:
        await context.clear_cookies(domain=host)
        await context.clear_cookies(domain=f".{host}")
    else:
        stored = await read_cookies()
        if _matching(stored, success_cookie_names):
            logger.info("Reusing tracker cookies from the browser profile")
            return _adopt(session, stored, await _user_agent(browser))

    page = await context.new_page()
    try:
        await page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as exc:
        # A Cloudflare interstitial may keep the page "loading"; the owner can
        # still deal with it over noVNC.
        logger.warning("Login page did not settle", error_message=str(exc))
    await page.bring_to_front()

    cookies = await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields=credential_fields,
        success_cookie_names=success_cookie_names,
        tracker_title=tracker_title,
        novnc_url=settings.novnc_url,
        timeout_seconds=settings.timeout_seconds,
        on_human_needed=runtime.start_viewer,
    )
    user_agent = await page.evaluate("navigator.userAgent")
    logger.info("Browser login succeeded")
    return _adopt(session, cookies, user_agent)


async def _connect(playwright: Playwright, cdp_url: str) -> Browser:
    # DevTools answers before the browser can manage contexts; connecting in
    # that window fails with "Browser context management is not supported".
    for attempt in range(20):
        try:
            return await playwright.chromium.connect_over_cdp(cdp_url, timeout=15_000)
        except Exception:
            if attempt == 19:
                raise
            await asyncio.sleep(0.5)
    raise AssertionError("unreachable")


async def _close_browser(browser: Browser) -> None:
    try:
        cdp = await browser.new_browser_cdp_session()
        await asyncio.wait_for(cdp.send("Browser.close"), _STEP_TIMEOUT_SECONDS)
    except Exception:  # BrowserRuntime.stop() terminates it anyway
        return


async def _user_agent(browser: Browser) -> str | None:
    try:
        session = await browser.new_browser_cdp_session()
        info = await session.send("Browser.getVersion")
        await session.detach()
    except Exception:
        return None
    return info.get("userAgent")
