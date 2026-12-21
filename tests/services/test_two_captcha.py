"""Tests for the 2captcha Turnstile API v2 client."""

from __future__ import annotations

import json

import httpx
import pytest

from services.captcha_services import (
    CaptchaConfigurationError,
    CaptchaSolveError,
    CaptchaTimeoutError,
    TwoCaptchaClient,
)


def _payload(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())


def _json(payload: dict) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(payload).encode())


@pytest.mark.asyncio
async def test_solves_turnstile_with_proxy_after_polling():
    requests: list[tuple[str, dict]] = []
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        payload = _payload(request)
        requests.append((request.url.path, payload))
        if request.url.path == "/createTask":
            return _json({"errorId": 0, "taskId": "task-1", "status": "processing"})
        polls += 1
        if polls == 1:
            return _json({"errorId": 0, "status": "processing"})
        return _json(
            {
                "errorId": 0,
                "status": "ready",
                "solution": {"token": "turnstile-token", "userAgent": "Returned/1.0"},
                "cost": "0.00145",
            }
        )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = TwoCaptchaClient(
        "secret",
        proxy_url="http://user:p%40ss@81.17.86.192:3128",
        transport=httpx.MockTransport(handler),
        sleep=no_sleep,
    )

    solution = await client.solve_turnstile(
        sitekey="site-key",
        page_url="https://tracker.example/login.php",
        action="managed",
        cdata="80001aa1",
        pagedata="3gAFo2l",
    )

    assert solution.token == "turnstile-token"
    assert solution.user_agent == "Returned/1.0"
    assert solution.task_id == "task-1"
    assert solution.cost == "0.00145"
    create_path, create = requests[0]
    assert create_path == "/createTask"
    assert create["clientKey"] == "secret"
    task = create["task"]
    assert task["type"] == "TurnstileTask"
    assert task["websiteURL"] == "https://tracker.example/login.php"
    assert task["websiteKey"] == "site-key"
    assert task["action"] == "managed"
    assert task["data"] == "80001aa1"
    assert task["pagedata"] == "3gAFo2l"
    assert task["proxyType"] == "http"
    assert task["proxyAddress"] == "81.17.86.192"
    assert task["proxyPort"] == 3128
    assert task["proxyLogin"] == "user"
    assert task["proxyPassword"] == "p@ss"
    assert requests[1][0] == "/getTaskResult"
    assert requests[1][1] == {"clientKey": "secret", "taskId": "task-1"}


@pytest.mark.asyncio
async def test_uses_proxyless_without_proxy():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _payload(request)
        seen.append(payload)
        if request.url.path == "/createTask":
            return _json({"errorId": 0, "taskId": 7})
        return _json(
            {"errorId": 0, "status": "ready", "solution": {"token": "tok", "userAgent": "UA"}}
        )

    client = TwoCaptchaClient("secret", transport=httpx.MockTransport(handler))
    solution = await client.solve_turnstile(
        sitekey="site-key",
        page_url="https://tracker.example/login.php",
    )

    assert solution.token == "tok"
    task = seen[0]["task"]
    assert task["type"] == "TurnstileTaskProxyless"
    assert "proxyAddress" not in task
    assert "proxyType" not in task


@pytest.mark.asyncio
async def test_times_out_while_task_is_processing():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/createTask":
            return _json({"errorId": 0, "taskId": 1})
        return _json({"errorId": 0, "status": "processing"})

    now = [0.0]

    def clock() -> float:
        return now[0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    client = TwoCaptchaClient(
        "secret",
        transport=httpx.MockTransport(handler),
        timeout_seconds=10,
        poll_interval_seconds=5,
        clock=clock,
        sleep=sleep,
    )

    with pytest.raises(CaptchaTimeoutError):
        await client.solve_turnstile(sitekey="site-key", page_url="https://tracker.example/login")


@pytest.mark.asyncio
async def test_api_error_does_not_expose_api_key():
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json(
            {
                "errorId": 1,
                "errorCode": "ERROR_WRONG_USER_KEY",
                "errorDescription": "Invalid clientKey",
            }
        )

    client = TwoCaptchaClient("super-secret-key", transport=httpx.MockTransport(handler))

    with pytest.raises(CaptchaSolveError) as error:
        await client.solve_turnstile(sitekey="site-key", page_url="https://tracker.example/login")

    assert "super-secret-key" not in str(error.value)
    assert "ERROR_WRONG_USER_KEY" in str(error.value)


@pytest.mark.asyncio
async def test_reports_bad_task():
    reported: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reported.append(_payload(request))
        return _json({"errorId": 0, "status": "success"})

    client = TwoCaptchaClient("secret", transport=httpx.MockTransport(handler))
    await client.report_bad("12345")

    assert reported == [{"clientKey": "secret", "taskId": 12345}]


def test_invalid_proxy_url_is_rejected():
    with pytest.raises(CaptchaConfigurationError):
        TwoCaptchaClient("secret", proxy_url="http://user:pass@host-without-port")

    with pytest.raises(CaptchaConfigurationError):
        TwoCaptchaClient("secret", proxy_url="ftp://user:pass@host:21")
