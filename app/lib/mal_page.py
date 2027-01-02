"""Turns MAL's answers into what the apps show on an anime's page."""


def to_list_entry(status: dict | None) -> dict | None:
    """The user's own entry, or None when the anime isn't on the list."""
    if not status or not status.get("status"):
        return None
    return {
        "status": status["status"],
        "score": status.get("score") or 0,
        "watched": status.get("num_episodes_watched") or 0,
        "updatedAt": status.get("updated_at"),
    }


def to_page(anime: dict, discussions: list[dict]) -> dict:
    main_picture = _picture(anime.get("main_picture"))
    pictures = [main_picture, *map(_picture, anime.get("pictures") or [])]
    season = anime.get("start_season") or {}
    statistics = (anime.get("statistics") or {}).get("status") or {}

    return {
        "malId": anime["id"],
        "url": f"https://myanimelist.net/anime/{anime['id']}",
        "title": anime["title"],
        "english": (anime.get("alternative_titles") or {}).get("en") or None,
        "pictures": list(dict.fromkeys(filter(None, pictures))),
        "score": anime.get("mean"),
        "rank": anime.get("rank"),
        "popularity": anime.get("popularity"),
        "members": anime.get("num_list_users"),
        "favorites": anime.get("num_favorites"),
        "synopsis": anime.get("synopsis") or None,
        "type": anime.get("media_type"),
        "status": anime.get("status"),
        # MAL says 0 when it doesn't know a number yet.
        "episodes": anime.get("num_episodes") or None,
        "minutes": (anime.get("average_episode_duration") or 0) // 60 or None,
        "genres": _names(anime.get("genres")),
        "studios": _names(anime.get("studios")),
        "source": anime.get("source"),
        "rating": anime.get("rating"),
        "season": season.get("season"),
        "year": season.get("year"),
        "startDate": anime.get("start_date"),
        "endDate": anime.get("end_date"),
        "videos": [
            {
                "title": video.get("title"),
                "url": video["url"],
                "thumbnail": video.get("thumbnail"),
            }
            for video in anime.get("videos") or []
            if video.get("url")
        ],
        "related": [
            {**_node(item), "relation": item.get("relation_type_formatted")}
            for item in anime.get("related_anime") or []
        ],
        "recommendations": [
            {**_node(item), "votes": item.get("num_recommendations") or 0}
            for item in anime.get("recommendations") or []
        ],
        "openings": _texts(anime.get("opening_themes")),
        "endings": _texts(anime.get("ending_themes")),
        # These come as text.
        "statistics": {key: int(value or 0) for key, value in statistics.items()},
        "discussions": discussions,
        "list": to_list_entry(anime.get("my_list_status")),
    }


def _picture(picture: dict | None) -> str | None:
    picture = picture or {}
    return picture.get("large") or picture.get("medium")


def _node(item: dict) -> dict:
    node = item["node"]
    return {
        "malId": node["id"],
        "title": node["title"],
        "picture": _picture(node.get("main_picture")),
    }


def _names(items: list[dict] | None) -> list[str]:
    return [item["name"] for item in items or [] if item.get("name")]


def _texts(items: list[dict] | None) -> list[str]:
    return [item["text"] for item in items or [] if item.get("text")]
