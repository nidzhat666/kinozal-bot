"""What is already in Plex, keyed by TMDB id.

The whole library is read in a few requests (movies, shows, seasons of every
show section) and kept in memory for a few minutes, so marking search results
costs nothing per item. When Plex can't be reached the index is empty and the
bot simply shows no marks.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

import httpx

from bot.config import PLEX_TOKEN, PLEX_URL
from utilities.logger_utils import get_logger

logger = get_logger(__name__)

CACHE_TTL_SECONDS = 300
REQUEST_TIMEOUT_SECONDS = 5.0

# Plex movie/show/season item types for /library/sections/{key}/all?type=
_TYPE_SEASON = 3

# New Plex agents list every external id in Guid: [{"id": "tmdb://603"}].
# Legacy agents put it in the item's own guid:
# "com.plexapp.agents.themoviedb://603?lang=en".
_TMDB_GUID_RE = re.compile(r"^(?:tmdb|com\.plexapp\.agents\.themoviedb)://(\d+)")


@dataclass
class PlexLibrary:
    movies: set[int] = field(default_factory=set)
    # TMDB show id -> {season number -> episodes in Plex}
    shows: dict[int, dict[int, int]] = field(default_factory=dict)

    def has_movie(self, tmdb_id: int) -> bool:
        return tmdb_id in self.movies

    def show_seasons(self, tmdb_id: int) -> dict[int, int] | None:
        return self.shows.get(tmdb_id)


def extract_tmdb_id(item: dict) -> int | None:
    guids = [g.get("id", "") for g in item.get("Guid") or []]
    guids.append(item.get("guid") or "")
    for guid in guids:
        if match := _TMDB_GUID_RE.match(guid):
            return int(match.group(1))
    return None


def build_library(
    movie_items: list[dict],
    show_items: list[dict],
    season_items: list[dict],
) -> PlexLibrary:
    library = PlexLibrary()
    for item in movie_items:
        if (tmdb_id := extract_tmdb_id(item)) is not None:
            library.movies.add(tmdb_id)

    show_by_rating_key: dict[str, int] = {}
    for item in show_items:
        if (tmdb_id := extract_tmdb_id(item)) is not None:
            show_by_rating_key[str(item.get("ratingKey"))] = tmdb_id
            library.shows.setdefault(tmdb_id, {})

    for season in season_items:
        tmdb_id = show_by_rating_key.get(str(season.get("parentRatingKey")))
        number = season.get("index")
        episodes = season.get("leafCount") or 0
        if tmdb_id is None or number is None or number <= 0 or episodes <= 0:
            continue
        seasons = library.shows[tmdb_id]
        # The same show may live in two sections (e.g. 4K and HD copies).
        seasons[number] = max(seasons.get(number, 0), episodes)
    return library


def _flatten(chunks: list[list[dict]]) -> list[dict]:
    return [item for chunk in chunks for item in chunk]


class PlexLibraryIndex:
    def __init__(self, base_url: str | None, token: str | None) -> None:
        self._base_url = (base_url or "").rstrip("/")
        self._token = token
        self._library = PlexLibrary()
        self._loaded_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self._base_url and self._token)

    async def get(self) -> PlexLibrary:
        if not self.enabled:
            return PlexLibrary()
        if self._is_fresh():
            return self._library
        async with self._lock:
            if self._is_fresh():
                return self._library
            try:
                self._library = await self._load()
            except (httpx.HTTPError, ValueError) as exc:
                # Keep the previous copy; retry on the next request after a short pause.
                logger.warning(
                    "Plex library unavailable",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
                self._loaded_at = time.monotonic() - CACHE_TTL_SECONDS + 30
                return self._library
            self._loaded_at = time.monotonic()
            logger.info(
                "Plex library indexed",
                movies=len(self._library.movies),
                shows=len(self._library.shows),
            )
            return self._library

    def invalidate(self) -> None:
        self._loaded_at = None

    def _is_fresh(self) -> bool:
        return (
            self._loaded_at is not None and time.monotonic() - self._loaded_at < CACHE_TTL_SECONDS
        )

    async def _load(self) -> PlexLibrary:
        async with httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Accept": "application/json", "X-Plex-Token": self._token or ""},
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
        ) as client:
            sections = await self._metadata(client, "/library/sections", key="Directory")
            movie_keys = [s["key"] for s in sections if s.get("type") == "movie"]
            show_keys = [s["key"] for s in sections if s.get("type") == "show"]

            requests = [self._section_items(client, k) for k in movie_keys]
            requests += [self._section_items(client, k) for k in show_keys]
            requests += [self._section_items(client, k, _TYPE_SEASON) for k in show_keys]
            results = await asyncio.gather(*requests)

        n_movies, n_shows = len(movie_keys), len(show_keys)
        return build_library(
            movie_items=_flatten(results[:n_movies]),
            show_items=_flatten(results[n_movies : n_movies + n_shows]),
            season_items=_flatten(results[n_movies + n_shows :]),
        )

    async def _section_items(
        self, client: httpx.AsyncClient, section_key: str, item_type: int | None = None
    ) -> list[dict]:
        params: dict[str, str | int] = {"includeGuids": 1}
        if item_type is not None:
            params["type"] = item_type
        return await self._metadata(client, f"/library/sections/{section_key}/all", params=params)

    @staticmethod
    async def _metadata(
        client: httpx.AsyncClient,
        path: str,
        params: dict | None = None,
        key: str = "Metadata",
    ) -> list[dict]:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json().get("MediaContainer", {}).get(key) or []


plex_library_index = PlexLibraryIndex(PLEX_URL, PLEX_TOKEN)

__all__ = [
    "PlexLibrary",
    "PlexLibraryIndex",
    "build_library",
    "extract_tmdb_id",
    "plex_library_index",
]
