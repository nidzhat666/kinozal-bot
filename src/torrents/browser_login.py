"""Tracker login through an on-demand Chromium and a native X11 click.

For a login the bot starts Chromium on demand (``browser_runtime``), drives it
over the Chrome DevTools Protocol and fills in the tracker's credentials. A
Cloudflare Turnstile challenge is solved by clicking its checkbox with a real
X11 mouse event (``xdotool``): Cloudflare rejects Playwright's synthetic mouse
clicks on challenge pages, while an XTEST click is accepted. The browser also
needs WebGL enabled (software SwiftShader is enough in the container).

The browser profile is persistent, so a later login usually finds the tracker
cookies already there and finishes in seconds without a challenge.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from torrents.browser_runtime import BrowserRuntime, BrowserStartError
from utilities.logger_utils import get_provider_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from playwright.async_api import Browser, Page, Playwright
    from structlog.stdlib import BoundLogger

    from torrents.session import TrackerSession

_POLL_INTERVAL_SECONDS = 1.0
_STEP_TIMEOUT_SECONDS = 10.0
_CHALLENGE_LOAD_SECONDS = 10.0
_POST_CLICK_WAIT_SECONDS = 5.0
_CLICK_RETRY_GRACE_SECONDS = 12.0
_MAX_CLICKS = 3
_CLICK_OFFSET_X = 21.0
_CLICK_OFFSET_Y = 33.0
_DEFAULT_DISPLAY = ":99"
_XDOTOOL_TIMEOUT_SECONDS = 5.0
_CHALLENGE_HOST = "challenges.cloudflare.com"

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

_READ_STATE_JS = """
() => {
  const password = document.querySelector('input[type="password"]');
  const tokenField = document.querySelector('[name="cf-turnstile-response"]');
  const sitekeyEl = document.querySelector('[data-sitekey]');
  return {
    hasPassword: Boolean(password),
    hasTokenField: Boolean(tokenField),
    tokenValue: tokenField ? tokenField.value : null,
    formSitekey: sitekeyEl ? sitekeyEl.getAttribute('data-sitekey') : null,
    url: window.location.href || '',
  };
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


_browser_lock = asyncio.Lock()


class BrowserLoginError(Exception):
    """The browser login did not finish (timeout, browser unreachable...)."""


class _Page(Protocol):
    async def evaluate(self, expression: str, arg: object = None) -> object: ...


@dataclass(frozen=True, slots=True)
class BrowserLoginSettings:
    profile_dir: str
    timeout_seconds: float
    executable: str = "chromium"
    extra_args: tuple[str, ...] = field(default_factory=tuple)
    cdp_port: int = 9222
    proxy_url: str | None = None
    display: str = _DEFAULT_DISPLAY


def configured_settings() -> BrowserLoginSettings | None:
    """Settings from the environment, or ``None`` when the tools are missing."""
    from bot.config import (
        BROWSER_EXECUTABLE,
        BROWSER_LOGIN_TIMEOUT_SECONDS,
        BROWSER_PROFILE_DIR,
        TRACKER_PROXY_URL,
    )

    if not shutil.which(BROWSER_EXECUTABLE) or not shutil.which("xdotool"):
        return None
    return BrowserLoginSettings(
        profile_dir=BROWSER_PROFILE_DIR,
        timeout_seconds=BROWSER_LOGIN_TIMEOUT_SECONDS,
        executable=BROWSER_EXECUTABLE,
        proxy_url=TRACKER_PROXY_URL,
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


def _parse_window_geometry(output: str) -> tuple[int, int, int, int]:
    """Parse ``xdotool getwindowgeometry --shell`` output for the first window."""
    values: dict[str, str] = {}
    for line in output.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values.setdefault(key.strip(), value.strip())
    try:
        return (
            int(values["X"]),
            int(values["Y"]),
            int(values["WIDTH"]),
            int(values["HEIGHT"]),
        )
    except (KeyError, ValueError) as exc:
        raise BrowserLoginError("Could not determine the Chromium window geometry") from exc


def _click_coordinates(
    *,
    window: tuple[int, int, int, int],
    viewport: tuple[int, int],
    bbox: dict[str, float],
) -> tuple[int, int]:
    """Map the checkbox position inside the viewport to X11 root coordinates."""
    win_x, win_y, win_w, win_h = window
    inner_w, inner_h = viewport
    offset_x = win_w - inner_w
    offset_y = win_h - inner_h
    x = int(win_x + offset_x + bbox["x"] + _CLICK_OFFSET_X)
    y = int(win_y + offset_y + bbox["y"] + _CLICK_OFFSET_Y)
    return x, y


async def _xdotool(
    *args: str,
    display: str = _DEFAULT_DISPLAY,
    capture: bool = False,
) -> str:
    env = {**os.environ, "DISPLAY": display}
    process = await asyncio.create_subprocess_exec(
        "xdotool",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), _XDOTOOL_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        process.kill()
        with contextlib.suppress(Exception):
            await process.wait()
        raise BrowserLoginError("xdotool timed out") from exc
    if process.returncode != 0:
        detail = (stderr or b"").decode(errors="replace").strip()[:200]
        raise BrowserLoginError(f"xdotool {args[0]} failed{f': {detail}' if detail else ''}")
    return (stdout or b"").decode() if capture else ""


async def _navigate_natively(url: str, *, display: str) -> None:
    """Open ``url`` through the browser UI instead of Playwright's page.goto."""
    await _xdotool("key", "ctrl+l", display=display)
    await asyncio.sleep(0.3)
    await _xdotool("type", "--delay", "12", url, display=display)
    await asyncio.sleep(0.2)
    await _xdotool("key", "Return", display=display)


async def _window_geometry(*, display: str) -> tuple[int, int, int, int]:
    output = await _xdotool(
        "search",
        "--onlyvisible",
        "--class",
        "chromium",
        "getwindowgeometry",
        "--shell",
        display=display,
        capture=True,
    )
    return _parse_window_geometry(output)


def _challenge_frame(page: Page) -> object | None:
    for frame in page.frames:
        if _CHALLENGE_HOST in frame.url:
            return frame
    return None


async def _click_turnstile(page: Page, *, display: str) -> bool:
    """Click the Turnstile checkbox with a native X11 click.

    Must be called without evaluating page JavaScript first: reading the
    challenge page's DOM can make Cloudflare reject the verification.
    """
    frame = _challenge_frame(page)
    if frame is None:
        return False
    try:
        element = await frame.frame_element()
        bbox = await element.bounding_box()
    except Exception:
        return False
    if not bbox or bbox.get("width", 0) <= 0 or bbox.get("height", 0) <= 0:
        return False

    viewport = await page.evaluate("({w: innerWidth, h: innerHeight})")
    window = await _window_geometry(display=display)
    x, y = _click_coordinates(
        window=window,
        viewport=(int(viewport["w"]), int(viewport["h"])),
        bbox=bbox,
    )
    await _xdotool("mousemove", str(x - 30), str(y + 5), display=display)
    await asyncio.sleep(0.25)
    await _xdotool("mousemove", str(x), str(y), display=display)
    await asyncio.sleep(0.25)
    await _xdotool("click", "1", display=display)
    return True


async def _fill_credentials(page: _Page, credential_fields: dict[str, str]) -> int:
    try:
        filled = await asyncio.wait_for(
            page.evaluate(_FILL_JS, credential_fields), _STEP_TIMEOUT_SECONDS
        )
    except Exception:
        return 0
    return int(filled) if isinstance(filled, (int, float)) else 0


async def wait_for_login(
    *,
    page: Page,
    read_cookies: Callable[[], Awaitable[list[dict]]],
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    tracker_title: str,
    timeout_seconds: float,
    display: str = _DEFAULT_DISPLAY,
    logger: BoundLogger | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] | None = None,
) -> list[dict]:
    """Wait for the login page, click the Turnstile challenge and submit the form.

    The login page has to be loaded by the caller before this coroutine starts.
    Cloudflare needs a moment to render the challenge before a click registers,
    so the first action is delayed for ``_CHALLENGE_LOAD_SECONDS``.
    """
    logger = logger or get_provider_logger("browser_login").bind(tracker=tracker_title)
    clock = clock or asyncio.get_running_loop().time
    started = clock()
    await sleep(_CHALLENGE_LOAD_SECONDS)

    clicks = 0
    last_click: float | None = None
    filled = False
    submitted = False

    while True:
        if clock() - started >= timeout_seconds:
            raise BrowserLoginError(
                f"{tracker_title}: login was not completed within {int(timeout_seconds)} s"
            )

        has_challenge = _challenge_frame(page) is not None
        if has_challenge:
            if last_click is not None and clock() - last_click < _CLICK_RETRY_GRACE_SECONDS:
                await sleep(_POLL_INTERVAL_SECONDS)
                continue
            if clicks >= _MAX_CLICKS:
                raise BrowserLoginError(
                    f"{tracker_title}: Cloudflare challenge was not solved after {_MAX_CLICKS} clicks"
                )
            clicked = await _click_turnstile(page, display=display)
            if clicked:
                clicks += 1
                last_click = clock()
                logger.info("Turnstile challenge clicked", attempt=clicks)
                await sleep(_POST_CLICK_WAIT_SECONDS)
            else:
                await sleep(_POLL_INTERVAL_SECONDS)
            continue

        cookies = await asyncio.wait_for(read_cookies(), _STEP_TIMEOUT_SECONDS)
        if _matching(cookies, success_cookie_names):
            return cookies

        try:
            state = await asyncio.wait_for(page.evaluate(_READ_STATE_JS), _STEP_TIMEOUT_SECONDS)
        except Exception:
            await sleep(_POLL_INTERVAL_SECONDS)
            continue
        if not isinstance(state, dict):
            await sleep(_POLL_INTERVAL_SECONDS)
            continue

        if state.get("hasPassword"):
            if not filled:
                await _fill_credentials(page, credential_fields)
                filled = True
                await sleep(0.5)
            if not submitted:
                try:
                    submit_state = await asyncio.wait_for(
                        page.evaluate(_SUBMIT_WHEN_READY_JS), _STEP_TIMEOUT_SECONDS
                    )
                except Exception:
                    submit_state = "navigating"
                logger.info("Login form submit", result=submit_state)
                # Submit at most once: a rejected login re-renders the form, and
                # looping on it could lock the account.
                submitted = submit_state == "submitted"
                if submitted:
                    await sleep(_POLL_INTERVAL_SECONDS)
                    continue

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
    # One login at a time: a single Chromium profile and CDP port are shared by
    # all trackers.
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
        proxy_url=settings.proxy_url,
        extra_args=settings.extra_args,
        cdp_port=settings.cdp_port,
        display=settings.display,
    )
    try:
        async with runtime, async_playwright() as playwright:
            browser = await _connect(playwright, runtime.cdp_url)
            try:
                return await _drive(
                    browser,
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

    # The default about:blank tab is already focused and sits in a stable
    # window; reusing it avoids an extra tab and keeps xdotool coordinates
    # predictable.
    page = context.pages[0] if context.pages else await context.new_page()
    await _navigate_natively(login_url, display=settings.display)

    cookies = await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields=credential_fields,
        success_cookie_names=success_cookie_names,
        tracker_title=tracker_title,
        timeout_seconds=settings.timeout_seconds,
        display=settings.display,
        logger=logger,
    )
    user_agent = await _user_agent(browser)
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
