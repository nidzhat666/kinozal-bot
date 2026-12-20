"""Tests for the noVNC browser login loop and the auth cache around it."""

from __future__ import annotations

import asyncio

import pytest

from torrents import browser_login
from torrents.auth_cache import CachedAuth
from torrents.browser_login import BrowserLoginError, resolve_cdp_endpoint, wait_for_login


class FakeField:
    def __init__(self, page: FakePage, name: str) -> None:
        self._page = page
        self._name = name

    @property
    def first(self) -> FakeField:
        return self

    async def count(self) -> int:
        return 1 if self._page.form_visible else 0

    async def input_value(self) -> str:
        return self._page.values.get(self._name, "")

    async def fill(self, value: str) -> None:
        self._page.values[self._name] = value


class FakePage:
    def __init__(self, *, captcha_states: list[str]) -> None:
        self.form_visible = True
        self.values: dict[str, str] = {}
        self._states = captcha_states
        self.submits = 0

    def locator(self, selector: str) -> FakeField:
        return FakeField(self, selector.split('"')[1])

    async def evaluate(self, _expression: str, arg: object = None) -> object:
        if isinstance(arg, dict):  # _FILL_JS
            for name, value in arg.items():
                self.values.setdefault(name, value)
            return len(arg)
        state = self._states.pop(0) if self._states else "captcha"
        if state == "submitted":
            self.submits += 1
        return state


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def notices(monkeypatch):
    sent: list[str] = []

    async def notifier(text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(browser_login, "_notifier", notifier)
    return sent


async def _run(page: FakePage, cookie_after_tick: int | None, clock: Clock, timeout: float = 600):
    ticks = 0

    async def read_cookies() -> list[dict]:
        nonlocal ticks
        ticks += 1
        if cookie_after_tick is not None and ticks > cookie_after_tick:
            return [{"name": "uid", "value": "1"}, {"name": "pass", "value": "x"}]
        return []

    return await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields={"username": "u", "password": "p"},
        success_cookie_names=("uid", "pass"),
        tracker_title="Kinozal",
        novnc_url="https://vnc.example/vnc.html",
        timeout_seconds=timeout,
        sleep=clock.sleep,
        clock=clock,
    )


@pytest.mark.asyncio
async def test_login_without_captcha_does_not_ping_owner(notices):
    page = FakePage(captcha_states=["submitted"])
    clock = Clock()

    cookies = await _run(page, cookie_after_tick=1, clock=clock)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert page.values == {"username": "u", "password": "p"}
    assert notices == []


@pytest.mark.asyncio
async def test_captcha_pings_owner_once_and_submits_once(notices):
    # Captcha unsolved for a while, then solved (submitted), then the tracker
    # re-renders the form (e.g. a rejected attempt) and reports "submitted" again.
    page = FakePage(captcha_states=["captcha"] * 5 + ["submitted", "submitted", "submitted"])
    clock = Clock()

    await _run(page, cookie_after_tick=20, clock=clock)

    assert page.submits == 1
    assert len(notices) == 1
    assert "https://vnc.example/vnc.html" in notices[0]


@pytest.mark.asyncio
async def test_timeout_raises(notices):
    page = FakePage(captcha_states=[])
    clock = Clock()

    with pytest.raises(BrowserLoginError, match="not solved"):
        await _run(page, cookie_after_tick=None, clock=clock, timeout=30)
    assert len(notices) == 1


@pytest.mark.asyncio
async def test_resolve_cdp_endpoint_replaces_host_with_ip():
    assert await resolve_cdp_endpoint("http://localhost:9223") == "http://localhost:9223"
    assert await resolve_cdp_endpoint("http://10.0.0.5:9223") == "http://10.0.0.5:9223"
    resolved = await resolve_cdp_endpoint("http://localhost.:9223")
    assert resolved.startswith("http://127.")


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
    settings = browser_login.BrowserLoginSettings(cdp_url="x", novnc_url=None, timeout_seconds=1)
    kwargs = {
        "settings": settings,
        "session": None,
        "base_url": "https://a",
        "login_url": "https://a/login",
        "credential_fields": {},
        "success_cookie_names": ("x",),
    }
    await asyncio.gather(
        browser_login.login_in_browser(tracker_title="A", **kwargs),
        browser_login.login_in_browser(tracker_title="B", **kwargs),
    )
    assert peak == 1


def test_cookie_host_matching():
    from torrents.browser_login import _cookie_matches_host

    assert _cookie_matches_host(".rutracker.org", "rutracker.org")
    assert _cookie_matches_host("rutracker.org", "rutracker.org")
    assert _cookie_matches_host(".kinozal.guru", "kinozal.guru")
    assert not _cookie_matches_host(".evil-rutracker.org", "rutracker.org")
    assert not _cookie_matches_host("other.org", "rutracker.org")
