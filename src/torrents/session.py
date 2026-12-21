from __future__ import annotations

import httpx

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}


class TrackerSession:
    """Cookie jar and browser-like headers shared by all requests to a tracker.

    Cloudflare cookies and Turnstile tokens are tied to the client that obtained
    them, so a fresh ``httpx`` client per request is not enough. The session
    keeps the full jar and the same User-Agent across requests while still
    creating a short-lived client for each call.
    """

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.user_agent = user_agent
        self._proxy_url = proxy_url or None
        self._transport = transport
        self.cookies = httpx.Cookies()

    def _client(self, timeout: float = 60.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            cookies=self.cookies,
            headers={**DEFAULT_HEADERS, "User-Agent": self.user_agent},
            proxy=self._proxy_url,
            follow_redirects=True,
            timeout=timeout,
            transport=self._transport,
        )

    async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        timeout = kwargs.pop("timeout", 60.0)
        async with self._client(float(timeout)) as client:
            response = await client.request(method, url, **kwargs)
            self.cookies.update(client.cookies)
        return response

    async def get(self, url: str, **kwargs: object) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: object) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    def cookie_dict(self) -> dict[str, str]:
        return {cookie.name: cookie.value for cookie in self.cookies.jar}

    def has_cookies(self, names: tuple[str, ...]) -> bool:
        return all(name in self.cookie_dict() for name in names)

    def drop_cookies(self, names: tuple[str, ...]) -> None:
        for cookie in list(self.cookies.jar):
            if cookie.name in names:
                self.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
