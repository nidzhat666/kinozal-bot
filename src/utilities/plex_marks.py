"""Marks that tell what of a search result is already in Plex."""

from __future__ import annotations

import asyncio
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING

from bot.constants import PLEX_HAVE_MARK, PLEX_PARTIAL_MARK
from services.plex_services.library_index import plex_library_index
from services.search_integrations.registry import get_search_provider
from utilities.logger_utils import get_logger

if TYPE_CHECKING:
    from models.search_provider_types import MediaDetails, MediaItem, SeasonDetails
    from services.plex_services.library_index import PlexLibrary

logger = get_logger(__name__)


class PlexStatus(StrEnum):
    MISSING = "missing"
    PARTIAL = "partial"
    COMPLETE = "complete"


def tmdb_id_of(item: MediaItem) -> int | None:
    """TMDB id from provider_id ("movie:603" / "tv:1399")."""
    _, _, raw_id = item.provider_id.partition(":")
    return int(raw_id) if raw_id.isdigit() else None


def season_has_aired(season: SeasonDetails, today: date) -> bool:
    if season.air_date is not None:
        return season.air_date <= today
    # Older cached payloads carry only the year.
    return season.year is not None and season.year < today.year


def series_status(
    plex_seasons: dict[int, int] | None,
    tmdb_seasons: list[SeasonDetails],
    today: date,
) -> PlexStatus:
    """COMPLETE once every season that has aired is in Plex.

    Episode counts are not compared here: a season airing right now is never
    "complete", and the season menu shows the counts anyway.
    """
    if not plex_seasons:
        return PlexStatus.MISSING
    aired = {s.season_number for s in tmdb_seasons if season_has_aired(s, today)}
    if aired and aired <= plex_seasons.keys():
        return PlexStatus.COMPLETE
    return PlexStatus.PARTIAL


def status_mark(status: PlexStatus | None) -> str:
    return {
        PlexStatus.COMPLETE: PLEX_HAVE_MARK,
        PlexStatus.PARTIAL: PLEX_PARTIAL_MARK,
    }.get(status, "")


def season_label(
    season: int,
    year: int | None,
    plex_seasons: dict[int, int] | None,
    tmdb_episodes: int | None,
) -> str:
    label = f"Сезон {season}"
    if year:
        label += f" ({year})"
    plex_episodes = (plex_seasons or {}).get(season)
    if not plex_episodes:
        return label
    label = f"{PLEX_HAVE_MARK} {label}"
    if tmdb_episodes and plex_episodes < tmdb_episodes:
        label += f" · {plex_episodes}/{tmdb_episodes} эп."
    return label


async def get_library() -> PlexLibrary:
    return await plex_library_index.get()


async def statuses_for(items: list[MediaItem]) -> dict[str, PlexStatus]:
    """Plex status per provider_id. Series found in Plex need their TMDB season
    list, fetched only for them and in parallel."""
    library = await get_library()
    statuses: dict[str, PlexStatus] = {}
    series_to_check: list[tuple[MediaItem, dict[int, int]]] = []

    for item in items:
        tmdb_id = tmdb_id_of(item)
        if tmdb_id is None:
            continue
        if not item.is_series:
            if library.has_movie(tmdb_id):
                statuses[item.provider_id] = PlexStatus.COMPLETE
        elif (seasons := library.show_seasons(tmdb_id)) is not None:
            series_to_check.append((item, seasons))

    if not series_to_check:
        return statuses

    provider = get_search_provider()
    details = await asyncio.gather(
        *(provider.get_details(item.provider_id) for item, _ in series_to_check),
        return_exceptions=True,
    )
    today = date.today()
    for (item, seasons), result in zip(series_to_check, details, strict=True):
        if isinstance(result, BaseException):
            logger.warning(
                "Could not get seasons for Plex mark",
                provider_id=item.provider_id,
                error_type=type(result).__name__,
            )
            # It is in Plex, we just can't tell whether it is all there.
            statuses[item.provider_id] = PlexStatus.PARTIAL if seasons else PlexStatus.MISSING
            continue
        detail: MediaDetails = result
        statuses[item.provider_id] = series_status(seasons, detail.seasons, today)
    return statuses


__all__ = [
    "PlexStatus",
    "get_library",
    "season_has_aired",
    "season_label",
    "series_status",
    "status_mark",
    "statuses_for",
    "tmdb_id_of",
]
