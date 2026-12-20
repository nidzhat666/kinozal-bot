"""Plex marks next to search results and seasons."""

from __future__ import annotations

from datetime import date

from models.search_provider_types import SeasonDetails
from utilities.plex_marks import PlexStatus, season_label, series_status, status_mark

TODAY = date(2026, 12, 20)


def season(number: int, air_date: date | None, episodes: int = 10) -> SeasonDetails:
    return SeasonDetails(
        season_number=number,
        year=air_date.year if air_date else None,
        air_date=air_date,
        episodes_count=episodes,
    )


TMDB_SEASONS = [season(1, date(2020, 1, 1)), season(2, date(2022, 1, 1))]


class TestSeriesStatus:
    def test_not_in_plex(self):
        assert series_status(None, TMDB_SEASONS, TODAY) is PlexStatus.MISSING

    def test_in_plex_without_episodes(self):
        assert series_status({}, TMDB_SEASONS, TODAY) is PlexStatus.MISSING

    def test_all_aired_seasons(self):
        assert series_status({1: 10, 2: 10}, TMDB_SEASONS, TODAY) is PlexStatus.COMPLETE

    def test_some_seasons(self):
        assert series_status({1: 10}, TMDB_SEASONS, TODAY) is PlexStatus.PARTIAL

    def test_announced_season_does_not_count(self):
        """Given a season 3 that airs next year, when 1-2 are in Plex, then it's complete."""
        seasons = [*TMDB_SEASONS, season(3, date(2027, 3, 1)), season(4, None)]

        assert series_status({1: 10, 2: 10}, seasons, TODAY) is PlexStatus.COMPLETE

    def test_no_tmdb_seasons_but_in_plex(self):
        assert series_status({1: 5}, [], TODAY) is PlexStatus.PARTIAL


class TestMarks:
    def test_status_marks(self):
        assert status_mark(PlexStatus.COMPLETE) == "✅"
        assert status_mark(PlexStatus.PARTIAL) == "🟡"
        assert status_mark(PlexStatus.MISSING) == ""
        assert status_mark(None) == ""

    def test_season_not_in_plex(self):
        assert season_label(3, 2024, {1: 10}, 8) == "Сезон 3 (2024)"

    def test_full_season(self):
        assert season_label(1, 2020, {1: 10}, 10) == "✅ Сезон 1 (2020)"

    def test_incomplete_season_shows_counts(self):
        assert season_label(2, None, {2: 4}, 10) == "✅ Сезон 2 · 4/10 эп."
