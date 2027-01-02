import ast
import asyncio
import logging
import os
import re
import time
import urllib.parse
from typing import Optional, cast, get_args

import aiohttp
from mal import (
    MEDIA_TYPE,
    SEASONAL_LIST_SORT,
    SEASONS,
    USER_ANIME_STATUS,
    USER_LIST_SORT,
    Anime,
    Auth,
    Client,
    User,
    WatchStatus,
)

import config
from app.lib.content_sync import (
    UpdateStatus,
    determine_watch_dates,
    handle_current_status,
)
from app.lib.mal_page import to_list_entry, to_page
from app.lib.metadata import parse_background, to_stremio_genres
from app.routes import manifest
from app.services.cinemeta_resolver import (
    cached_imdb_id,
    cinemeta_position,
    resolve_mal_to_imdb,
    resolve_many,
)
from config import Config

MAL_CALLBACK_URL = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/callback"
MAL_CLIENT_ID = os.environ.get("MAL_ID")
MAL_CLIENT_SECRET = os.environ.get("MAL_SECRET")

PROGRESS_LIST_URL = (
    "https://api.myanimelist.net/v2/users/@me/animelist"
    "?fields=list_status,num_episodes,media_type,start_date,alternative_titles"
    "&sort=list_updated_at&nsfw=true&limit=1000"
)
PROGRESS_MAX_PAGES = 10
ANIME_URL = "https://api.myanimelist.net/v2/anime"
FORUM_URL = "https://api.myanimelist.net/v2/forum/topics"
PAGE_FIELDS = (
    "title,main_picture,pictures,alternative_titles,mean,rank,popularity,"
    "num_list_users,num_favorites,synopsis,media_type,status,num_episodes,"
    "average_episode_duration,genres,studios,source,rating,start_season,"
    "start_date,end_date,videos,related_anime,recommendations,statistics,"
    "opening_themes,ending_themes,my_list_status"
)
PAGE_DISCUSSIONS = 6
# Time spent on finding IMDb IDs per request. The rest is done on the next one.
PROGRESS_LOOKUP_SECONDS = 6
PROGRESS_LOOKUP_CHUNK = 40
# Shows being watched get their IDs first.
PROGRESS_STATUS_ORDER = [
    "watching",
    "plan_to_watch",
    "on_hold",
    "completed",
    "dropped",
]


class MalService:
    def __init__(self):
        self._client: Optional[Client] = None

    async def start(self):
        if self._client:
            return self

        self._client = Client(
            client_id=MAL_CLIENT_ID,
            client_secret=MAL_CLIENT_SECRET,
            callback_url=MAL_CALLBACK_URL,
            session=aiohttp.ClientSession(),
        )

        if not self._client:
            raise RuntimeError("MAL client not initialized")
        return self

    async def stop(self):
        if self._client:
            await self._client.close()

    def get_auth(self):
        if not self._client:
            raise RuntimeError("MAL client not initialized")
        return self._client.get_auth()

    async def get_access_token(self, code: str, code_verifier: str) -> Auth:
        if not self._client:
            raise RuntimeError("MAL client not initialized")
        return await self._client.get_access_token(code, code_verifier)

    async def refresh_token(self, refresh_token: str) -> Auth:
        if not self._client:
            raise RuntimeError("MAL client not initialized")
        return await self._client.refresh_token(refresh_token)

    async def get_user_details(self, token: str) -> User:
        if not self._client:
            raise RuntimeError("MAL client not initialized")
        return await self._client.get_user_details(token=token)

    async def search_anime(
        self,
        *,
        query: str,
        limit: int = 100,
        offset: int = 0,
        nsfw: bool = False,
    ) -> list[Anime]:
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        if query and len(query) < 3:
            raise ValueError("Search query must be at least 3 characters long")

        return await self._client.search_anime(
            query=query, limit=limit, offset=offset, nsfw=nsfw
        )

    async def get_user_anime_list(
        self,
        *,
        token: str,
        limit: int = 100,
        offset: int = 0,
        sort: str = "list_updated_at",
        status: str = "plan_to_watch",
        nsfw: bool = False,
    ) -> list[Anime]:
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        sort = cast(USER_LIST_SORT, sort)
        if sort not in get_args(USER_LIST_SORT):
            raise ValueError("Invalid sort value")

        status = cast(USER_ANIME_STATUS, status)
        if status not in get_args(USER_ANIME_STATUS):
            raise ValueError("Invalid status value")

        return await self._client.get_user_anime_list(
            token=token,
            limit=limit,
            offset=offset,
            sort=sort,
            status=status,
            nsfw=nsfw,
        )

    async def get_progress(self, *, token: str) -> tuple[list[dict], int]:
        """
        The user's whole list with watched and total episodes per entry
        :param token: The user's access token
        :return: The entries, and how many still need an IMDb ID lookup
        """
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        items: list[dict] = []
        for page in range(PROGRESS_MAX_PAGES):
            # Not through get_user_anime_list: that stops at 200 entries and
            # asks for every detail of each anime.
            data = await self._client._get(
                f"{PROGRESS_LIST_URL}&offset={page * 1000}", token=token
            )
            items += data.get("data", [])
            if not data.get("paging", {}).get("next"):
                break

        listed = [
            (Anime(item["node"]), item["list_status"])
            for item in items
            if item.get("node", {}).get("id") and item.get("list_status")
        ]
        await self._lookup_imdb_ids(listed)

        entries = []
        pending = 0
        for anime, status in listed:
            known, imdb_id = cached_imdb_id(anime.id)
            pending += not known
            args = self._imdb_lookup_args(anime)
            season, offset = cinemeta_position(
                anime.id,
                imdb_id,
                [args["title"], anime.title.canonical],
                args["media_type"],
            )
            entries.append(
                {
                    "malId": int(anime.id),
                    "imdbId": imdb_id,
                    # The name the catalogs show for this entry.
                    "title": args["title"],
                    "season": season,
                    "offset": offset,
                    "watched": status.get("num_episodes_watched") or 0,
                    # MAL says 0 when it doesn't know the number yet.
                    "total": anime.num_episodes or None,
                    "status": status.get("status"),
                    "updatedAt": status.get("updated_at"),
                }
            )
        return entries, pending

    async def get_page(self, *, token: str, mal_id: int) -> dict:
        """What the page of an anime shows, with the user's own list entry."""
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        anime = await self._client._get(
            f"{ANIME_URL}/{mal_id}", params={"fields": PAGE_FIELDS}, token=token
        )
        return to_page(anime, await self._get_discussions(token, anime["title"]))

    async def _get_discussions(self, token: str, title: str) -> list[dict]:
        """Episode discussions. MAL's forum can only be searched by words."""
        prefix = f"{title} Episode"
        try:
            found = await self._client._get(
                FORUM_URL, params={"q": prefix, "limit": 50}, token=token
            )
        except Exception as e:
            # The page is fine without them.
            logging.warning("MAL forum search failed: %s", type(e).__name__)
            return []

        return [
            {
                "id": topic["id"],
                "title": topic["title"][len(title) :].strip(),
                "posts": topic.get("number_of_posts") or 0,
                "lastPostAt": topic.get("last_post_created_at"),
            }
            for topic in found.get("data", [])
            # The search also finds other seasons.
            if topic.get("title", "").startswith(prefix)
        ][:PAGE_DISCUSSIONS]

    async def edit_list_entry(self, *, token: str, mal_id: int, changes: dict) -> dict:
        """
        Adds the anime to the user's list, or changes its entry there
        :param changes: MAL's own fields: status, score, num_watched_episodes
        :return: The entry as it is now
        """
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        return to_list_entry(
            await self._client._put(
                f"{ANIME_URL}/{mal_id}/my_list_status", data=changes, token=token
            )
        )

    async def _lookup_imdb_ids(self, listed: list[tuple[Anime, dict]]) -> None:
        """Finds missing IMDb IDs for as long as one request may take."""

        def order(item: tuple[Anime, dict]) -> int:
            status = item[1].get("status")
            if status in PROGRESS_STATUS_ORDER:
                return PROGRESS_STATUS_ORDER.index(status)
            return len(PROGRESS_STATUS_ORDER)

        missing = [
            self._imdb_lookup_args(anime)
            for anime, _ in sorted(listed, key=order)
            if not cached_imdb_id(anime.id)[0]
        ]
        deadline = time.monotonic() + PROGRESS_LOOKUP_SECONDS

        for start in range(0, len(missing), PROGRESS_LOOKUP_CHUNK):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = missing[start : start + PROGRESS_LOOKUP_CHUNK]
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(resolve_many, chunk), remaining
                )
            except TimeoutError:
                break

    async def get_seasonal_anime_list(
        self,
        *,
        token: str,
        limit: int = 100,
        offset: int = 0,
        sort: str = "list_updated_at",
        nsfw: bool = False,
        year: int = 2026,
        season: str = "summer",
    ) -> list[Anime]:
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        sort = cast(SEASONAL_LIST_SORT, sort)
        if sort not in get_args(SEASONAL_LIST_SORT):
            raise ValueError("Invalid sort value")

        season = season.lower()
        season = cast(SEASONS, season)
        if season not in get_args(SEASONS):
            raise ValueError("Invalid season value")

        return await self._client.get_seasonal_anime_list(
            token=token,
            year=year,
            season=season,
            limit=limit,
            offset=offset,
            sort=sort,
            nsfw=nsfw,
        )

    async def get_anime_details(self, *, anime_id: str, token: str = "") -> Anime:
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        anime_id = re.sub(r"[^0-9]", "", str(anime_id))
        return await self._client.get_anime_details(
            token=token,
            anime_id=anime_id,
        )

    async def update_watch_status(
        self,
        *,
        token: str,
        anime_id: str,
        episode: int,
        status: USER_ANIME_STATUS,
        start_date: str = "",
        finish_date: str = "",
    ) -> WatchStatus:
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        return await self._client.update_watch_status(
            token=token,
            anime_id=anime_id,
            episode=episode,
            status=status,
            start_date=start_date,
            finish_date=finish_date,
        )

    async def sync_anime_status(
        self,
        *,
        token: str,
        anime_id: str,
        episode: int,
        sync_unlisted: bool = False,
    ) -> UpdateStatus:
        """
        Synchronize watched status for a specific anime with MyAnimeList.
        :param token: The user's access token
        :param anime_id: The ID of the anime
        :param episode: The current episode
        :param sync_unlisted: Whether to sync unlisted anime
        :return: UpdateStatus
        """
        if not self._client:
            raise RuntimeError("MAL client not initialized")

        anime = await self.get_anime_details(anime_id=anime_id, token=token)
        total_episodes = anime.num_episodes or 0
        num_episodes_watched = (
            anime.my_list_status.num_episodes_watched if anime.my_list_status else 0
        )

        current_watch_status = str(
            anime.my_list_status.status if anime.my_list_status else ""
        )

        if not sync_unlisted and not current_watch_status:
            return UpdateStatus.NOT_LIST

        if sync_unlisted and not current_watch_status:
            # Treat unlisted anime as watching if user wants it tracked
            current_watch_status = "watching"

        new_watch_status = handle_current_status(
            current_watch_status, episode, num_episodes_watched, total_episodes
        )
        new_watch_status = cast(USER_ANIME_STATUS, new_watch_status)
        if not new_watch_status:
            return UpdateStatus.NULL

        start_date, finish_date = determine_watch_dates(
            anime.my_list_status, episode, total_episodes
        )

        await self.update_watch_status(
            token=token,
            anime_id=anime_id,
            episode=episode,
            status=new_watch_status,
            start_date=start_date,
            finish_date=finish_date,
        )
        return UpdateStatus.OK

    def filter_anime(self, anime_list: list[Anime], genre: str = "") -> list[Anime]:
        if not genre:
            return anime_list
        return list(filter(lambda x: self._has_genre_tag(x, genre), anime_list))

    @staticmethod
    def _has_genre_tag(anime: Anime, genre: str = ""):
        decoded = urllib.parse.unquote(genre)

        try:
            if decoded.startswith("{") and decoded.endswith("}"):
                formatted = ast.literal_eval(decoded).get("name", decoded)
            else:
                formatted = decoded
        except (ValueError, SyntaxError):
            formatted = decoded

        return any(g and g.lower() == formatted.lower() for g in anime.genres)

    @staticmethod
    def _imdb_lookup_args(anime: Anime) -> dict:
        """Arguments for resolve_mal_to_imdb built from a MAL anime item."""
        title = anime.title
        return {
            "mal_id": anime.id,
            "title": title.english or title.canonical or "",
            "alt_titles": [
                title.canonical,
                *(title.synonyms or []),
                title.japanese,
            ],
            "year": anime.start_date.year if anime.start_date else None,
            "start_date": anime.start_date,
            "media_type": str(anime.media_type or "").strip().lower(),
        }

    async def prefetch_imdb_ids(self, anime_list: list[Anime]) -> None:
        """
        Resolve the IMDb IDs of a whole catalog page in parallel, off the
        event loop, so to_stremio_meta() only reads the resolver cache.
        """
        entries = [self._imdb_lookup_args(anime) for anime in anime_list if anime.id]

        if entries:
            await asyncio.to_thread(resolve_many, entries)

    def to_stremio_meta(
        self,
        *,
        anime: Anime,
        catalog_type: str = "anime",
        catalog_id: str = "plan_to_watch",
        transport_url: str = "",
    ):
        """
        Convert MAL anime item to a valid Stremio meta format
        :param anime: The MAL anime item to convert
        :param catalog_type: The type of catalog being referenced in the link meta object
        :param catalog_id: The id of catalog being referenced in the link meta object
        :param transport_url: The url to the addon's manifest.json
        :return: Stremio meta format
        """

        formatted_content_id = None

        if content_id := anime.id:
            imdb_id = resolve_mal_to_imdb(**self._imdb_lookup_args(anime))

            # Fall back to the original MAL ID format when no IMDb/Cinemeta
            # match was found.
            formatted_content_id = imdb_id or f"{config.MAL_ID_PREFIX}{content_id}"

        title = anime.title.english or anime.title.canonical
        synopsis = anime.synopsis
        poster = anime.main_picture() or anime.main_picture("medium")

        genres = [g for g in anime.genres if g and g in manifest.genres]
        stremio_genres, stremio_links = to_stremio_genres(
            genres,
            transport_url,
            catalog_type,
            catalog_id,
        )

        mean_score: Optional[str] = None
        if score := anime.mean:
            mean_score = str(score)

        start_date: Optional[str] = None
        if anime.start_date:
            start_date = str(anime.start_date.year)
            start_date += "-"

            if anime.end_date:
                start_date += str(anime.end_date.year)

        picture_objects = anime.pictures("large") or anime.pictures("medium")
        background = parse_background(picture_objects)

        valid_series_types: list[MEDIA_TYPE] = [
            "tv",
            "ona",
            "ova",
            "special",
            "unknown",
            "music",
        ]
        media_type: Optional[str] = None
        if anime.media_type:
            if anime.media_type.lower() in valid_series_types:
                media_type = "series"
            elif anime.media_type.lower() == "movie":
                media_type = "movie"

        return {
            "id": formatted_content_id,
            "name": title,
            "type": media_type,
            "genres": stremio_genres,
            "links": stremio_links,
            "poster": poster,
            "background": background if background else poster,
            "imdbRating": mean_score,
            "releaseInfo": start_date,
            "description": synopsis,
        }
