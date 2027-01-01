from mal import (
    BadRequestError,
    ForbiddenError,
    HTTPError,
    NotFoundError,
    UnauthorizedError,
)
from quart import Blueprint

from app.app import get_app
from app.routes.utils import log_error, respond_with
from app.services.db import get_valid_user

progress_bp = Blueprint("progress", __name__)


@progress_bp.route("/<user_id>/progress.json")
async def addon_progress(user_id: str):
    """
    The user's whole MAL list with episodes watched and total, for clients that
    show progress next to a title. Not part of the Stremio add-on protocol.

    "pending" counts entries whose IMDb ID wasn't looked up in time: asking
    again shortly gives the rest.
    """
    user, error = get_valid_user(user_id)
    if error:
        return _no_store(await respond_with({"entries": [], "message": error})), 401

    try:
        entries, pending = await get_app().mal.get_progress(
            token=user.get("access_token", "")
        )
    except (BadRequestError, UnauthorizedError, ForbiddenError, NotFoundError) as e:
        response = await respond_with({"entries": [], "message": e.message})
        return _no_store(response), e.code or 400
    except HTTPError as e:
        log_error("HTTP_ERROR", str(e), e.message, e.code)
        response = await respond_with({"entries": [], "message": "MyAnimeList failed"})
        return _no_store(response), 502

    return _no_store(await respond_with({"entries": entries, "pending": pending}))


def _no_store(response):
    # Progress changes with every episode, and the list is personal.
    response.headers["Cache-Control"] = "private, no-store"
    return response
