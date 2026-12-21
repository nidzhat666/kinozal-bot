"""Tracker login through an on-demand Chromium and 2captcha.

For a login the bot starts Chromium on demand (``browser_runtime``), drives it
over the Chrome DevTools Protocol, opens the tracker's login page and fills in
the credentials. A Cloudflare Turnstile challenge is solved by 2captcha using
the bot's own proxy, so the solver, the browser and ``httpx`` share the same IP.
The returned token is passed to the page callback and the resulting cookies and
User-Agent are copied into the ``TrackerSession``.

The browser profile is persistent, so a later login usually finds the tracker
cookies already there and finishes in seconds without a paid solve.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from services.captcha_services import CaptchaError, TwoCaptchaClient
from torrents.browser_runtime import BrowserRuntime, BrowserStartError
from utilities.logger_utils import get_provider_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from playwright.async_api import Browser, Playwright
    from structlog.stdlib import BoundLogger

    from services.captcha_services import CaptchaSolution
    from torrents.session import TrackerSession

_POLL_INTERVAL_SECONDS = 2.0
_STEP_TIMEOUT_SECONDS = 10.0
_MAX_SOLVES = 2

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

_TURNSTILE_HOOK_JS = """
(() => {
  if (window.__trackerTurnstileHookInstalled) return;
  window.__trackerTurnstileHookInstalled = true;
  window.__trackerTurnstile = null;
  window.__trackerTurnstileCallback = null;
  const attach = () => {
    if (!window.turnstile || window.turnstile.__trackerHooked) return false;
    window.turnstile.render = (container, options) => {
      const opts = options || {};
      window.__trackerTurnstile = {
        sitekey: opts.sitekey || null,
        action: opts.action || null,
        cdata: opts.cData || null,
        pagedata: opts.chlPageData || null,
        url: window.location.href || null,
      };
      window.__trackerTurnstileCallback =
        typeof opts.callback === "function" ? opts.callback : null;
      return "tracker-turnstile-held";
    };
    window.turnstile.__trackerHooked = true;
    return true;
  };
  const timer = setInterval(() => {
    if (attach()) clearInterval(timer);
  }, 10);
})();
"""

_READ_STATE_JS = """
() => {
  const challenge = window.__trackerTurnstile || null;
  const password = document.querySelector('input[type="password"]');
  const tokenField = document.querySelector('[name="cf-turnstile-response"]');
  const sitekeyEl = document.querySelector('[data-sitekey]');
  return {
    challenge: challenge,
    hasPassword: Boolean(password),
    hasTokenField: Boolean(tokenField),
    tokenValue: tokenField ? tokenField.value : null,
    formSitekey: sitekeyEl ? sitekeyEl.getAttribute('data-sitekey') : null,
    url: window.location.href || '',
    timeOrigin: window.performance ? window.performance.timeOrigin : 0,
  };
}
"""

_APPLY_TOKEN_JS = """
(token) => {
  const callback = window.__trackerTurnstileCallback;
  window.__trackerTurnstile = null;
  window.__trackerTurnstileCallback = null;
  let callbackCalled = false;
  if (typeof callback === "function") {
    try {
      callback(token);
      callbackCalled = true;
    } catch (error) {
      callbackCalled = false;
    }
  }
  const fields = document.querySelectorAll('[name="cf-turnstile-response"]');
  for (const input of fields) {
    if (!input.value) {
      input.value = token;
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }
  return callbackCalled;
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
    """The browser login did not finish (timeout, captcha error, browser unreachable...)."""


class _Page(Protocol):
    async def goto(self, url: str, **kwargs: object) -> object: ...
    async def evaluate(self, expression: str, arg: object = None) -> object: ...
    async def bring_to_front(self) -> None: ...


class _TurnstileSolver(Protocol):
    async def solve_turnstile(
        self,
        *,
        sitekey: str,
        page_url: str,
        action: str | None = None,
        cdata: str | None = None,
        pagedata: str | None = None,
        user_agent: str | None = None,
    ) -> CaptchaSolution: ...

    async def report_bad(self, task_id: str) -> None: ...


_browser_lock = asyncio.Lock()


@dataclass(frozen=True, slots=True)
class BrowserLoginSettings:
    profile_dir: str
    timeout_seconds: float
    executable: str = "chromium"
    extra_args: tuple[str, ...] = field(default_factory=tuple)
    cdp_port: int = 9222
    proxy_url: str | None = None
    twocaptcha_api_key: str | None = None
    twocaptcha_proxy_url: str | None = None
    twocaptcha_timeout_seconds: float = 180.0
    twocaptcha_poll_interval_seconds: float = 5.0


def configured_settings() -> BrowserLoginSettings | None:
    """Settings from the environment, or ``None`` when no Chromium is installed."""
    from bot.config import (
        BROWSER_EXECUTABLE,
        BROWSER_LOGIN_TIMEOUT_SECONDS,
        BROWSER_PROFILE_DIR,
        TRACKER_PROXY_URL,
        TWOCAPTCHA_API_KEY,
        TWOCAPTCHA_POLL_INTERVAL_SECONDS,
        TWOCAPTCHA_PROXY_URL,
        TWOCAPTCHA_TIMEOUT_SECONDS,
    )

    if not shutil.which(BROWSER_EXECUTABLE):
        return None
    return BrowserLoginSettings(
        profile_dir=BROWSER_PROFILE_DIR,
        timeout_seconds=BROWSER_LOGIN_TIMEOUT_SECONDS,
        executable=BROWSER_EXECUTABLE,
        proxy_url=TRACKER_PROXY_URL,
        twocaptcha_api_key=TWOCAPTCHA_API_KEY,
        twocaptcha_proxy_url=TWOCAPTCHA_PROXY_URL,
        twocaptcha_timeout_seconds=TWOCAPTCHA_TIMEOUT_SECONDS,
        twocaptcha_poll_interval_seconds=TWOCAPTCHA_POLL_INTERVAL_SECONDS,
    )


def _create_solver(settings: BrowserLoginSettings) -> TwoCaptchaClient | None:
    if not settings.twocaptcha_api_key:
        return None
    return TwoCaptchaClient(
        settings.twocaptcha_api_key,
        proxy_url=settings.twocaptcha_proxy_url,
        timeout_seconds=settings.twocaptcha_timeout_seconds,
        poll_interval_seconds=settings.twocaptcha_poll_interval_seconds,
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


def _challenge_signature(challenge: dict, time_origin: object) -> tuple[object, ...]:
    return (
        challenge.get("sitekey"),
        challenge.get("action"),
        challenge.get("cdata"),
        challenge.get("pagedata"),
        challenge.get("url"),
        time_origin,
    )


async def _read_state(page: _Page) -> dict:
    try:
        state = await asyncio.wait_for(page.evaluate(_READ_STATE_JS), _STEP_TIMEOUT_SECONDS)
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


async def _solve_challenge(
    *,
    page: _Page,
    challenge: dict,
    solver: _TurnstileSolver | None,
    set_user_agent: Callable[[str], Awaitable[None]] | None,
    tracker_title: str,
    logger: BoundLogger,
) -> CaptchaSolution:
    sitekey = challenge.get("sitekey")
    if not sitekey:
        raise BrowserLoginError(f"{tracker_title}: Turnstile challenge has no sitekey")
    if solver is None:
        raise BrowserLoginError(
            f"{tracker_title}: Cloudflare Turnstile requires TWOCAPTCHA_API_KEY"
        )

    try:
        solution = await solver.solve_turnstile(
            sitekey=str(sitekey),
            page_url=str(challenge.get("url") or ""),
            action=challenge.get("action"),
            cdata=challenge.get("cdata"),
            pagedata=challenge.get("pagedata"),
        )
    except CaptchaError as exc:
        raise BrowserLoginError(f"{tracker_title}: {exc}") from exc

    if solution.user_agent and set_user_agent is not None:
        try:
            await set_user_agent(solution.user_agent)
        except Exception as exc:
            raise BrowserLoginError(f"{tracker_title}: failed to set User-Agent: {exc}") from exc

    # Passing the token to the page callback may navigate, destroying the
    # execution context; that is expected and the next poll sees the new page.
    with contextlib.suppress(Exception):
        await asyncio.wait_for(
            page.evaluate(_APPLY_TOKEN_JS, solution.token),
            _STEP_TIMEOUT_SECONDS,
        )

    logger.info("Turnstile solved", cost=solution.cost, task_id=solution.task_id)
    return solution


async def wait_for_login(
    *,
    page: _Page,
    read_cookies: Callable[[], Awaitable[list[dict]]],
    credential_fields: dict[str, str],
    success_cookie_names: tuple[str, ...],
    tracker_title: str,
    timeout_seconds: float,
    solver: _TurnstileSolver | None = None,
    set_user_agent: Callable[[str], Awaitable[None]] | None = None,
    max_solves: int = _MAX_SOLVES,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] | None = None,
) -> list[dict]:
    """Poll the page until the tracker issues its auth cookies.

    Solves a Cloudflare Turnstile challenge with the configured solver, applies
    the returned token and User-Agent, then fills and submits the login form
    once the form is visible.
    """
    logger = get_provider_logger("browser_login").bind(tracker=tracker_title)
    clock = clock or asyncio.get_running_loop().time
    started = clock()
    solves = 0
    submitted = False
    solved_challenges: set[tuple[object, ...]] = set()

    while True:
        cookies = await asyncio.wait_for(read_cookies(), _STEP_TIMEOUT_SECONDS)
        if _matching(cookies, success_cookie_names):
            return cookies

        if clock() - started >= timeout_seconds:
            raise BrowserLoginError(
                f"{tracker_title}: login was not completed within {int(timeout_seconds)} s"
            )

        state = await _read_state(page)
        time_origin = state.get("timeOrigin")
        challenge = state.get("challenge")
        if not isinstance(challenge, dict) or not challenge.get("sitekey"):
            form_sitekey = state.get("formSitekey")
            if form_sitekey:
                challenge = {
                    "sitekey": form_sitekey,
                    "url": state.get("url"),
                    "action": None,
                    "cdata": None,
                    "pagedata": None,
                }
            else:
                challenge = None

        has_password = bool(state.get("hasPassword"))
        has_token_field = bool(state.get("hasTokenField"))
        token_value = state.get("tokenValue")

        if has_password:
            await _fill_credentials(page, credential_fields)
            needs_form_solve = has_token_field and not token_value
            if needs_form_solve and challenge is not None:
                signature = _challenge_signature(challenge, time_origin)
                if signature not in solved_challenges:
                    if solves >= max_solves:
                        raise BrowserLoginError(
                            f"{tracker_title}: Turnstile was not accepted after {max_solves} solves"
                        )
                    await _solve_challenge(
                        page=page,
                        challenge=challenge,
                        solver=solver,
                        set_user_agent=set_user_agent,
                        tracker_title=tracker_title,
                        logger=logger,
                    )
                    solved_challenges.add(signature)
                    solves += 1
                    await sleep(_POLL_INTERVAL_SECONDS)
                    continue
            elif not needs_form_solve and not submitted:
                try:
                    submit_state = await asyncio.wait_for(
                        page.evaluate(_SUBMIT_WHEN_READY_JS), _STEP_TIMEOUT_SECONDS
                    )
                except Exception:
                    submit_state = "navigating"
                # Submit at most once: a rejected login re-renders the form, and
                # looping on it could lock the account.
                submitted = submit_state == "submitted"
        elif challenge is not None:
            signature = _challenge_signature(challenge, time_origin)
            if signature not in solved_challenges:
                if solves >= max_solves:
                    raise BrowserLoginError(
                        f"{tracker_title}: Cloudflare challenge was not cleared after "
                        f"{max_solves} solves"
                    )
                await _solve_challenge(
                    page=page,
                    challenge=challenge,
                    solver=solver,
                    set_user_agent=set_user_agent,
                    tracker_title=tracker_title,
                    logger=logger,
                )
                solved_challenges.add(signature)
                solves += 1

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
    solver = _create_solver(settings)

    runtime = BrowserRuntime(
        profile_dir=settings.profile_dir,
        executable=settings.executable,
        proxy_url=settings.proxy_url,
        extra_args=settings.extra_args,
        cdp_port=settings.cdp_port,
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
                    solver=solver,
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
    solver: _TurnstileSolver | None,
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
    cdp = await context.new_cdp_session(page)
    await page.add_init_script(_TURNSTILE_HOOK_JS)

    async def set_user_agent(user_agent: str) -> None:
        await cdp.send("Emulation.setUserAgentOverride", {"userAgent": user_agent})

    try:
        await page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as exc:
        # A Cloudflare interstitial may keep the page "loading"; the challenge
        # hook and the login loop still see it.
        logger.warning("Login page did not settle", error_message=str(exc))
    await page.bring_to_front()

    cookies = await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields=credential_fields,
        success_cookie_names=success_cookie_names,
        tracker_title=tracker_title,
        timeout_seconds=settings.timeout_seconds,
        solver=solver,
        set_user_agent=set_user_agent,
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
