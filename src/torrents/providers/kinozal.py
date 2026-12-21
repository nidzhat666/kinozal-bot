from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, TypeVar

import aiofile
import httpx
from bs4 import BeautifulSoup

from bot.config import TRACKER_PROXY_URL
from models.movie_detail_service_types import (
    MovieDetails,
    MovieRatings,
    MovieSearchResult,
    TorrentDetails,
)
from services.exceptions import KinozalApiError
from torrents.auth_cache import CachedAuth
from torrents.browser_login import BrowserLoginError, configured_settings, login_in_browser
from torrents.interfaces import DownloadResult, TorrentProviderProtocol
from torrents.session import TrackerSession
from utilities import kinozal_utils
from utilities.kinozal_utils import get_url
from utilities.logger_utils import get_provider_logger
from utilities.query_builders import build_expressive_queries

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from models.search_provider_types import MediaDetails

T = TypeVar("T")

PROVIDER_NAME = "kinozal"

# Stale cookies are caught by the Cloudflare/HTML checks; a timed re-login
# would only start Chromium for nothing.
_AUTH_TTL_SECONDS = 24 * 60 * 60
_AUTH_FAILURE_COOLDOWN = 60
_LOGIN_FAILED_MESSAGE = "Kinozal: could not log in (Cloudflare challenge failed?)"


class _SessionExpiredError(KinozalApiError):
    """Kinozal answered with a page instead of data: login or Cloudflare cookies expired."""


def _is_cloudflare_challenge(response: httpx.Response) -> bool:
    if response.status_code not in (403, 503):
        return False
    text = response.text
    return "Just a moment" in text or "cf-chl" in text


@dataclass(slots=True)
class _RawSearchItem:
    movie_id: str
    title: str
    size: str
    seeds: int | None = None
    peers: int | None = None


async def _search_movies(
    query: str,
    *,
    requested_item: str | None = None,
    requested_type: str | None = None,
    session: TrackerSession | None = None,
) -> list[MovieSearchResult]:
    started_at = perf_counter()
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="search_start")
    logger.info(
        "Search started",
        query=query,
        requested_item=requested_item,
        requested_type=requested_type,
    )

    raw_items = await _fetch_search_items(query, session=session)
    if not raw_items:
        duration_ms = int((perf_counter() - started_at) * 1000)
        logger = logger.bind(operation="search_no_results")
        logger.info("Search no results", query=query, duration_ms=duration_ms)
        return []

    logger = logger.bind(operation="search_raw_results")
    logger.info("Search raw results found", query=query, count=len(raw_items))

    movies: list[MovieSearchResult] = []
    count_before = len(raw_items)

    for item in raw_items:
        try:
            result = _build_movie_search_result(item)
            movies.append(result)
        except Exception as exc:
            error_type = type(exc).__name__
            logger = logger.bind(operation="parse_error")
            logger.error(
                "Failed to enrich search result",
                item_id=item.movie_id,
                error_type=error_type,
                error_message=str(exc),
                exc_info=True,
            )
            continue

    count_after = len(movies)
    logger = logger.bind(operation="search_processing")
    logger.info(
        "Search processing completed",
        query=query,
        count_before=count_before,
        count_after=count_after,
    )

    duration_ms = int((perf_counter() - started_at) * 1000)
    logger = logger.bind(operation="search_completed")
    logger.info(
        "Search completed",
        query=query,
        count=count_after,
        duration_ms=duration_ms,
    )
    return movies


async def _fetch_search_items(
    query: str, *, session: TrackerSession | None = None
) -> list[_RawSearchItem]:
    params = {"s": query, "t": 1, "g": 3}
    html = await _get_text("/browse.php", params=params, session=session)
    return _parse_search_results(html)


def _build_movie_search_result(
    item: _RawSearchItem,
) -> MovieSearchResult:
    details = _build_stub_movie_details(item)
    return MovieSearchResult.from_search_data(
        search_id=item.movie_id,
        size=item.size,
        search_name=item.title,
        details=details,
        seeds=item.seeds,
        peers=item.peers,
        provider_name="kinozal",
    )


async def _fetch_movie_details(
    movie_id: int | str, session: TrackerSession | None = None
) -> MovieDetails:
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="fetch_details")
    logger.debug("Fetching movie details", movie_id=str(movie_id))
    html = await _get_text("/details.php", params={"id": movie_id}, session=session)
    return _parse_movie_details(html, movie_id)


async def _get_text(
    path: str,
    *,
    params: dict[str, str | int] | None = None,
    session: TrackerSession | None = None,
) -> str:
    url = get_url(path)
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="http_request")
    start_time = perf_counter()

    try:
        if session is not None:
            response = await session.get(url, params=params, timeout=60.0)
        else:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                response = await client.get(url, params=params)
        duration_ms = int((perf_counter() - start_time) * 1000)
        logger.info(
            "HTTP request",
            method="GET",
            url=str(response.url),
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        if _is_cloudflare_challenge(response):
            raise _SessionExpiredError(
                f"Kinozal request to {response.url} hit the Cloudflare check."
            )
        if response.status_code != 200:
            error_type = "HTTPError"
            error_message = (
                f"Kinozal request to {response.url} failed with status {response.status_code}."
            )
            logger = logger.bind(operation="http_error")
            logger.error(
                "HTTP error",
                method="GET",
                url=str(response.url),
                error_type=error_type,
                error_message=error_message,
            )
            raise KinozalApiError(error_message)
        return response.text
    except httpx.HTTPError as exc:
        duration_ms = int((perf_counter() - start_time) * 1000)
        error_type = type(exc).__name__
        error_message = f"HTTP client error while requesting {url}: {exc}"
        logger = logger.bind(operation="http_error")
        logger.error(
            "HTTP error",
            method="GET",
            url=url,
            error_type=error_type,
            error_message=error_message,
            duration_ms=duration_ms,
            exc_info=True,
        )
        raise KinozalApiError(error_message) from exc


def _parse_search_results(html: str) -> list[_RawSearchItem]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[_RawSearchItem] = []

    for row in soup.find_all("tr", class_="bg"):
        name_cell = row.find("td", class_="nam")
        if name_cell is None:
            continue
        link = name_cell.find("a")
        if link is None:
            continue
        size_cells = row.find_all("td", class_="s")
        if len(size_cells) < 2:
            continue

        seeds_cell = row.find("td", class_="sl_s")
        seeds = int(seeds_cell.get_text(strip=True)) if seeds_cell else None
        peers_cell = row.find("td", class_="sl_p")
        peers = int(peers_cell.get_text(strip=True)) if peers_cell else None

        movie_id = link.get("href", "").split("=")[-1]
        if not movie_id:
            continue

        results.append(
            _RawSearchItem(
                movie_id=movie_id,
                title=link.text.strip(),
                size=size_cells[1].text.strip(),
                seeds=seeds,
                peers=peers,
            )
        )

    logger = get_provider_logger(PROVIDER_NAME).bind(operation="parse_results")
    logger.debug("Parsed search results", count=len(results))
    return results


def _parse_movie_details(html: str, movie_id: int | str) -> MovieDetails:
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="parse_details")
    try:
        soup = BeautifulSoup(html, "html.parser")
        return MovieDetails(
            name=_parse_name(soup),
            year=_parse_year(soup),
            genres=_parse_genres(soup),
            director=_parse_director(soup),
            actors=_parse_actors(soup),
            image_url=_parse_image_url(soup),
            ratings=_parse_ratings(soup),
            torrent_details=_parse_torrent_details(soup),
        )
    except Exception as exc:
        error_type = type(exc).__name__
        error_message = f"Error parsing Kinozal movie detail results: {exc}"
        logger = logger.bind(operation="parse_error")
        logger.error(
            "Parse error",
            item_id=str(movie_id),
            error_type=error_type,
            error_message=error_message,
            exc_info=True,
        )
        raise KinozalApiError(error_message) from exc


def _build_stub_movie_details(item: _RawSearchItem) -> MovieDetails:
    return MovieDetails(
        name=item.title,
        year="",
        genres=[],
        director="",
        actors=[],
        season=None,
        image_url=None,
        video_quality=None,
        audio_quality=None,
        audio_language=[],
        ratings=MovieRatings(),
        torrent_details=[],
        torrent_html_content=None,
    )


def _parse_name(soup: BeautifulSoup) -> str:
    title_tag = soup.find("h1")
    if not title_tag:
        return ""
    link = title_tag.find("a")
    if link:
        return link.get_text(strip=True)
    return title_tag.get_text(strip=True)


def _parse_year(soup: BeautifulSoup) -> str:
    tag = _find_metadata_tag(soup, "Год выпуска:")
    sibling = getattr(tag, "next_sibling", "") if tag else ""
    return sibling.strip() if isinstance(sibling, str) else ""


def _parse_genres(soup: BeautifulSoup) -> list[str]:
    text = _extract_span_text(soup, "Жанр:")
    return [item.strip() for item in text.split(",")] if text else []


def _parse_director(soup: BeautifulSoup) -> str:
    return _extract_span_text(soup, "Режиссер:")


def _parse_actors(soup: BeautifulSoup) -> list[str]:
    text = _extract_span_text(soup, "В ролях:")
    return [item.strip() for item in text.split(",")] if text else []


def _parse_image_url(soup: BeautifulSoup) -> str:
    image_tag = soup.find("img", class_="p200")
    if not image_tag or not isinstance(src := image_tag.get("src"), str):
        return ""
    return get_url(src)


def _parse_ratings(soup: BeautifulSoup) -> MovieRatings:
    imdb_value = "-"
    if (imdb_anchor := soup.find("a", href=lambda href: href and "imdb.com" in href)) and (
        imdb_span := imdb_anchor.find("span")
    ):
        imdb_value = imdb_span.get_text(strip=True)

    return MovieRatings(imdb=imdb_value)


def _parse_torrent_details(soup: BeautifulSoup) -> list[TorrentDetails]:
    tab_div = soup.find("div", {"id": "tabs"})
    if not tab_div:
        return []

    details: list[TorrentDetails] = []
    for bold in tab_div.find_all("b"):
        key = bold.get_text(strip=True)
        value_node = bold.next_sibling
        if value_node is None:
            value_text = None
        elif hasattr(value_node, "get_text"):
            value_text = value_node.get_text(strip=True)
        else:
            value_text = str(value_node).strip()

        if value_text == "":
            value_text = None

        details.append(TorrentDetails(key=key, value=value_text))

    return details


def _find_metadata_tag(soup: BeautifulSoup, label: str):
    return soup.find(lambda tag: tag.name == "b" and label in tag.text)


def _extract_span_text(soup: BeautifulSoup, label: str) -> str:
    tag = _find_metadata_tag(soup, label)
    if not tag:
        return ""
    span = tag.find_next_sibling("span")
    if span:
        return span.get_text(strip=True)
    sibling = getattr(tag, "next_sibling", "")
    return sibling.strip() if isinstance(sibling, str) else ""


async def _download_movie(
    movie_id: int | str,
    session: TrackerSession,
) -> DownloadResult:
    started_at = perf_counter()
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="download_start")
    logger.info("Download started", movie_id=str(movie_id))

    url = get_url(f"/download.php?id={movie_id}")

    try:
        http_start = perf_counter()
        response = await session.get(url)
        http_duration_ms = int((perf_counter() - http_start) * 1000)
        logger = logger.bind(operation="http_request")
        logger.info(
            "HTTP request",
            method="GET",
            url=str(response.url),
            status_code=response.status_code,
            duration_ms=http_duration_ms,
        )
        if _is_cloudflare_challenge(response):
            raise _SessionExpiredError(f"Downloading {movie_id} hit the Cloudflare check.")
        if response.status_code != 200:
            error_type = "HTTPError"
            error_message = f"Failed to download movie {movie_id}: HTTP {response.status_code}."
            logger = logger.bind(operation="http_error")
            logger.error(
                "HTTP error",
                method="GET",
                url=str(response.url),
                error_type=error_type,
                error_message=error_message,
            )
            raise KinozalApiError(error_message)
        payload = response.content
        content_type = response.headers.get("content-type", "").lower()
    except httpx.HTTPError as exc:
        http_duration_ms = int((perf_counter() - http_start) * 1000)
        error_type = type(exc).__name__
        error_message = f"HTTP client error while downloading Kinozal movie {movie_id}: {exc}"
        logger = logger.bind(operation="http_error")
        logger.error(
            "HTTP error",
            method="GET",
            url=url,
            error_type=error_type,
            error_message=error_message,
            duration_ms=http_duration_ms,
            exc_info=True,
        )
        raise KinozalApiError(error_message) from exc

    if b"pay.php" in payload:
        duration_ms = int((perf_counter() - started_at) * 1000)
        error_type = "DownloadError"
        error_message = "You are not allowed to download this torrent."
        logger = logger.bind(operation="download_error")
        logger.error(
            "Download error",
            movie_id=str(movie_id),
            error_type=error_type,
            error_message=error_message,
            duration_ms=duration_ms,
        )
        raise KinozalApiError(error_message)

    if "text/html" in content_type:
        error_message = (
            f"Failed to download torrent {movie_id}: received an HTML page instead of a file. "
            "The session may have expired or Cloudflare may be blocking requests."
        )
        logger.bind(operation="download_error").error(
            "Download error",
            movie_id=str(movie_id),
            error_type="DownloadError",
            error_message=error_message,
        )
        raise _SessionExpiredError(error_message)

    target = Path(tempfile.gettempdir()) / f"{movie_id}.torrent"
    async with aiofile.async_open(target, "wb") as file_handle:
        await file_handle.write(payload)

    duration_ms = int((perf_counter() - started_at) * 1000)
    file_size = len(payload)
    logger = logger.bind(operation="download_success")
    logger.info(
        "Download success",
        movie_id=str(movie_id),
        file_path=str(target),
        file_size=file_size,
        duration_ms=duration_ms,
    )
    return DownloadResult(file_path=str(target), filename=target.name)


async def _authenticate(
    credentials: dict[str, str],
    *,
    session: TrackerSession,
    fresh: bool = False,
) -> dict[str, str]:
    """Log in through the on-demand browser (native click on Turnstile); return cookies."""
    started_at = perf_counter()
    logger = get_provider_logger(PROVIDER_NAME).bind(operation="auth_start")
    logger.info("Authentication started", fresh=fresh)

    username = credentials.get("username")
    password = credentials.get("password")
    if not username or not password:
        raise KinozalApiError("Kinozal login requires username and password credentials.")

    settings = configured_settings()
    if settings is None:
        raise KinozalApiError(
            "Kinozal login needs Chromium in the image (BROWSER_EXECUTABLE not found)."
        )

    try:
        cookies = await login_in_browser(
            settings=settings,
            session=session,
            tracker_title="Kinozal",
            base_url=kinozal_utils.get_url(),
            login_url=kinozal_utils.get_url("/login.php"),
            credential_fields={"username": username, "password": password},
            success_cookie_names=("uid", "pass"),
            fresh=fresh,
        )
    except BrowserLoginError as exc:
        error_message = f"Failed to authenticate on Kinozal: {exc}"
        logger.bind(operation="auth_failed").error(
            "Authentication failed",
            error_type=type(exc).__name__,
            error_message=error_message,
        )
        raise KinozalApiError(error_message) from exc

    duration_ms = int((perf_counter() - started_at) * 1000)
    logger.bind(operation="auth_success").info("Authentication success", duration_ms=duration_ms)
    return cookies


class KinozalTorrentProvider(TorrentProviderProtocol):
    name = "kinozal"
    max_query_length = 64
    requires_authentication = True

    def __init__(self, *, credentials: dict[str, str] | None = None) -> None:
        self._credentials = credentials or {}
        self._session = TrackerSession(proxy_url=TRACKER_PROXY_URL)
        self._fresh_login = False
        self._auth = CachedAuth(
            self._login,
            ttl=_AUTH_TTL_SECONDS,
            failure_cooldown=_AUTH_FAILURE_COOLDOWN,
            fallback_on_failure=False,
        )

    @property
    def login_in_progress(self) -> bool:
        """A browser login (Cloudflare challenge) is running right now."""
        return self._auth.in_progress

    async def _login(self) -> dict[str, str]:
        cookies = await _authenticate(
            self._credentials,
            session=self._session,
            fresh=self._fresh_login,
        )
        self._fresh_login = False
        return cookies

    async def _get_cookies(self) -> dict[str, str]:
        if not self._credentials.get("username") or not self._credentials.get("password"):
            raise KinozalApiError("Kinozal download requires username and password credentials.")
        return await self._auth.get()

    @property
    def base_url(self) -> str:
        """Return the base URL of the Kinozal tracker."""
        return kinozal_utils.get_url()

    def get_torrent_url(self, movie_id: int | str) -> str:
        """Get the full URL to the torrent page on Kinozal."""
        return f"{self.base_url}/details.php?id={movie_id}"

    async def search(
        self,
        query: str,
        *,
        requested_item: str | None = None,
        requested_type: str | None = None,
    ) -> list[MovieSearchResult]:
        return await self._with_challenge_retry(
            lambda: _search_movies(
                query,
                requested_item=requested_item,
                requested_type=requested_type,
                session=self._session,
            )
        )

    async def _with_challenge_retry(self, call: Callable[[], Awaitable[T]]) -> T:
        """Run ``call``; on a Cloudflare page, log in again and retry.

        Waits for the automated browser login (which clicks the Cloudflare
        challenge) so the caller gets real results instead of an empty answer.
        Cookies the session already used are known to be stale, so those go
        straight to a fresh login; otherwise (e.g. after a restart) the
        browser profile's cookies are tried first, which needs no one.
        """
        try:
            return await call()
        except _SessionExpiredError:
            pass

        stale = "uid" in self._session.cookie_dict()
        for fresh in (True,) if stale else (False, True):
            if not await self._relogin(fresh=fresh):
                raise KinozalApiError(_LOGIN_FAILED_MESSAGE)
            try:
                return await call()
            except _SessionExpiredError:
                continue
        raise KinozalApiError(_LOGIN_FAILED_MESSAGE)

    async def _relogin(self, *, fresh: bool) -> bool:
        """Log in again (joining a login already running); True on success."""
        if not self._credentials.get("username") or not self._credentials.get("password"):
            return False
        self._fresh_login = fresh
        return bool(await self._auth.refresh())

    def build_queries(
        self,
        *,
        media_details: MediaDetails,
        season_number: int | None = None,
        season_year: int | None = None,
        season_pack_only: bool = False,
    ) -> list[str]:
        """Kinozal supports ``(a|b)`` alternation — use expressive queries."""
        return build_expressive_queries(
            media_details,
            season_number=season_number,
            season_year=season_year,
            season_pack_only=season_pack_only,
            max_length=self.max_query_length,
        )

    async def get_movie_detail(self, movie_id: int | str) -> MovieDetails:
        return await self._with_challenge_retry(
            lambda: _fetch_movie_details(movie_id, session=self._session)
        )

    async def download_movie(self, movie_id: int | str) -> DownloadResult:
        await self._get_cookies()
        try:
            return await _download_movie(movie_id, self._session)
        except _SessionExpiredError:
            # Log in again from scratch (the browser's cookies are stale too)
            # and give the download one more go.
            self._fresh_login = True
            self._auth.invalidate()
            await self._get_cookies()
            return await _download_movie(movie_id, self._session)
