import asyncio

import pytest
from mal import UnauthorizedError

import app.services.cinemeta_resolver as resolver
import app.services.mal_service as mal_service_module


def listed(mal_id, title, watched, total, status="watching", media_type="tv", en=None):
    return {
        "node": {
            "id": mal_id,
            "title": title,
            "alternative_titles": {"en": en or "", "ja": "", "synonyms": []},
            "media_type": media_type,
            "num_episodes": total,
            "start_date": "2026-10-01",
        },
        "list_status": {
            "status": status,
            "num_episodes_watched": watched,
            "updated_at": "2026-12-30T10:00:00+00:00",
        },
    }


@pytest.fixture
def mal_list(test_app, monkeypatch):
    """Serves the given MAL pages, with an empty ID mapping."""
    monkeypatch.setattr(resolver, "MAL_INDEX", {})
    monkeypatch.setattr(resolver, "MAL_RECORDS", {})
    monkeypatch.setattr(resolver, "IMDB_INDEX", {})

    def serve(*pages):
        test_app.mal._client._get.side_effect = [
            {
                "data": page,
                "paging": {"next": "more"} if index < len(pages) - 1 else {},
            }
            for index, page in enumerate(pages)
        ]

    return serve


def map_entry(monkeypatch, mal_id, imdb_id, season, offset=0):
    monkeypatch.setitem(resolver.MAL_INDEX, mal_id, imdb_id)
    monkeypatch.setitem(
        resolver.MAL_RECORDS,
        mal_id,
        {"season": {"tvdb": season}, "episode_offset": {"tvdb": offset}},
    )


async def get_entries(client):
    response = await client.get("/123/progress.json")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    return await response.json


@pytest.mark.asyncio
async def test_progress_of_each_season(client, mal_list, monkeypatch):
    map_entry(monkeypatch, 1, "tt1", 1)
    map_entry(monkeypatch, 2, "tt1", 2, offset=12)
    mal_list(
        [listed(2, "Ao no Hako Season 2", 10, 12, en="Blue Box Season 2")],
        [listed(1, "Ao no Hako", 25, 25, status="completed")],
    )

    data = await get_entries(client)

    assert data["pending"] == 0
    assert data["entries"][0] == {
        "malId": 2,
        "imdbId": "tt1",
        "title": "Blue Box Season 2",
        "season": 2,
        "offset": 12,
        "watched": 10,
        "total": 12,
        "status": "watching",
        "updatedAt": "2026-12-30T10:00:00+00:00",
    }
    assert data["entries"][1]["malId"] == 1
    assert data["entries"][1]["season"] == 1


@pytest.mark.asyncio
async def test_unknown_total_is_null(client, mal_list, monkeypatch):
    map_entry(monkeypatch, 1, "tt1", 1)
    mal_list([listed(1, "One Piece", 1100, 0)])

    assert (await get_entries(client))["entries"][0]["total"] is None


@pytest.mark.asyncio
async def test_slow_lookup_does_not_hold_the_answer(client, mal_list, monkeypatch):
    async def never(*_args):
        await asyncio.sleep(60)

    monkeypatch.setattr(mal_service_module, "PROGRESS_LOOKUP_SECONDS", 0.05)
    monkeypatch.setattr(mal_service_module.asyncio, "to_thread", never)
    mal_list([listed(5, "New Show", 1, 12)])

    assert (await get_entries(client))["pending"] == 1


@pytest.mark.asyncio
async def test_expired_mal_session(client, test_app):
    class Response:
        status = 401

    test_app.mal._client._get.side_effect = UnauthorizedError(Response(), "expired")

    response = await client.get("/123/progress.json")

    assert response.status_code == 401
    assert (await response.json)["entries"] == []


@pytest.mark.parametrize(
    "title, method, media_type, expected",
    [
        ("New Show", "title search", "tv", 1),
        ("New Show Season 2", "title search", "tv", 2),
        ("New Show Part 2", "title search", "tv", None),
        ("New Show Chibi", "other of MAL 9", "ona", None),
        ("New Show OVA", "title search", "ova", None),
    ],
)
def test_season_without_fribb(mal_list, title, method, media_type, expected):  # noqa: ARG001
    resolver.MAL_IMDB_CACHE.set(5, ("tt5", method), 60)

    season, offset = resolver.cinemeta_position(5, "tt5", [title], media_type)

    assert (season, offset) == (expected, 0)


@pytest.mark.parametrize("other_type, expected", [("TV", None), ("OVA", 1)])
def test_season_is_not_guessed_for_a_known_series(
    mal_list,  # noqa: ARG001
    monkeypatch,
    other_type,
    expected,
):
    monkeypatch.setitem(
        resolver.IMDB_INDEX, "tt5", [{"mal_id": 4, "type": other_type}]
    )
    resolver.MAL_IMDB_CACHE.set(5, ("tt5", "title search"), 60)

    position = resolver.cinemeta_position(5, "tt5", ["Show: Arc"], "tv")

    assert position == (expected, 0)


@pytest.mark.parametrize("others, expected", [([], "all"), ([2], None)])
def test_one_entry_for_all_seasons(mal_list, monkeypatch, others, expected):  # noqa: ARG001
    """One Piece is a single MAL entry. Bleach has a later one of its own."""
    monkeypatch.setitem(resolver.MAL_INDEX, 1, "tt1")
    records = [{"mal_id": mal_id, "type": "TV"} for mal_id in [1, *others]]
    monkeypatch.setitem(resolver.IMDB_INDEX, "tt1", records)

    assert resolver.cinemeta_position(1, "tt1", ["Show"], "tv") == (expected, 0)
