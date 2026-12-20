"""Tests for the Kinozal provider's shared auth cache."""

from __future__ import annotations

import asyncio

import pytest

from services.exceptions import KinozalApiError
from torrents.providers import kinozal as kz_module
from torrents.providers.kinozal import KinozalTorrentProvider


@pytest.fixture
def credentials() -> dict[str, str]:
    return {"username": "u", "password": "p"}


@pytest.mark.asyncio
async def test_concurrent_downloads_trigger_one_login(monkeypatch, credentials):
    calls = 0
    barrier = asyncio.Event()

    async def slow_login(_credentials, **_kwargs):
        nonlocal calls
        calls += 1
        await barrier.wait()
        return {"uid": "1", "pass": "secret"}

    monkeypatch.setattr(kz_module, "_authenticate", slow_login)
    provider = KinozalTorrentProvider(credentials=credentials)

    pending = [asyncio.create_task(provider._get_cookies()) for _ in range(5)]
    await asyncio.sleep(0)
    barrier.set()
    results = await asyncio.gather(*pending)

    assert all(result == {"uid": "1", "pass": "secret"} for result in results)
    assert calls == 1


@pytest.mark.asyncio
async def test_failure_is_reraised_without_retrying_during_cooldown(monkeypatch, credentials):
    calls = 0

    async def fail(_credentials, **_kwargs):
        nonlocal calls
        calls += 1
        raise KinozalApiError("captcha failed")

    monkeypatch.setattr(kz_module, "_authenticate", fail)
    provider = KinozalTorrentProvider(credentials=credentials)

    with pytest.raises(KinozalApiError, match="captcha failed"):
        await provider._get_cookies()
    with pytest.raises(KinozalApiError, match="captcha failed"):
        await provider._get_cookies()

    assert calls == 1


@pytest.mark.asyncio
async def test_cloudflare_challenge_on_search_starts_fresh_login(monkeypatch, credentials):
    import httpx

    from torrents.session import TrackerSession

    logins: list[bool] = []

    async def login(_credentials, *, session, fresh=False):
        logins.append(fresh)
        return {"uid": "1", "pass": "x"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="<title>Just a moment...</title>")

    monkeypatch.setattr(kz_module, "_authenticate", login)
    provider = KinozalTorrentProvider(credentials=credentials)
    provider._session = TrackerSession(transport=httpx.MockTransport(handler))

    with pytest.raises(KinozalApiError, match="could not log in"):
        await provider.search("matrix")
    await asyncio.sleep(0.01)

    # First the browser profile's cookies (no human), then — as those fail
    # too — a fresh login that asks the owner.
    assert logins == [False, True]


@pytest.mark.asyncio
async def test_challenge_after_restart_reuses_browser_cookies_and_retries(monkeypatch, credentials):
    import httpx

    from torrents.session import TrackerSession

    logins: list[bool] = []

    async def login(_credentials, *, session, fresh=False):
        logins.append(fresh)
        session.cookies.set("cf_clearance", "ok", domain="kinozal.guru")
        session.cookies.set("uid", "1", domain="kinozal.guru")
        return session.cookie_dict()

    def handler(request: httpx.Request) -> httpx.Response:
        if "cf_clearance=ok" in request.headers.get("cookie", ""):
            return httpx.Response(200, text="<html></html>")
        return httpx.Response(403, text="<title>Just a moment...</title>")

    monkeypatch.setattr(kz_module, "_authenticate", login)
    provider = KinozalTorrentProvider(credentials=credentials)
    provider._session = TrackerSession(transport=httpx.MockTransport(handler))

    assert await provider.search("matrix") == []
    assert logins == [False]


@pytest.mark.asyncio
async def test_search_waits_for_captcha_login_then_returns_results(monkeypatch, credentials):
    import httpx

    from torrents.session import TrackerSession

    logins: list[bool] = []
    page = (
        '<table><tr class="bg"><td class="nam"><a href="/details.php?id=7">Matrix</a></td>'
        '<td class="s">1</td><td class="s">1 ГБ</td></tr></table>'
    )

    async def login(_credentials, *, session, fresh=False):
        logins.append(fresh)
        await asyncio.sleep(0.05)  # the owner solving the captcha
        session.cookies.set("cf_clearance", "new", domain="kinozal.guru")
        return session.cookie_dict()

    def handler(request: httpx.Request) -> httpx.Response:
        if "cf_clearance=new" in request.headers.get("cookie", ""):
            return httpx.Response(200, text=page)
        return httpx.Response(403, text="<title>Just a moment...</title>")

    monkeypatch.setattr(kz_module, "_authenticate", login)
    provider = KinozalTorrentProvider(credentials=credentials)
    provider._session = TrackerSession(transport=httpx.MockTransport(handler))
    # Cookies from an earlier login that Cloudflare no longer accepts.
    provider._session.cookies.set("uid", "1", domain="kinozal.guru")

    results = await provider.search("matrix")

    assert len(results) == 1
    assert logins == [True]
