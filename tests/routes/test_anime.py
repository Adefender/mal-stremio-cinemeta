import pytest
from mal import HTTPError, NotFoundError

import app.services.cinemeta_resolver as resolver

ANIME = {
    "id": 61987,
    "title": "Kusuriya no Hitorigoto 3rd Season",
    "alternative_titles": {"en": "The Apothecary Diaries Season 3"},
    "main_picture": {"medium": "m.jpg", "large": "main.jpg"},
    "pictures": [{"large": "other.jpg"}, {"large": "main.jpg"}],
    "mean": 8.38,
    "num_episodes": 12,
    "average_episode_duration": 1438,
    "genres": [{"id": 8, "name": "Drama"}],
    "start_season": {"year": 2026, "season": "fall"},
    "videos": [{"id": 1, "title": "PV 2", "url": "https://youtu.be/x"}],
    "related_anime": [
        {
            "node": {"id": 58514, "title": "2nd Season", "main_picture": None},
            "relation_type_formatted": "Prequel",
        }
    ],
    "statistics": {"status": {"watching": "76832"}},
    "opening_themes": [{"id": 1, "text": '"Song" by Artist'}],
    "my_list_status": {
        "status": "watching",
        "score": 9,
        "num_episodes_watched": 10,
        "updated_at": "2026-12-30T10:00:00+00:00",
    },
}
TOPICS = [
    {
        "id": 1,
        "title": "Kusuriya no Hitorigoto 3rd Season Episode 12 Discussion",
        "number_of_posts": 262,
        "last_post_created_at": "2027-01-02T03:05:11+00:00",
    },
    {"id": 2, "title": "Kusuriya no Hitorigoto 2nd Season Episode 23 Discussion"},
]


class Response:
    def __init__(self, status):
        self.status = status


@pytest.fixture
def mal(test_app, monkeypatch):
    monkeypatch.setattr(
        "app.routes.anime.get_valid_user", lambda _: ({"access_token": "t"}, None)
    )
    return test_app.mal._client


@pytest.mark.asyncio
async def test_page(client, mal):
    mal._get.side_effect = [ANIME, {"data": TOPICS}]

    response = await client.get("/123/anime/61987.json")
    page = await response.json

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert page["pictures"] == ["main.jpg", "other.jpg"]
    assert (page["episodes"], page["minutes"]) == (12, 23)
    assert page["related"] == [
        {
            "malId": 58514,
            "title": "2nd Season",
            "picture": None,
            "relation": "Prequel",
        }
    ]
    assert page["statistics"] == {"watching": 76832}
    assert page["openings"] == ['"Song" by Artist']
    # Only this season's.
    assert [(d["title"], d["posts"]) for d in page["discussions"]] == [
        ("Episode 12 Discussion", 262)
    ]
    assert page["list"]["watched"] == 10


@pytest.mark.asyncio
async def test_page_with_little_known_and_no_forum(client, mal):
    mal._get.side_effect = [
        {"id": 5, "title": "New", "num_episodes": 0},
        HTTPError(Response(500), "down", 500),
    ]

    page = await (await client.get("/123/anime/5.json")).json

    assert page["title"] == "New"
    assert page["episodes"] is None
    assert page["list"] is None
    assert page["discussions"] == page["videos"] == page["pictures"] == []


@pytest.mark.asyncio
async def test_unknown_anime(client, mal):
    mal._get.side_effect = NotFoundError(Response(404), "not found")

    assert (await client.get("/123/anime/5.json")).status_code == 404


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.asyncio
async def test_needs_a_user(client, mal, monkeypatch, method):
    monkeypatch.setattr("app.routes.anime.get_valid_user", lambda _: ({}, "No user"))

    body = {"json": {"score": 1}} if method == "post" else {}
    response = await getattr(client, method)("/123/anime/5.json", **body)

    assert response.status_code == 401
    mal._get.assert_not_called()
    mal._put.assert_not_called()


@pytest.mark.asyncio
async def test_edit(client, mal):
    mal._put.return_value = {
        "status": "completed",
        "score": 9,
        "num_episodes_watched": 12,
    }

    response = await client.post(
        "/123/anime/61987.json",
        json={"status": "completed", "score": 9, "watched": 12},
    )

    assert response.status_code == 200
    assert (await response.json)["list"]["watched"] == 12
    args, kwargs = mal._put.call_args
    assert args[0].endswith("/anime/61987/my_list_status")
    assert kwargs["data"] == {
        "status": "completed",
        "score": 9,
        "num_watched_episodes": 12,
    }


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"status": "gone"},
        {"score": 11},
        {"score": "9"},
        {"watched": -1},
        {"watched": True},
        {"status": "watching", "score": 99},
    ],
)
@pytest.mark.asyncio
async def test_invalid_edit_changes_nothing(client, mal, body):
    response = await client.post("/123/anime/5.json", json=body)

    assert response.status_code == 400
    mal._put.assert_not_called()


@pytest.mark.asyncio
async def test_browsers_may_edit(client):
    response = await client.options("/123/anime/5.json")

    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert "POST" in response.headers["Access-Control-Allow-Methods"]
    assert response.headers["Access-Control-Allow-Headers"] == "Content-Type"


def record(mal_id, season=None, offset=0, kind="TV"):
    entry = {"mal_id": mal_id, "type": kind}
    if season is not None:
        entry |= {"season": {"tvdb": season}, "episode_offset": {"tvdb": offset}}
    return entry


@pytest.mark.parametrize(
    "records, query, expected",
    [
        ([record(1, 1), record(2, 2)], "season=2", 2),
        ([record(1, 1), record(2, 1, 12)], "season=1", 1),
        ([record(1, 1), record(2, 1, 12)], "season=1&episode=13", 2),
        ([record(1, 1)], "season=3", None),
        # One Piece: no season, one entry.
        ([record(1), record(5, kind="MOVIE")], "season=22&episode=5", 1),
        ([record(1)], "season=0", None),
        ([record(5, kind="MOVIE")], "", 5),
        ([], "season=1", None),
    ],
)
@pytest.mark.asyncio
async def test_lookup(client, monkeypatch, records, query, expected):
    monkeypatch.setattr(resolver, "IMDB_INDEX", {"tt1": records})

    response = await client.get(f"/123/anime/lookup.json?imdb=tt1&{query}")

    assert (await response.json)["malId"] == expected


@pytest.mark.asyncio
async def test_lookup_needs_an_imdb_id(client):
    response = await client.get("/123/anime/lookup.json?imdb=1")

    assert response.status_code == 400
