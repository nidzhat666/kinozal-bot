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


class TestBuildLibrary:
    def test_movies_and_show_seasons(self):
        movies = [{"Guid": [{"id": "tmdb://603"}]}, {"guid": "local://1"}]
        shows = [{"ratingKey": "10", "Guid": [{"id": "tmdb://1399"}]}]
        seasons = [
            {"parentRatingKey": "10", "index": 1, "leafCount": 10},
            {"parentRatingKey": "10", "index": 2, "leafCount": 4},
        ]

        library = build_library(movies, shows, seasons)

        assert library.has_movie(603)
        assert not library.has_movie(604)
        assert library.show_seasons(1399) == {1: 10, 2: 4}

    def test_specials_and_empty_seasons_are_ignored(self):
        shows = [{"ratingKey": 10, "Guid": [{"id": "tmdb://1399"}]}]
        seasons = [
            {"parentRatingKey": 10, "index": 0, "leafCount": 3},
            {"parentRatingKey": 10, "index": 1, "leafCount": 0},
        ]

        library = build_library([], shows, seasons)

        assert library.show_seasons(1399) == {}

    def test_same_show_in_two_sections_keeps_the_fuller_season(self):
        shows = [
            {"ratingKey": "10", "Guid": [{"id": "tmdb://1399"}]},
            {"ratingKey": "20", "Guid": [{"id": "tmdb://1399"}]},
        ]
        seasons = [
            {"parentRatingKey": "10", "index": 1, "leafCount": 3},
            {"parentRatingKey": "20", "index": 1, "leafCount": 10},
            {"parentRatingKey": "20", "index": 2, "leafCount": 5},
        ]

        library = build_library([], shows, seasons)

        assert library.show_seasons(1399) == {1: 10, 2: 5}
