"""
Tests for MAL -> IMDb/Cinemeta resolution.

All HTTP goes through a fake router, so these tests never touch the network.
The fixtures mirror real Winter 2027 cases that used to come back as mal: IDs.
"""

import re
from urllib.parse import unquote

import pytest
import requests

import app.services.cinemeta_resolver as resolver
from app.services.cinemeta_resolver import (
    evaluate_candidate,
    parse_sequel,
    resolve_mal_to_imdb,
    resolve_many,
    title_similarity,
    titles_belong_to_series,
)

ANIME_META = {"country": "Japan", "language": "Japanese", "genres": ["Animation"]}


class FakeWeb:
    """Routes resolver HTTP calls to canned responses and records them."""

    def __init__(self):
        self.suggestions = {}  # normalized query -> list of IMDb suggestions
        self.cinemeta = {}  # (kind, imdb_id) -> meta dict
        self.tvmaze = {}  # tvdb id -> imdb id
        self.wikidata = {}  # mal id -> imdb id
        self.mal = {}  # mal id -> MAL API anime details
        self.mal_down = False
        self.cinemeta_down = False
        self.calls = []

    def __call__(self, url, params=None, data=None, **_kwargs):
        self.calls.append(url)

        if "suggestion" in url:
            query = unquote(re.search(r"/x/(.+)\.json$", url).group(1))
            return {"d": self.suggestions.get(query, [])}

        if "cinemeta" in url:
            if self.cinemeta_down:
                raise requests.RequestException("down")
            kind, imdb_id = re.search(r"/meta/(\w+)/(tt\d+)\.json$", url).groups()
            meta = self.cinemeta.get((kind, imdb_id))
            return {"meta": {"id": imdb_id, **meta}} if meta else {}

        if "tvmaze" in url:
            imdb_id = self.tvmaze.get(int(params["thetvdb"]))
            return {"externals": {"imdb": imdb_id}} if imdb_id else None

        if "myanimelist" in url:
            if self.mal_down:
                raise requests.RequestException("down")
            return self.mal.get(int(re.search(r"/anime/(\d+)", url).group(1)))

        if "wikidata" in url:
            asked = [int(m) for m in re.findall(r'"(\d+)"', data["query"])]
            rows = [
                {"mal": {"value": str(m)}, "imdb": {"value": self.wikidata[m]}}
                for m in asked
                if m in self.wikidata
            ]
            return {"results": {"bindings": rows}}

        raise AssertionError(f"unexpected request: {url}")


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    monkeypatch.setattr(resolver, "_http_get_json", fake)
    monkeypatch.setattr(resolver, "JIKAN_DELAY", 0)
    monkeypatch.setenv("MAL_ID", "test-client-id")

    for cache in (
        resolver.MAL_IMDB_CACHE,
        resolver.IMDB_SUGGESTION_CACHE,
        resolver.CINEMETA_META_CACHE,
        resolver.TVMAZE_CACHE,
        resolver.WIKIDATA_CACHE,
        resolver.JIKAN_CACHE,
        resolver.MAL_DETAILS_CACHE,
    ):
        cache.clear()

    # Start every test from empty mapping indexes.
    monkeypatch.setattr(resolver, "MAL_INDEX", {})
    monkeypatch.setattr(resolver, "MAL_RECORDS", {})
    monkeypatch.setattr(resolver, "TVDB_IMDB_INDEX", {})
    return fake


def suggestion(imdb_id, title, year, qid="tvSeries"):
    return {"id": imdb_id, "l": title, "y": year, "qid": qid}


# ------------------------------------------------------------
# Pure helpers
# ------------------------------------------------------------


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Koori no Jouheki 2nd Season", ("koori no jouheki", 2)),
        ("The Ramparts of Ice Season 2", ("the ramparts of ice", 2)),
        (
            "Chitose-kun wa Ramune Bin no Naka Part 2",
            ("chitose kun wa ramune bin no naka", 2),
        ),
        ("Overlord IV", ("overlord", 4)),
        ("Cang Yuan Tu 3", ("cang yuan tu", 3)),
        ("Yami Shibai 18", ("yami shibai", 18)),
        ("Kizuguchi to Houtai", ("kizuguchi to houtai", None)),
        ("Some Show Season 1", ("some show season 1", None)),
    ],
)
def test_parse_sequel(title, expected):
    assert parse_sequel(title) == expected


def test_title_similarity_ignores_punctuation_and_order():
    assert title_similarity("Wound & Bandage", "Wound and Bandage") == 1.0
    assert title_similarity("Re:Zero", "re zero") == 1.0
    assert title_similarity("Spirit Circle", "Circle Spirit") == 1.0
    assert title_similarity("Funbarus", "Funhaus") < 0.85


def test_same_title_same_year_is_accepted():
    accepted, _ = evaluate_candidate(
        titles=["Wound & Bandage", "Kizuguchi to Houtai"],
        year=2027,
        media_type="tv",
        candidate_titles=["Kizuguchi to Houtai"],
        candidate_year=2027,
    )
    assert accepted


def test_same_title_different_year_is_rejected():
    """A remake / unrelated show with the same name is not this entry."""
    accepted, _ = evaluate_candidate(
        titles=["Magic Knight Rayearth (2026)", "Magic Knight Rayearth"],
        year=2026,
        media_type="tv",
        candidate_titles=["Magic Knight Rayearth"],
        candidate_year=1994,
    )
    assert not accepted


def test_sequel_maps_to_earlier_show_with_same_base_title():
    accepted, _ = evaluate_candidate(
        titles=["Sakamoto Days Season 2", "Sakamoto Days 2nd Season"],
        year=2027,
        media_type="tv",
        candidate_titles=["Sakamoto Days"],
        candidate_year=2025,
        sequel_number=2,
    )
    assert accepted


def test_sequel_never_maps_to_a_show_that_started_later():
    accepted, _ = evaluate_candidate(
        titles=["Sakamoto Days Season 2"],
        year=2025,
        media_type="tv",
        candidate_titles=["Sakamoto Days"],
        candidate_year=2027,
        sequel_number=2,
    )
    assert not accepted


def test_sequel_needs_close_base_title():
    accepted, _ = evaluate_candidate(
        titles=["Jueshi Zhan Hun 2nd Season", "Super Heroic Spirit Season 2"],
        year=2026,
        media_type="ona",
        candidate_titles=["Super Trio Series"],
        candidate_year=1995,
        sequel_number=2,
    )
    assert not accepted


def test_movies_do_not_use_the_sequel_rule():
    accepted, _ = evaluate_candidate(
        titles=["Some Film 2"],
        year=2026,
        media_type="movie",
        candidate_titles=["Some Film"],
        candidate_year=2020,
        sequel_number=2,
    )
    assert not accepted


def test_exact_sequel_entry_beats_parent_show():
    _, own = evaluate_candidate(
        titles=["The Great Ruler 2"],
        year=2026,
        media_type="ona",
        candidate_titles=["The Great Ruler 2"],
        candidate_year=2026,
        sequel_number=2,
    )
    _, parent = evaluate_candidate(
        titles=["The Great Ruler 2"],
        year=2026,
        media_type="ona",
        candidate_titles=["The Great Ruler"],
        candidate_year=2023,
        sequel_number=2,
    )
    assert own > parent


# ------------------------------------------------------------
# resolve_mal_to_imdb
# ------------------------------------------------------------


def test_fribb_mapping_is_used_first(web, monkeypatch):
    monkeypatch.setitem(resolver.MAL_INDEX, 1, "tt0213338")
    assert resolve_mal_to_imdb(1, title="Cowboy Bebop") == "tt0213338"
    assert web.calls == []


def test_title_search_uses_romaji_title(web):
    """MAL 64600: IMDb lists the show under its romaji title only."""
    web.suggestions["kizuguchi to houtai"] = [
        suggestion("tt49560901", "Kizuguchi to Houtai", 2027)
    ]
    web.cinemeta[("series", "tt49560901")] = {"name": "Wound & Bandage", **ANIME_META}

    imdb_id = resolve_mal_to_imdb(
        64600,
        title="Wound & Bandage",
        alt_titles=["Kizuguchi to Houtai"],
        year=2027,
        media_type="tv",
    )

    assert imdb_id == "tt49560901"


def test_tvdb_id_is_bridged_through_tvmaze(web, monkeypatch):
    """MAL 63476: Fribb only knows the TVDB ID; TVmaze knows the IMDb ID."""
    monkeypatch.setitem(
        resolver.MAL_RECORDS,
        63476,
        {"type": "TV", "mal_id": 63476, "tvdb_id": 473974, "season": {"tvdb": 1}},
    )
    web.tvmaze[473974] = "tt48281893"
    web.cinemeta[("series", "tt48281893")] = {
        "name": "The Final-Boss Prince",
        **ANIME_META,
    }

    imdb_id = resolve_mal_to_imdb(
        63476,
        title="The Final-Boss Prince Is Somehow Obsessed with the Chubby Villainess",
        year=2027,
        media_type="tv",
    )

    assert imdb_id == "tt48281893"


def test_tvdb_bridge_reuses_imdb_of_earlier_season(web, monkeypatch):
    monkeypatch.setitem(
        resolver.MAL_RECORDS,
        64534,
        {"type": "TV", "mal_id": 64534, "tvdb_id": 1000, "season": {"tvdb": 2}},
    )
    monkeypatch.setitem(resolver.TVDB_IMDB_INDEX, 1000, {"tt39123061"})
    web.cinemeta[("series", "tt39123061")] = {
        "name": "The Ramparts of Ice",
        **ANIME_META,
    }

    assert resolve_mal_to_imdb(64534, title="x", media_type="tv") == "tt39123061"
    assert not any("tvmaze" in call for call in web.calls)


def test_wikidata_mapping_is_used(web):
    web.wikidata[62907] = "tt43691343"
    web.cinemeta[("series", "tt43691343")] = {"name": "Uncle's Obsession", **ANIME_META}

    assert resolve_mal_to_imdb(62907, title="Uncle's Obsession", media_type="tv") == (
        "tt43691343"
    )


def test_ids_missing_on_cinemeta_are_not_used(web):
    """A correct IMDb ID Cinemeta doesn't serve would open an empty page."""
    web.wikidata[64744] = "tt53363874"
    web.suggestions["josemaru"] = [suggestion("tt53363874", "Josemaru", 2027)]

    assert (
        resolve_mal_to_imdb(64744, title="Josemaru", year=2027, media_type="tv") is None
    )


def test_live_action_namesake_is_rejected(web):
    """MAL 65141 "Asura 2" must not become the live-action drama "Asura"."""
    web.suggestions["asura 2"] = [suggestion("tt34570673", "Asura", 2025)]
    web.suggestions["asura"] = web.suggestions["asura 2"]
    web.cinemeta[("series", "tt34570673")] = {
        "name": "Asura",
        "country": "Japan",
        "genres": ["Drama"],
    }

    assert (
        resolve_mal_to_imdb(65141, title="Asura 2", year=2026, media_type="ona") is None
    )


def test_non_asian_namesake_is_rejected(web):
    web.suggestions["funbarus"] = [suggestion("tt5791768", "Funbarus", 2026)]
    web.cinemeta[("series", "tt5791768")] = {
        "name": "Funbarus",
        "country": "United States",
        "language": "English",
    }

    assert (
        resolve_mal_to_imdb(64981, title="Funbarus", year=2026, media_type="tv") is None
    )


def test_tmdb_mismatch_rejects_candidate(web, monkeypatch):
    monkeypatch.setitem(
        resolver.MAL_RECORDS, 32353, {"mal_id": 32353, "themoviedb_id": {"tv": 66569}}
    )
    web.suggestions["bono bono"] = [suggestion("tt12987468", "Bonobono", 2016)]
    web.cinemeta[("series", "tt12987468")] = {"moviedb_id": 1, **ANIME_META}

    assert (
        resolve_mal_to_imdb(32353, title="Bono Bono", year=2016, media_type="tv")
        is None
    )


def test_music_videos_get_no_title_search(web):
    assert (
        resolve_mal_to_imdb(65599, title="Evergreen", year=2026, media_type="music")
        is None
    )
    assert not any("suggestion" in call for call in web.calls)


def test_misses_are_cached(web):
    assert (
        resolve_mal_to_imdb(1, title="Nothing Here", year=2026, media_type="tv") is None
    )
    calls = len(web.calls)
    assert (
        resolve_mal_to_imdb(1, title="Nothing Here", year=2026, media_type="tv") is None
    )
    assert len(web.calls) == calls


def test_cinemeta_outage_is_not_cached_as_miss(web):
    web.suggestions["wound and bandage"] = [
        suggestion("tt49560901", "Wound & Bandage", 2027)
    ]
    web.cinemeta[("series", "tt49560901")] = {"name": "Wound & Bandage", **ANIME_META}
    web.cinemeta_down = True

    assert (
        resolve_mal_to_imdb(64600, title="Wound & Bandage", year=2027, media_type="tv")
        is None
    )

    web.cinemeta_down = False
    resolver.CINEMETA_META_CACHE.clear()
    assert resolve_mal_to_imdb(
        64600, title="Wound & Bandage", year=2027, media_type="tv"
    ) == ("tt49560901")


def test_resolve_many_batches_wikidata(web):
    web.wikidata[10] = "tt0000010"
    web.cinemeta[("series", "tt0000010")] = ANIME_META

    result = resolve_many(
        [
            {"mal_id": 10, "title": "A", "media_type": "tv"},
            {"mal_id": 11, "title": "B", "media_type": "music"},
        ]
    )

    assert result == {10: "tt0000010", 11: None}
    assert sum("wikidata" in call for call in web.calls) == 1


# ------------------------------------------------------------
# ONA / OVA -> original series through MAL relations
# ------------------------------------------------------------


def mal_details(
    mal_id, title, media_type, start_date, en=None, synonyms=(), related=()
):
    return {
        "id": mal_id,
        "title": title,
        "alternative_titles": {"en": en, "synonyms": list(synonyms)},
        "media_type": media_type,
        "start_date": start_date,
        "related_anime": [
            {"node": {"id": rid, "title": ""}, "relation_type": rtype}
            for rid, rtype in related
        ],
    }


@pytest.fixture
def apothecary(web, monkeypatch):
    """MAL 65119 (chibi ONA) -> 'other' -> 61987 (TV season 3, in Fribb)."""
    monkeypatch.setitem(resolver.MAL_INDEX, 61987, "tt26743760")
    web.cinemeta[("series", "tt26743760")] = {
        "name": "The Apothecary Diaries",
        "releaseInfo": "2023-",
        **ANIME_META,
    }
    web.mal[65119] = mal_details(
        65119,
        "Maomao no Hitorigoto 3rd Season",
        "ona",
        "2026-10-05",
        synonyms=["The Apothecary Diaries Chibi Anime", "Maomao's Monologue Season 3"],
        related=[(60749, "prequel"), (61987, "other")],
    )
    web.mal[60749] = mal_details(
        60749, "Maomao no Hitorigoto 2nd Season", "ona", "2025-01-10"
    )
    web.mal[61987] = mal_details(
        61987,
        "Kusuriya no Hitorigoto 3rd Season",
        "tv",
        "2026-10-03",
        en="The Apothecary Diaries Season 3",
    )
    return web


def resolve_chibi():
    return resolve_mal_to_imdb(
        65119,
        title="Maomao no Hitorigoto 3rd Season",
        alt_titles=[
            "The Apothecary Diaries Chibi Anime",
            "Maomao's Monologue Season 3",
        ],
        start_date="2026-10-05",
        media_type="ona",
    )


@pytest.mark.parametrize(
    "entry, series, expected",
    [
        (["The Apothecary Diaries Chibi Anime"], ["The Apothecary Diaries"], True),
        (["Hotaru no Yomeiri: Choitashi"], ["Hotaru no Yomeiri"], True),
        (["Maomao's Monologue Season 3"], ["Kusuriya no Hitorigoto 3rd Season"], False),
        (["Sakamoto Days Special"], ["Sakamoto Days Season 2"], True),
        (["Hello! Pikmin"], ["Pikmin"], False),
        (["Super Mario Collab CM"], ["Mario"], False),
    ],
)
def test_titles_belong_to_series(entry, series, expected):
    assert titles_belong_to_series(entry, series) is expected


@pytest.mark.usefixtures("apothecary")
def test_chibi_ona_maps_to_original_series():
    assert resolve_chibi() == "tt26743760"
    assert "other of MAL 61987" in resolver.MAL_IMDB_CACHE.get(65119)[1]


def test_ona_with_own_imdb_entry_keeps_it(apothecary):
    apothecary.suggestions["the apothecary diaries chibi anime"] = [
        suggestion("tt99999999", "The Apothecary Diaries Chibi Anime", 2026)
    ]
    apothecary.cinemeta[("series", "tt99999999")] = {
        "name": "The Apothecary Diaries Chibi Anime",
        **ANIME_META,
    }

    assert resolve_chibi() == "tt99999999"


def test_relation_with_unrelated_title_is_rejected(web, monkeypatch):
    """An 'other' relation (e.g. a collaboration) to a differently named show."""
    monkeypatch.setitem(resolver.MAL_INDEX, 2, "tt0000002")
    web.cinemeta[("series", "tt0000002")] = {"name": "Other Show", **ANIME_META}
    web.mal[1] = mal_details(
        1, "Collab Shorts", "ona", "2026-10-01", related=[(2, "other")]
    )
    web.mal[2] = mal_details(2, "Other Show", "tv", "2020-01-01")

    assert (
        resolve_mal_to_imdb(
            1, title="Collab Shorts", start_date="2026-10-01", media_type="ona"
        )
        is None
    )


def test_related_series_that_started_later_is_rejected(web, monkeypatch):
    monkeypatch.setitem(resolver.MAL_INDEX, 2, "tt0000002")
    web.cinemeta[("series", "tt0000002")] = {"name": "Big Show", **ANIME_META}
    web.mal[1] = mal_details(
        1, "Big Show Pilot", "ona", "2025-01-01", related=[(2, "other")]
    )
    web.mal[2] = mal_details(2, "Big Show", "tv", "2026-04-01")

    assert (
        resolve_mal_to_imdb(
            1, title="Big Show Pilot", start_date="2025-01-01", media_type="ona"
        )
        is None
    )


def test_related_movie_is_not_used(web, monkeypatch):
    monkeypatch.setitem(resolver.MAL_INDEX, 2, "tt0000002")
    web.cinemeta[("series", "tt0000002")] = {"name": "Big Show", **ANIME_META}
    web.mal[1] = mal_details(
        1, "Big Show Shorts", "ona", "2026-01-01", related=[(2, "parent_story")]
    )
    web.mal[2] = mal_details(2, "Big Show", "movie", "2020-01-01")

    assert (
        resolve_mal_to_imdb(
            1, title="Big Show Shorts", start_date="2026-01-01", media_type="ona"
        )
        is None
    )


def test_relations_are_followed_through_a_previous_ona(web, monkeypatch):
    """Chibi season 2 -> prequel chibi season 1 -> 'other' -> TV series."""
    monkeypatch.setitem(resolver.MAL_INDEX, 3, "tt0000003")
    web.cinemeta[("series", "tt0000003")] = {"name": "Big Show", **ANIME_META}
    web.mal[1] = mal_details(
        1, "Big Show Chibi 2", "ona", "2026-01-01", related=[(2, "prequel")]
    )
    web.mal[2] = mal_details(
        2, "Big Show Chibi", "ona", "2024-01-01", related=[(3, "other")]
    )
    web.mal[3] = mal_details(3, "Big Show", "tv", "2023-01-01")

    assert (
        resolve_mal_to_imdb(
            1, title="Big Show Chibi 2", start_date="2026-01-01", media_type="ona"
        )
        == "tt0000003"
    )


def test_tv_entries_do_not_follow_relations(apothecary):
    assert (
        resolve_mal_to_imdb(
            65119,
            title="Maomao no Hitorigoto 3rd Season",
            alt_titles=["The Apothecary Diaries Chibi Anime"],
            start_date="2026-10-05",
            media_type="tv",
        )
        is None
    )
    assert not any("myanimelist" in call for call in apothecary.calls)


def test_mal_outage_is_not_cached(apothecary):
    apothecary.mal_down = True
    assert resolve_chibi() is None
    assert resolver.MAL_IMDB_CACHE.get(65119) is None

    apothecary.mal_down = False
    assert resolve_chibi() == "tt26743760"


@pytest.mark.usefixtures("apothecary")
def test_no_mal_client_id_keeps_mal_fallback(monkeypatch):
    monkeypatch.delenv("MAL_ID")
    assert resolve_chibi() is None


@pytest.mark.parametrize(
    "season, offset, content_id, expected",
    [
        # The Apothecary Diaries: season 3 on TVDB, episodes 49-60 of TMDB's season 1.
        ({"tvdb": 3, "tmdb": 1}, {"tmdb": 48}, "tt1:3:10", 10),
        ({"tvdb": 3, "tmdb": 1}, {"tvdb": 12, "tmdb": 59}, "tt1:3:13", 1),
        # Only TMDB's numbers are known.
        ({"tmdb": 1}, {"tmdb": 12}, "tt1:1:13", 1),
    ],
)
def test_episode_offset_belongs_to_its_season(
    monkeypatch, season, offset, content_id, expected
):
    record = {"mal_id": 7, "type": "TV", "season": season, "episode_offset": offset}
    monkeypatch.setattr(resolver, "IMDB_INDEX", {"tt1": [record]})

    resolved = resolver.resolve_cinemeta_episode(content_id)

    assert (resolved["mal_id"], resolved["episode"]) == (7, expected)
