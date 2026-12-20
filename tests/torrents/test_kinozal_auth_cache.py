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
