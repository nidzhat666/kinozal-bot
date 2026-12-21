from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import unquote

import httpx

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_TWO_CAPTCHA_BASE_URL = "https://api.2captcha.com"
_CREATE_TASK_URL = f"{_TWO_CAPTCHA_BASE_URL}/createTask"
_GET_TASK_RESULT_URL = f"{_TWO_CAPTCHA_BASE_URL}/getTaskResult"
_REPORT_INCORRECT_URL = f"{_TWO_CAPTCHA_BASE_URL}/reportIncorrect"

_ALLOWED_PROXY_TYPES = frozenset({"http", "socks4", "socks5"})


class CaptchaError(Exception):
    """Base error for captcha solving."""


class CaptchaConfigurationError(CaptchaError):
    """The captcha provider is not configured."""


class CaptchaSolveError(CaptchaError):
    """The captcha provider rejected the task or returned an error."""


class CaptchaTimeoutError(CaptchaError):
    """No solution was received within the configured time."""


@dataclass(frozen=True, slots=True)
class CaptchaSolution:
    token: str
    user_agent: str | None
    task_id: str
    cost: str | None = None


def _proxy_params(proxy_url: str | None) -> dict[str, str | int]:
    if not proxy_url:
        return {}

    try:
        url = httpx.URL(proxy_url)
    except Exception as exc:
        raise CaptchaConfigurationError("TWOCAPTCHA_PROXY_URL must be a valid proxy URL") from exc

    scheme = (url.scheme or "http").lower()
    if scheme not in _ALLOWED_PROXY_TYPES:
        raise CaptchaConfigurationError(
            "TWOCAPTCHA_PROXY_URL must use http, socks4 or socks5 scheme"
        )
    if not url.host or url.port is None:
        raise CaptchaConfigurationError(
            "TWOCAPTCHA_PROXY_URL must include a host and an explicit port"
        )

    params: dict[str, str | int] = {
        "proxyType": scheme,
        "proxyAddress": url.host,
        "proxyPort": url.port,
    }
    if url.username:
        params["proxyLogin"] = unquote(url.username)
        params["proxyPassword"] = unquote(url.password or "")
    return params


class TwoCaptchaClient:
    """Minimal asynchronous client for Cloudflare Turnstile tasks on 2captcha API v2."""

    def __init__(
        self,
        api_key: str,
        *,
        proxy_url: str | None = None,
        timeout_seconds: float = 180.0,
        poll_interval_seconds: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if not api_key:
            raise CaptchaConfigurationError("2captcha API key is not configured")

        self._api_key = api_key
        self._proxy_params = _proxy_params(proxy_url)
        self._timeout_seconds = timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._transport = transport
        self._sleep = sleep
        self._clock = clock

    async def _post(self, url: str, payload: dict[str, object]) -> dict[str, object]:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0),
                transport=self._transport,
            ) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CaptchaSolveError(f"2captcha request failed: {type(exc).__name__}") from exc

        if not isinstance(data, dict):
            raise CaptchaSolveError("2captcha returned an unexpected response")

        try:
            error_id = int(data.get("errorId") or 0)
        except (TypeError, ValueError):
            error_id = 1
        if error_id:
            error_code = data.get("errorCode") or "unknown"
            description = data.get("errorDescription") or "unknown error"
            raise CaptchaSolveError(f"2captcha error: {error_code} ({description})")
        return data

    async def solve_turnstile(
        self,
        *,
        sitekey: str,
        page_url: str,
        action: str | None = None,
        cdata: str | None = None,
        pagedata: str | None = None,
        user_agent: str | None = None,
    ) -> CaptchaSolution:
        """Solve a Turnstile challenge; ``user_agent`` is accepted for callers that log it."""
        del user_agent  # 2captcha returns the User-Agent to use with the solution.

        task: dict[str, object] = {
            "type": "TurnstileTask" if self._proxy_params else "TurnstileTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": sitekey,
        }
        if action:
            task["action"] = action
        if cdata:
            task["data"] = cdata
        if pagedata:
            task["pagedata"] = pagedata
        task.update(self._proxy_params)

        started_at = self._clock()
        created = await self._post(
            _CREATE_TASK_URL,
            {"clientKey": self._api_key, "task": task},
        )
        task_id_value = created.get("taskId")
        if task_id_value is None or str(task_id_value) == "":
            raise CaptchaSolveError("2captcha returned an empty task id")
        task_id = str(task_id_value)

        while True:
            result = await self._post(
                _GET_TASK_RESULT_URL,
                {"clientKey": self._api_key, "taskId": task_id_value},
            )
            status = result.get("status")
            if status == "ready":
                solution = result.get("solution")
                if not isinstance(solution, dict):
                    raise CaptchaSolveError("2captcha returned no solution")
                token = solution.get("token")
                if not isinstance(token, str) or not token:
                    raise CaptchaSolveError("2captcha returned no Turnstile token")
                user_agent = solution.get("userAgent")
                cost = result.get("cost")
                return CaptchaSolution(
                    token=token,
                    user_agent=str(user_agent) if user_agent else None,
                    task_id=task_id,
                    cost=str(cost) if cost is not None else None,
                )
            if status != "processing":
                raise CaptchaSolveError(f"2captcha returned unexpected status: {status!r}")

            remaining = self._timeout_seconds - (self._clock() - started_at)
            if remaining <= 0:
                raise CaptchaTimeoutError(
                    f"2captcha did not solve Turnstile within {self._timeout_seconds:g} seconds"
                )
            await self._sleep(min(self._poll_interval_seconds, remaining))

    async def report_bad(self, task_id: str) -> None:
        """Report a token that the tracker rejected; best-effort only."""
        value: object = int(task_id) if task_id.isdigit() else task_id
        try:
            await self._post(
                _REPORT_INCORRECT_URL,
                {"clientKey": self._api_key, "taskId": value},
            )
        except CaptchaError:
            return
