"""Tests for the automated X11 browser login loop and the auth cache."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from torrents import browser_login
from torrents.auth_cache import CachedAuth
from torrents.browser_login import BrowserLoginError, login_in_browser, wait_for_login


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakePage:
    def __init__(self, state: dict) -> None:
        self.state = state
        self.frames: list[SimpleNamespace] = []
        self.values: dict[str, str] = {}
        self.submits = 0

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is browser_login._FILL_JS:
            for name, value in arg.items():
                self.values.setdefault(name, value)
            return len(arg)
        if expression is browser_login._READ_STATE_JS:
            return dict(self.state)
        if expression is browser_login._SUBMIT_WHEN_READY_JS:
            if (
                self.state.get("hasPassword")
                and self.state.get("hasTokenField")
                and not self.state.get("tokenValue")
            ):
                return "captcha"
            self.submits += 1
            self.state = {**self.state, "submitted": True}
            return "submitted"
        raise AssertionError(f"unexpected script: {expression[:40]}")


def _challenge() -> SimpleNamespace:
    return SimpleNamespace(
        url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/turnstile"
    )


async def _run(
    page: FakePage,
    *,
    success_after_submit: bool = True,
    clock: Clock | None = None,
    timeout: float = 120,
):
    clock = clock or Clock()

    async def read_cookies() -> list[dict]:
        if success_after_submit and page.state.get("submitted"):
            return [{"name": "uid", "value": "1"}, {"name": "pass", "value": "x"}]
        return []

    return await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields={"username": "u", "password": "p"},
        success_cookie_names=("uid", "pass"),
        tracker_title="Kinozal",
        timeout_seconds=timeout,
        display=":99",
        sleep=clock.sleep,
        clock=clock,
    )


@pytest.mark.asyncio
async def test_login_form_is_filled_and_submitted():
    page = FakePage({"hasPassword": True, "hasTokenField": False, "tokenValue": None})

    cookies = await _run(page)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert page.values == {"username": "u", "password": "p"}
    assert page.submits == 1


@pytest.mark.asyncio
async def test_cloudflare_challenge_is_clicked_then_form_submitted(monkeypatch):
    page = FakePage({"hasPassword": False, "hasTokenField": False, "tokenValue": None})
    page.frames = [_challenge()]
    clicks: list[str] = []

    async def fake_click(_page, *, display):
        clicks.append(display)
        page.frames = []
        page.state = {**page.state, "hasPassword": True}
        return True

    monkeypatch.setattr(browser_login, "_click_turnstile", fake_click)

    cookies = await _run(page)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert clicks == [":99"]
    assert page.values == {"username": "u", "password": "p"}
    assert page.submits == 1


@pytest.mark.asyncio
async def test_challenge_gives_up_after_max_clicks(monkeypatch):
    page = FakePage({"hasPassword": False, "hasTokenField": False, "tokenValue": None})
    page.frames = [_challenge()]
    clicks = 0

    async def fake_click(_page, *, display):
        nonlocal clicks
        clicks += 1
        return True

    monkeypatch.setattr(browser_login, "_click_turnstile", fake_click)

    with pytest.raises(BrowserLoginError, match="after 3 clicks"):
        await _run(page, timeout=120)

    assert clicks == 3


@pytest.mark.asyncio
async def test_rejected_login_submits_only_once():
    page = FakePage({"hasPassword": True, "hasTokenField": False, "tokenValue": None})

    with pytest.raises(BrowserLoginError, match="not completed"):
        await _run(page, success_after_submit=False, timeout=20)

    assert page.submits == 1


@pytest.mark.asyncio
async def test_timeout_raises():
    page = FakePage({"hasPassword": False, "hasTokenField": False, "tokenValue": None})

    with pytest.raises(BrowserLoginError, match="not completed"):
        await _run(page, timeout=10)


def test_click_coordinates_include_chrome_and_infobar():
    window = (0, 0, 1279, 899)
    bbox = {"x": 191.5, "y": 304.0, "width": 300.0, "height": 65.0}

    # With the --no-sandbox warning infobar the viewport is 88px shorter.
    assert browser_login._click_coordinates(window=window, viewport=(1279, 756), bbox=bbox) == (
        212,
        480,
    )
    assert browser_login._click_coordinates(window=window, viewport=(1279, 812), bbox=bbox) == (
        212,
        424,
    )


def test_parse_window_geometry():
    output = "WINDOW=1\nX=10\nY=20\nWIDTH=1280\nHEIGHT=900\nSCREEN=0\n"

    assert browser_login._parse_window_geometry(output) == (10, 20, 1280, 900)

    with pytest.raises(BrowserLoginError, match="geometry"):
        browser_login._parse_window_geometry("WINDOW=1\n")


def test_cookie_host_matching():
    assert browser_login._cookie_matches_host(".rutracker.org", "rutracker.org")
    assert browser_login._cookie_matches_host("rutracker.org", "rutracker.org")
    assert browser_login._cookie_matches_host(".kinozal.guru", "kinozal.guru")
    assert not browser_login._cookie_matches_host(".evil-rutracker.org", "rutracker.org")
    assert not browser_login._cookie_matches_host("other.org", "rutracker.org")


def test_adopt_copies_cookies_and_user_agent():
    class Session:
        def __init__(self) -> None:
            import httpx

            self.cookies = httpx.Cookies()
            self.user_agent = "old"

        def cookie_dict(self) -> dict[str, str]:
            return {c.name: c.value for c in self.cookies.jar}

    session = Session()
    result = browser_login._adopt(
        session,
        [
            {"name": "bb_session", "value": "s", "domain": ".rutracker.org", "path": "/"},
            {"name": "cf_clearance", "value": "c", "domain": ".rutracker.org", "path": "/"},
        ],
        "Browser/1.0",
    )

    assert result == {"bb_session": "s", "cf_clearance": "c"}
    assert session.user_agent == "Browser/1.0"


@pytest.mark.asyncio
async def test_get_nowait_returns_guest_and_logs_in_once_in_background():
    calls = 0
    release = asyncio.Event()

    async def login() -> dict[str, str]:
        nonlocal calls
        calls += 1
        await release.wait()
        return {"bb_session": "s"}

    auth = CachedAuth(login, ttl=60, failure_cooldown=60, fallback_on_failure=True)

    assert auth.get_nowait() == {}
    assert auth.get_nowait() == {}
    release.set()
    assert await auth.get() == {"bb_session": "s"}
    assert auth.get_nowait() == {"bb_session": "s"}
    assert calls == 1


@pytest.mark.asyncio
async def test_invalidate_forces_new_login():
    calls = 0

    async def login() -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"bb_session": str(calls)}

    auth = CachedAuth(login, ttl=60, failure_cooldown=60, fallback_on_failure=True)
    assert await auth.get() == {"bb_session": "1"}
    auth.invalidate()
    assert await auth.get() == {"bb_session": "2"}


@pytest.mark.asyncio
async def test_browser_logins_run_one_at_a_time(monkeypatch):
    active = 0
    peak = 0

    async def fake_login(**_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {}

    monkeypatch.setattr(browser_login, "_login_in_browser", fake_login)
    settings = browser_login.BrowserLoginSettings(profile_dir="/tmp/x", timeout_seconds=1)
    kwargs = {
        "settings": settings,
        "session": None,
        "base_url": "https://a",
        "login_url": "https://a/login",
        "credential_fields": {},
        "success_cookie_names": ("x",),
    }
    await asyncio.gather(
        login_in_browser(tracker_title="A", **kwargs),
        login_in_browser(tracker_title="B", **kwargs),
    )
    assert peak == 1
