"""Tests for the automated 2captcha browser login loop and the auth cache."""

from __future__ import annotations

import asyncio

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


class FakeSolver:
    def __init__(self, user_agent: str = "Solved/1.0") -> None:
        self.calls: list[dict] = []
        self.user_agent = user_agent
        self.reported: list[str] = []

    async def solve_turnstile(self, **kwargs) -> object:
        from services.captcha_services import CaptchaSolution

        self.calls.append(kwargs)
        return CaptchaSolution(token="solved-token", user_agent=self.user_agent, task_id="1")

    async def report_bad(self, task_id: str) -> None:
        self.reported.append(task_id)


class FakePage:
    def __init__(self, state: dict, *, after_solve: dict | None = None) -> None:
        self.state = state
        self.after_solve = after_solve
        self.values: dict[str, str] = {}
        self.applied_tokens: list[str] = []
        self.submits = 0

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is browser_login._FILL_JS:
            for name, value in arg.items():
                self.values.setdefault(name, value)
            return len(arg)
        if expression is browser_login._READ_STATE_JS:
            return dict(self.state)
        if expression is browser_login._APPLY_TOKEN_JS:
            self.applied_tokens.append(str(arg))
            if self.after_solve is not None:
                self.state = dict(self.after_solve)
            elif self.state.get("hasTokenField"):
                self.state = {**self.state, "tokenValue": arg}
            return True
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


def _challenge(**overrides: object) -> dict:
    return {
        "sitekey": "site-key",
        "action": "managed",
        "cdata": "c-data",
        "pagedata": "page-data",
        "url": "https://tracker.example/login.php",
        **overrides,
    }


async def _run(
    page: FakePage,
    *,
    success_after_submit: bool = True,
    clock: Clock | None = None,
    solver: FakeSolver | None = None,
    timeout: float = 60,
):
    clock = clock or Clock()
    user_agents: list[str] = []

    async def read_cookies() -> list[dict]:
        if success_after_submit and page.state.get("submitted"):
            return [{"name": "uid", "value": "1"}, {"name": "pass", "value": "x"}]
        return []

    async def set_user_agent(value: str) -> None:
        user_agents.append(value)

    cookies = await wait_for_login(
        page=page,
        read_cookies=read_cookies,
        credential_fields={"username": "u", "password": "p"},
        success_cookie_names=("uid", "pass"),
        tracker_title="Kinozal",
        timeout_seconds=timeout,
        solver=solver,
        set_user_agent=set_user_agent,
        sleep=clock.sleep,
        clock=clock,
    )
    return cookies, user_agents, clock


@pytest.mark.asyncio
async def test_cloudflare_challenge_is_solved_then_form_submitted():
    solver = FakeSolver()
    page = FakePage(
        {"challenge": _challenge(), "hasPassword": False, "timeOrigin": 1},
        after_solve={
            "challenge": None,
            "hasPassword": True,
            "hasTokenField": False,
            "timeOrigin": 2,
        },
    )

    cookies, user_agents, _ = await _run(page, solver=solver)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert len(solver.calls) == 1
    assert solver.calls[0]["sitekey"] == "site-key"
    assert solver.calls[0]["action"] == "managed"
    assert solver.calls[0]["cdata"] == "c-data"
    assert solver.calls[0]["pagedata"] == "page-data"
    assert user_agents == ["Solved/1.0"]
    assert page.applied_tokens == ["solved-token"]
    assert page.values == {"username": "u", "password": "p"}
    assert page.submits == 1


@pytest.mark.asyncio
async def test_turnstile_widget_on_login_form_is_solved():
    solver = FakeSolver()
    page = FakePage(
        {
            "challenge": _challenge(sitekey="form-site-key"),
            "hasPassword": True,
            "hasTokenField": True,
            "tokenValue": "",
            "timeOrigin": 1,
        }
    )

    cookies, user_agents, _ = await _run(page, solver=solver)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert solver.calls[0]["sitekey"] == "form-site-key"
    assert page.applied_tokens == ["solved-token"]
    assert user_agents == ["Solved/1.0"]
    assert page.submits == 1


@pytest.mark.asyncio
async def test_login_without_captcha_does_not_call_solver():
    solver = FakeSolver()
    page = FakePage(
        {
            "challenge": None,
            "hasPassword": True,
            "hasTokenField": False,
            "timeOrigin": 1,
        }
    )

    cookies, user_agents, _ = await _run(page, solver=solver)

    assert {c["name"] for c in cookies} == {"uid", "pass"}
    assert solver.calls == []
    assert user_agents == []
    assert page.submits == 1


@pytest.mark.asyncio
async def test_missing_solver_fails_on_challenge():
    page = FakePage({"challenge": _challenge(), "hasPassword": False, "timeOrigin": 1})

    with pytest.raises(BrowserLoginError, match="TWOCAPTCHA_API_KEY"):
        await _run(page, solver=None)


@pytest.mark.asyncio
async def test_rejected_login_submits_only_once():
    page = FakePage(
        {
            "challenge": None,
            "hasPassword": True,
            "hasTokenField": False,
            "timeOrigin": 1,
        }
    )

    with pytest.raises(BrowserLoginError, match="not completed"):
        await _run(page, success_after_submit=False, timeout=20)

    assert page.submits == 1


@pytest.mark.asyncio
async def test_timeout_raises():
    page = FakePage({"challenge": None, "hasPassword": False, "timeOrigin": 1})

    with pytest.raises(BrowserLoginError, match="not completed"):
        await _run(page, timeout=10)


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


def test_cookie_host_matching():
    assert browser_login._cookie_matches_host(".rutracker.org", "rutracker.org")
    assert browser_login._cookie_matches_host("rutracker.org", "rutracker.org")
    assert browser_login._cookie_matches_host(".kinozal.guru", "kinozal.guru")
    assert not browser_login._cookie_matches_host(".evil-rutracker.org", "rutracker.org")
    assert not browser_login._cookie_matches_host("other.org", "rutracker.org")
