"""Building the Plex index from /library/sections/*/all responses."""

from __future__ import annotations

from services.plex_services.library_index import build_library, extract_tmdb_id


class TestExtractTmdbId:
    def test_new_agent_guid_list(self):
        item = {
            "guid": "plex://movie/5d776825880197001ec967c8",
            "Guid": [{"id": "imdb://tt0133093"}, {"id": "tmdb://603"}],
        }

        assert extract_tmdb_id(item) == 603

    def test_legacy_themoviedb_agent(self):
        item = {"guid": "com.plexapp.agents.themoviedb://1399?lang=en"}

        assert extract_tmdb_id(item) == 1399

    def test_no_tmdb_id(self):
        item = {"guid": "com.plexapp.agents.thetvdb://121361?lang=en", "Guid": []}

        assert extract_tmdb_id(item) is None


def episodes(show_key, season: int, count: int) -> list[dict]:
    return [
        {"grandparentRatingKey": show_key, "parentIndex": season, "index": n}
        for n in range(1, count + 1)
    ]


class TestBuildLibrary:
    def test_movies_and_show_seasons(self):
        movies = [{"Guid": [{"id": "tmdb://603"}]}, {"guid": "local://1"}]
        shows = [{"ratingKey": "10", "Guid": [{"id": "tmdb://1399"}]}]

        library = build_library(movies, shows, episodes("10", 1, 10) + episodes("10", 2, 4))

        assert library.has_movie(603)
        assert not library.has_movie(604)
        assert library.show_seasons(1399) == {1: 10, 2: 4}

    def test_show_without_episodes_has_no_seasons(self):
        shows = [{"ratingKey": 10, "Guid": [{"id": "tmdb://1399"}]}]

        library = build_library([], shows, episodes(10, 0, 3))

        assert library.show_seasons(1399) == {}

    def test_episodes_of_unknown_shows_are_ignored(self):
        shows = [{"ratingKey": "10", "Guid": [{"id": "tmdb://1399"}]}]

        library = build_library([], shows, episodes("99", 1, 3))

        assert library.show_seasons(1399) == {}

    def test_same_show_in_two_sections_keeps_the_fuller_season(self):
        shows = [
            {"ratingKey": "10", "Guid": [{"id": "tmdb://1399"}]},
            {"ratingKey": "20", "Guid": [{"id": "tmdb://1399"}]},
        ]
        items = episodes("10", 1, 3) + episodes("20", 1, 10) + episodes("20", 2, 5)

        library = build_library([], shows, items)

        assert library.show_seasons(1399) == {1: 10, 2: 5}
