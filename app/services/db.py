import logging
from datetime import datetime, timedelta
from typing import Optional

import requests

from app.api.mal import MyAnimeListAPI
from app.db.db import db_backend

# After a failed renewal, wait this long before asking MAL again for that user.
RENEW_RETRY_DELAY = timedelta(minutes=10)
_renew_after: dict[str, datetime] = {}


def get_user(user_id: str) -> Optional[dict]:
    return db_backend.get_user(user_id)


def store_user(user_details: dict) -> bool:
    return db_backend.store_user(user_details)


def renew_session(user: dict) -> dict:
    """
    Gets new tokens from MyAnimeList with the stored refresh token, and stores them
    :param user: The stored user
    :return: The user with the new tokens
    """
    tokens = MyAnimeListAPI.refresh_token(user["refresh_token"])
    renewed = {key: value for key, value in user.items() if key != "_id"}
    renewed |= {
        "id": user["uid"],
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "expires_in": tokens["expires_in"],
        "last_updated": datetime.utcnow(),
    }
    if not store_user(renewed):
        logging.error("Renewed MAL session could not be stored")
    return renewed


def _try_renew_session(user: dict) -> Optional[dict]:
    user_id = user["uid"]
    now = datetime.utcnow()
    if now < _renew_after.get(user_id, now):
        return None

    try:
        return renew_session(user)
    except (requests.RequestException, KeyError, ValueError) as e:
        # Never log the exception's request: it holds the refresh token.
        logging.warning("MAL session renewal failed: %s", type(e).__name__)

    # Another request may have renewed it at the same moment.
    current = get_user(user_id)
    if current and current.get("last_updated") != user["last_updated"]:
        return current
    _renew_after[user_id] = now + RENEW_RETRY_DELAY
    return None


def get_valid_user(user_id: str) -> tuple[dict, Optional[str]]:
    user = get_user(user_id)
    if not user:
        return {}, "No user found. Please re-login to MyAnimeList."

    if (
        not user.get("last_updated")
        or not user.get("expires_in")
        or not user.get("access_token")
        or not user.get("refresh_token")
    ):
        return {}, "Invalid MAL session. Please refresh or login again."

    # Renew halfway: the refresh token may not outlive the access token by much.
    lifetime = timedelta(seconds=user["expires_in"])
    age = datetime.utcnow() - user["last_updated"]
    if age > lifetime / 2 and (renewed := _try_renew_session(user)):
        return renewed, None

    if age > lifetime:
        return {}, "MAL session expired. Please refresh or login again."
    return user, None
