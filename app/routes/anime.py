import asyncio
import re

from mal import (
    BadRequestError,
    ForbiddenError,
    HTTPError,
    NotFoundError,
    UnauthorizedError,
)
from quart import Blueprint, request

from app.app import get_app
from app.routes.utils import log_error, respond_with
from app.services.cinemeta_resolver import mal_id_of_episode
from app.services.db import get_valid_user

anime_bp = Blueprint("anime", __name__)

LIST_STATUSES = {"watching", "completed", "on_hold", "dropped", "plan_to_watch"}


@anime_bp.route("/<user_id>/anime/lookup.json")
async def addon_anime_lookup(user_id: str):  # noqa: ARG001
    """The MAL entry of an IMDb title, for shows that aren't on the user's list."""
    imdb_id = request.args.get("imdb", "")
    if not re.fullmatch(r"tt\d+", imdb_id):
        return await respond_with({"malId": None, "message": "Invalid IMDb ID"}), 400

    mal_id = await asyncio.to_thread(
        mal_id_of_episode,
        imdb_id,
        request.args.get("season", type=int),
        request.args.get("episode", default=1, type=int),
    )
    return await respond_with({"malId": mal_id}, cache_max_age=3600)


@anime_bp.route(
    "/<user_id>/anime/<int:mal_id>.json",
    methods=["GET", "POST"],
    provide_automatic_options=False,
)
async def addon_anime(user_id: str, mal_id: int):
    """
    GET: what a MAL page shows about an anime, with the user's own entry.
    POST: changes the user's entry, from JSON with any of status, score, watched.

    Not part of the Stremio add-on protocol.
    """
    changes = None
    if request.method == "POST":
        changes = _parse_changes(await request.get_json(force=True, silent=True))
        if not changes:
            return await _answer({"message": "Nothing valid to change"}, 400)

    user, error = get_valid_user(user_id)
    if error:
        return await _answer({"message": error}, 401)

    token = user.get("access_token", "")
    try:
        if changes:
            entry = await get_app().mal.edit_list_entry(
                token=token, mal_id=mal_id, changes=changes
            )
            return await _answer({"list": entry})
        return await _answer(await get_app().mal.get_page(token=token, mal_id=mal_id))
    except (BadRequestError, UnauthorizedError, ForbiddenError, NotFoundError) as e:
        return await _answer({"message": e.message}, e.code or 400)
    except HTTPError as e:
        log_error("HTTP_ERROR", str(e), e.message, e.code)
        return await _answer({"message": "MyAnimeList failed"}, 502)


@anime_bp.route("/<user_id>/anime/<int:mal_id>.json", methods=["OPTIONS"])
async def addon_anime_preflight(user_id: str, mal_id: int):  # noqa: ARG001
    """Browsers ask this before they send an edit."""
    response = await respond_with({})
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


def _parse_changes(body) -> dict | None:
    """The fields for MAL, or None when anything in the body is not valid."""
    if not isinstance(body, dict):
        return None

    def number(value, top):
        return type(value) is int and 0 <= value <= top

    changes = {}
    if "status" in body:
        if body["status"] not in LIST_STATUSES:
            return None
        changes["status"] = body["status"]
    if "score" in body:
        if not number(body["score"], 10):
            return None
        changes["score"] = body["score"]
    if "watched" in body:
        if not number(body["watched"], 9999):
            return None
        changes["num_watched_episodes"] = body["watched"]
    return changes


async def _answer(data: dict, code: int = 200):
    response = await respond_with(data)
    # The user's own entry is in it, and changes.
    response.headers["Cache-Control"] = "private, no-store"
    return response, code
