"""
Resolve MyAnimeList entries to Cinemeta (IMDb ``tt``) IDs, and Cinemeta
episodes back to MyAnimeList entries.

MAL -> IMDb resolution order (first hit wins):

1. Fribb anime-lists ``anime-list-full.json``: MAL -> IMDb.
2. Wikidata: MAL anime ID (P4086) -> IMDb ID (P345).
3. TVDB bridge: Fribb's TVDB ID for the entry -> IMDb, either through
   another Fribb record of the same TVDB series or through TVmaze.
4. Title search on IMDb suggestions, using every MAL title (English,
   romaji, synonyms), with year, type and sequel checks. A candidate is
   only accepted after Cinemeta confirms it exists with the right type,
   is an East Asian production, and (when Fribb knows one) carries the
   same TMDB ID.

Steps 2-4 must also pass the Cinemeta existence check, so the catalog never
links to a ``tt`` ID that Stremio cannot open. Anything that fails all steps
keeps its ``mal:<id>`` ID.
"""

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

FRIBB_FILE = Path(__file__).resolve().parents[2] / "anime-list-full.json"

CINEMETA_META_URL = "https://v3-cinemeta.strem.io/meta/{kind}/{imdb_id}.json"
# Kept for backwards compatibility with older callers.
CINEMETA_URL = CINEMETA_META_URL.replace("{kind}", "series")

SHIKIMORI_SEARCH_URL = "https://shikimori.one/api/animes"

JIKAN_ANIME_URL = "https://api.jikan.moe/v4/anime/{mal_id}"
IMDB_SUGGESTION_URL = "https://v3.sg.media-imdb.com/suggestion/x/{query}.json"
TVMAZE_TVDB_LOOKUP_URL = "https://api.tvmaze.com/lookup/shows"
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
MAL_ANIME_URL = "https://api.myanimelist.net/v2/anime/{mal_id}"
MAL_DETAIL_FIELDS = "alternative_titles,start_date,media_type,related_anime"

SHIKIMORI_MAX_CANDIDATES = 5
SHIKIMORI_DELAY = 0.5

JIKAN_DELAY = 0.35

# How long resolved / unresolved MAL IDs stay cached. Misses expire sooner
# so that shows which get an IMDb entry later are picked up.
HIT_TTL = 7 * 24 * 3600
MISS_TTL = 6 * 3600
LOOKUP_TTL = 24 * 3600
CACHE_MAX_ENTRIES = 50_000

# Parallel lookups when a whole catalog page is resolved at once.
PREFETCH_WORKERS = 8
WIKIDATA_BATCH_SIZE = 200

# MAL media types that are shown as Stremio "series" / "movie".
SERIES_TYPES = {"tv", "ona", "ova", "special", "unknown"}
MOVIE_TYPES = {"movie"}
# MAL media types that never get a title search: music videos, commercials,
# promo videos and recap/TV specials rarely have their own IMDb entry and
# title search mostly finds something unrelated for them.
NO_TITLE_SEARCH_TYPES = {"music", "cm", "pv", "tv_special"}
# MAL media types that, when they have no IMDb entry of their own, are mapped
# to the original series they belong to (chibi spin-offs, extra episodes,
# OVAs that continue a TV show...). The link must be a MAL relation.
RELATION_MAPPED_TYPES = {"ona", "ova"}
# MAL relation types followed from such an entry, most direct first.
RELATION_FOLLOW_TYPES = ("parent_story", "full_story", "other", "prequel")
RELATION_MAX_DEPTH = 2

IMDB_SERIES_KINDS = {"tvSeries", "tvMiniSeries"}
IMDB_MOVIE_KINDS = {"movie", "tvMovie", "video"}

EAST_ASIAN_COUNTRIES = (
    "japan",
    "china",
    "korea",
    "taiwan",
    "hong kong",
)
EAST_ASIAN_LANGUAGES = (
    "japanese",
    "chinese",
    "mandarin",
    "cantonese",
    "korean",
)

# Title similarity needed for a title-search match.
MIN_TITLE_SCORE_SAME_YEAR = 0.85
MIN_TITLE_SCORE_YEAR_OFF_BY_ONE = 0.90
MIN_TITLE_SCORE_SEQUEL_BASE = 0.90
MIN_TITLE_SCORE_TMDB_CONFIRMED = 0.50

MAX_TITLE_QUERIES = 4
MAX_VERIFIED_CANDIDATES = 4


class _TTLCache:
    """A tiny thread-safe dict with per-entry expiry."""

    _MISSING = object()

    def __init__(self, max_entries=CACHE_MAX_ENTRIES):
        self._data = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def get(self, key, default=None):
        with self._lock:
            entry = self._data.get(key, self._MISSING)
            if entry is self._MISSING:
                return default
            value, expires_at = entry
            if expires_at < time.monotonic():
                del self._data[key]
                return default
            return value

    def __contains__(self, key):
        return self.get(key, self._MISSING) is not self._MISSING

    def set(self, key, value, ttl):
        with self._lock:
            if len(self._data) >= self._max_entries:
                self._data.clear()
            self._data[key] = (value, time.monotonic() + ttl)

    def clear(self):
        with self._lock:
            self._data.clear()


# Process-local caches.
ANIDB_MAL_CACHE = {}
MAL_IMDB_CACHE = _TTLCache()
JIKAN_CACHE = _TTLCache()
IMDB_SUGGESTION_CACHE = _TTLCache()
CINEMETA_META_CACHE = _TTLCache()
TVMAZE_CACHE = _TTLCache()
WIKIDATA_CACHE = _TTLCache()
MAL_DETAILS_CACHE = _TTLCache()


SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "MAL-Stremio-Cinemeta-Resolver/1.1 "
            "(+https://github.com/Adefender/mal-stremio-cinemeta)"
        )
    }
)


def _http_get_json(
    url,
    params=None,
    retries=3,
    timeout=20,
    method="GET",
    data=None,
    headers=None,
):
    """
    GET (or POST) JSON with small retries.

    Returns None on 404, raises requests.RequestException when the service
    cannot be reached after all retries.
    """
    for attempt in range(retries):
        try:
            response = SESSION.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                timeout=timeout,
            )

            if response.status_code == 404:
                return None

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")

                try:
                    wait = float(retry_after)
                except (TypeError, ValueError):
                    wait = 2**attempt

                wait = min(max(wait, 1.0), 10.0)
                logger.info(f"Rate limited by {url}. Waiting {wait:.1f}s...")
                time.sleep(wait)
                continue

            response.raise_for_status()

            if not response.content.strip():
                return {}

            return response.json()

        except (requests.RequestException, ValueError) as error:
            if attempt == retries - 1:
                raise requests.RequestException(f"Request failed: {url}") from error

            time.sleep(2**attempt)

    return None


# ============================================================
# Title helpers
# ============================================================

_ORDINAL = r"(\d+)(?:st|nd|rd|th)"
_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8}

# Patterns that mark a later season / part / cour, matched at the end of a
# normalized title. Each yields the season-ish number in group "n".
_SEQUEL_PATTERNS = [
    rf"\b{_ORDINAL.replace('(', '(?P<n>', 1)} (?:season|cour|part)\b",
    r"\b(?:season|cour|part|series) (?P<n>\d+)\b",
    r"\bs(?P<n>\d+)\b",
    r"\b(?P<roman>ii|iii|iv|v|vi|vii|viii)$",
    r"\b(?P<n>[2-9]|[1-4]\d)$",
]


def _normalize_title(title):
    if not title:
        return ""

    title = str(title).lower()
    title = title.replace("&", " and ")
    title = re.sub(r"[^\w\s]", " ", title, flags=re.UNICODE)
    title = re.sub(r"\s+", " ", title)
    return title.strip()


def parse_sequel(title):
    """
    Split a title into (base_title, season_number).

    season_number is None when the title does not look like a later
    season, part or cour. Season / part 1 also count as "not a sequel".
    """
    normalized = _normalize_title(title)

    for pattern in _SEQUEL_PATTERNS:
        match = re.search(pattern, normalized)
        if not match:
            continue

        if match.groupdict().get("roman"):
            number = _ROMAN[match.group("roman")]
        else:
            number = int(match.group("n"))

        base = (normalized[: match.start()] + normalized[match.end() :]).strip()
        base = re.sub(r"\s+", " ", base)

        if number < 2 or not base:
            return normalized, None

        return base, number

    return normalized, None


def _strip_sequel(title):
    return parse_sequel(title)[0]


def title_similarity(a, b):
    """Similarity of two titles in [0, 1], tolerant of word order."""
    a = _normalize_title(a)
    b = _normalize_title(b)

    if not a or not b:
        return 0.0

    if a == b:
        return 1.0

    ratio = SequenceMatcher(None, a, b).ratio()
    sorted_ratio = SequenceMatcher(
        None,
        " ".join(sorted(a.split())),
        " ".join(sorted(b.split())),
    ).ratio()

    return max(ratio, sorted_ratio)


# Backwards-compatible name used elsewhere in this module.
_similarity = title_similarity


def _best_similarity(source_titles, candidate_titles, strip_sequel=False):
    best = 0.0

    for source in source_titles:
        if strip_sequel:
            source = _strip_sequel(source)

        for candidate in candidate_titles:
            if strip_sequel:
                candidate = _strip_sequel(candidate)

            best = max(best, title_similarity(source, candidate))

    return best


def _is_mostly_latin(text):
    letters = [c for c in str(text) if c.isalpha()]
    if not letters:
        return False
    latin = sum(1 for c in letters if c.isascii())
    return latin / len(letters) >= 0.8


def _unique(values):
    seen = set()
    result = []

    for value in values:
        if not value:
            continue

        value = str(value).strip()
        key = _normalize_title(value)

        if not key or key in seen:
            continue

        seen.add(key)
        result.append(value)

    return result


# ============================================================
# Fribb
# ============================================================


def _get_record_title(record):
    for key in ("title", "name", "anime_title"):
        value = record.get(key)
        if value:
            return str(value)

    slug = record.get("anime-planet_id")
    if slug:
        return slug.replace("-", " ")

    return None


def _get_fribb_season(record):
    season = record.get("season")

    if not isinstance(season, dict):
        return None

    value = season.get("tvdb")

    if value is None:
        value = season.get("tmdb")

    return value


def _get_episode_offset(record):
    offset = record.get("episode_offset")

    if not isinstance(offset, dict):
        return 0

    if offset.get("tvdb") is not None:
        return offset["tvdb"]

    # TMDB often counts on through what TVDB splits into seasons, so its offset
    # only belongs to its own season number.
    if offset.get("tmdb") is not None and _tvdb_season(record) is None:
        return offset["tmdb"]

    return 0


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _build_fribb_indexes(data):
    """
    Build the lookup tables from Fribb's anime-list-full.json records.

    Returns (imdb_index, mal_index, mal_records, tvdb_imdb_index):
      imdb_index:       IMDb ID -> list of Fribb records
      mal_index:        MAL ID  -> first IMDb ID
      mal_records:      MAL ID  -> Fribb record
      tvdb_imdb_index:  TVDB series ID -> set of IMDb IDs used by
                        regular (season >= 1) TV/ONA records of that series
    """
    imdb_index = {}
    mal_index = {}
    mal_records = {}
    tvdb_imdb_index = {}

    for record in data:
        if not isinstance(record, dict):
            continue

        imdb_ids = [
            i for i in _as_list(record.get("imdb_id")) if isinstance(i, str) and i
        ]

        for imdb_id in imdb_ids:
            imdb_index.setdefault(imdb_id, []).append(record)

        mal_id = record.get("mal_id")

        try:
            mal_id = int(mal_id) if mal_id is not None else None
        except (TypeError, ValueError):
            mal_id = None

        if mal_id is not None:
            mal_records.setdefault(mal_id, record)

            if imdb_ids:
                # Keep the first valid IMDb mapping.
                mal_index.setdefault(mal_id, imdb_ids[0])

        tvdb_id = record.get("tvdb_id")
        season = _get_fribb_season(record)

        if (
            tvdb_id
            and imdb_ids
            and str(record.get("type", "")).upper() in {"TV", "ONA"}
            and isinstance(season, int)
            and season >= 1
        ):
            tvdb_imdb_index.setdefault(int(tvdb_id), set()).update(imdb_ids)

    return imdb_index, mal_index, mal_records, tvdb_imdb_index


def _load_fribb():
    logger.info(f"Loading Fribb database from {FRIBB_FILE}...")

    if not FRIBB_FILE.exists():
        raise FileNotFoundError(f"Fribb database not found: {FRIBB_FILE}")

    with FRIBB_FILE.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, list):
        raise ValueError("anime-list-full.json must contain a JSON list.")

    indexes = _build_fribb_indexes(data)
    imdb_index, mal_index, _, _ = indexes

    logger.info(
        f"Fribb loaded: {len(data):,} records, "
        f"{len(imdb_index):,} IMDb IDs, "
        f"{len(mal_index):,} MAL IDs."
    )

    return indexes


IMDB_INDEX, MAL_INDEX, MAL_RECORDS, TVDB_IMDB_INDEX = _load_fribb()


def _fribb_tmdb_id(record, kind):
    """TMDB ID Fribb knows for a record, for kind "tv" or "movie"."""
    value = (record or {}).get("themoviedb_id")

    if isinstance(value, dict):
        value = value.get(kind)
    elif kind != "tv":
        value = None

    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


# ============================================================
# Remote lookups (all cached)
# ============================================================


def _get_cinemeta_meta(imdb_id, kind="series"):
    """
    Cinemeta meta for an IMDb ID, or None when Cinemeta has none.

    Raises requests.RequestException when Cinemeta cannot be reached.
    """
    key = (kind, imdb_id)
    cached = CINEMETA_META_CACHE.get(key, _TTLCache._MISSING)

    if cached is not _TTLCache._MISSING:
        return cached

    data = _http_get_json(
        CINEMETA_META_URL.format(kind=kind, imdb_id=imdb_id),
        retries=2,
        timeout=10,
    )

    meta = data.get("meta") if isinstance(data, dict) else None

    if not isinstance(meta, dict) or not meta.get("id"):
        meta = None

    CINEMETA_META_CACHE.set(key, meta, LOOKUP_TTL)
    return meta


def _get_imdb_suggestions(title):
    normalized = _normalize_title(title)

    if not normalized:
        return []

    cached = IMDB_SUGGESTION_CACHE.get(normalized)

    if cached is not None:
        return cached

    url = IMDB_SUGGESTION_URL.format(query=quote(normalized, safe=""))

    try:
        result = _http_get_json(url, retries=2, timeout=10)
    except requests.RequestException as error:
        logger.info(f"IMDb suggestion request failed for '{title}': {error}")
        return []

    suggestions = result.get("d", []) if isinstance(result, dict) else []

    if not isinstance(suggestions, list):
        suggestions = []

    IMDB_SUGGESTION_CACHE.set(normalized, suggestions, LOOKUP_TTL)
    return suggestions


def _get_tvmaze_imdb(tvdb_id):
    """IMDb ID TVmaze lists for a TVDB series, or None."""
    cached = TVMAZE_CACHE.get(tvdb_id, _TTLCache._MISSING)

    if cached is not _TTLCache._MISSING:
        return cached

    try:
        data = _http_get_json(
            TVMAZE_TVDB_LOOKUP_URL,
            params={"thetvdb": tvdb_id},
            retries=2,
            timeout=10,
        )
    except requests.RequestException as error:
        logger.info(f"TVmaze lookup failed for TVDB {tvdb_id}: {error}")
        return None

    imdb_id = None

    if isinstance(data, dict):
        imdb_id = (data.get("externals") or {}).get("imdb")

    if not (isinstance(imdb_id, str) and re.fullmatch(r"tt\d+", imdb_id)):
        imdb_id = None

    TVMAZE_CACHE.set(tvdb_id, imdb_id, LOOKUP_TTL)
    return imdb_id


def prefetch_wikidata(mal_ids):
    """
    Look up MAL -> IMDb for many MAL IDs on Wikidata in one query per batch.
    Results (hits and misses) go to WIKIDATA_CACHE.
    """
    pending = []

    for mal_id in mal_ids:
        try:
            mal_id = int(mal_id)
        except (TypeError, ValueError):
            continue

        if mal_id not in WIKIDATA_CACHE and mal_id not in pending:
            pending.append(mal_id)

    for start in range(0, len(pending), WIKIDATA_BATCH_SIZE):
        batch = pending[start : start + WIKIDATA_BATCH_SIZE]
        values = " ".join(f'"{mal_id}"' for mal_id in batch)
        query = (
            "SELECT ?mal ?imdb WHERE { "
            f"VALUES ?mal {{ {values} }} "
            "?item wdt:P4086 ?mal . ?item wdt:P345 ?imdb . }"
        )

        try:
            data = _http_get_json(
                WIKIDATA_SPARQL_URL,
                params={"format": "json"},
                data={"query": query},
                method="POST",
                retries=2,
                timeout=20,
            )
        except requests.RequestException as error:
            logger.info(f"Wikidata lookup failed: {error}")
            continue

        found = {}
        bindings = ((data or {}).get("results") or {}).get("bindings") or []

        for row in bindings:
            try:
                mal_id = int(row["mal"]["value"])
                imdb_id = row["imdb"]["value"]
            except (KeyError, TypeError, ValueError):
                continue

            if re.fullmatch(r"tt\d+", imdb_id):
                found.setdefault(mal_id, [])
                if imdb_id not in found[mal_id]:
                    found[mal_id].append(imdb_id)

        for mal_id in batch:
            WIKIDATA_CACHE.set(mal_id, found.get(mal_id, []), LOOKUP_TTL)


def _get_wikidata_imdb_ids(mal_id):
    if mal_id not in WIKIDATA_CACHE:
        prefetch_wikidata([mal_id])

    return WIKIDATA_CACHE.get(mal_id) or []


def _get_jikan_anime(mal_id):
    cached = JIKAN_CACHE.get(mal_id)

    if cached is not None:
        return cached

    time.sleep(JIKAN_DELAY)

    try:
        result = _http_get_json(
            JIKAN_ANIME_URL.format(mal_id=mal_id),
            retries=1,
            timeout=8,
        )
    except requests.RequestException as error:
        logger.info(f"Jikan request failed for MAL {mal_id}: {error}")
        return None

    if result is not None:
        JIKAN_CACHE.set(mal_id, result, LOOKUP_TTL)

    return result


def _jikan_details(mal_id):
    """(titles, year, media_type) from Jikan, for callers without MAL data."""
    data = (_get_jikan_anime(mal_id) or {}).get("data")

    if not isinstance(data, dict):
        return [], None, None

    titles = [data.get(k) for k in ("title_english", "title", "title_japanese")]

    for item in data.get("titles") or []:
        if isinstance(item, dict):
            titles.append(item.get("title"))

    year = None
    from_date = (data.get("aired") or {}).get("from")

    if from_date and len(from_date) >= 4 and from_date[:4].isdigit():
        year = int(from_date[:4])

    media_type = str(data.get("type") or "").strip().lower() or None

    return _unique(titles), year, media_type


# ============================================================
# Candidate checks
# ============================================================


def _cinemeta_kind(media_type):
    return "movie" if media_type in MOVIE_TYPES else "series"


def _is_east_asian(meta):
    country = str(meta.get("country") or "").lower()
    language = str(meta.get("language") or "").lower()

    if not country and not language:
        # Unknown: don't reject on missing data.
        return True

    return any(c in country for c in EAST_ASIAN_COUNTRIES) or any(
        lang in language for lang in EAST_ASIAN_LANGUAGES
    )


def _is_animation(meta):
    """False only when Cinemeta lists genres and none of them is Animation."""
    genres = meta.get("genres") or []

    if not genres:
        return True

    return any(str(genre).lower() == "animation" for genre in genres)


def _verify_on_cinemeta(imdb_id, media_type, tmdb_id=None):
    """
    Check that Cinemeta serves imdb_id with the right Stremio type.

    Returns (ok, meta). ok is None when Cinemeta could not be reached.
    A TMDB ID that disagrees with Fribb's rejects the candidate.
    """
    kind = _cinemeta_kind(media_type)

    try:
        meta = _get_cinemeta_meta(imdb_id, kind)
    except requests.RequestException as error:
        logger.info(f"Cinemeta request failed for {imdb_id}: {error}")
        return None, None

    if not meta:
        return False, None

    if kind == "series" and meta.get("type") not in (None, "series"):
        return False, meta

    meta_tmdb = meta.get("moviedb_id")

    if tmdb_id and meta_tmdb and int(meta_tmdb) != int(tmdb_id):
        return False, meta

    return True, meta


def _imdb_kind_ok(candidate, media_type):
    kind = candidate.get("qid") or ""

    if media_type in MOVIE_TYPES:
        return kind in IMDB_MOVIE_KINDS

    return kind in IMDB_SERIES_KINDS


def _year_of(candidate):
    try:
        return int(candidate.get("y"))
    except (TypeError, ValueError):
        return None


def _meta_year(meta):
    match = re.match(r"\s*(\d{4})", str((meta or {}).get("releaseInfo") or ""))
    return int(match.group(1)) if match else None


def evaluate_candidate(
    *,
    titles,
    year,
    media_type,
    candidate_titles,
    candidate_year,
    sequel_number=None,
    tmdb_confirmed=False,
):
    """
    Decide whether an IMDb candidate is the MAL entry.

    Returns (accepted, score). The score orders accepted candidates:
    exact-title / exact-year matches first, sequel-base matches after.
    Pure function so the rules can be unit-tested.
    """
    full_score = _best_similarity(titles, candidate_titles)

    if tmdb_confirmed and full_score >= MIN_TITLE_SCORE_TMDB_CONFIRMED:
        return True, 2.0 + full_score

    diff = abs(year - candidate_year) if year and candidate_year else None

    # 1. The candidate is this entry itself (same title, same airing year).
    if diff == 0 and full_score >= MIN_TITLE_SCORE_SAME_YEAR:
        return True, 1.0 + full_score

    if diff == 1 and full_score >= MIN_TITLE_SCORE_YEAR_OFF_BY_ONE:
        return True, 0.9 + full_score

    # MAL has no start date yet (announced show): only near-identical titles
    # of shows that are new on IMDb too.
    if (
        year is None
        and full_score >= 0.97
        and (candidate_year is None or candidate_year >= date.today().year - 1)
    ):
        return True, 0.8 + full_score

    # 2. A later season / part / cour that IMDb lists under the original
    #    show. The show must have started no later than this entry and its
    #    base title must match closely.
    if (
        sequel_number
        and year
        and candidate_year
        and year - 30 <= candidate_year <= year
        and media_type not in MOVIE_TYPES
    ):
        base_score = _best_similarity(titles, candidate_titles, strip_sequel=True)

        if base_score >= MIN_TITLE_SCORE_SEQUEL_BASE:
            return True, 0.5 + base_score

    return False, max(full_score, 0.0)


def _search_by_title(mal_id, titles, year, media_type, tmdb_id):
    """IMDb suggestion search + Cinemeta verification. Returns (imdb_id, why)."""
    # why is "Cinemeta unreachable" when a candidate could not be checked.
    sequel_number = None

    for title in titles:
        _, number = parse_sequel(title)
        if number:
            sequel_number = number
            break

    latin_titles = [t for t in titles if _is_mostly_latin(t)]
    queries = _unique(latin_titles[:MAX_TITLE_QUERIES])

    if sequel_number:
        queries += _unique(_strip_sequel(t) for t in latin_titles[:2])
        queries = _unique(queries)

    candidates = []
    seen = set()

    for query in queries:
        for candidate in _get_imdb_suggestions(query):
            if not isinstance(candidate, dict):
                continue

            candidate_id = candidate.get("id") or ""

            if not candidate_id.startswith("tt") or candidate_id in seen:
                continue

            seen.add(candidate_id)

            if _imdb_kind_ok(candidate, media_type):
                candidates.append(candidate)

    if not candidates:
        return None, "no IMDb candidates"

    # Rank by title similarity with the IMDb display title, then verify the
    # most promising few on Cinemeta (which also gives the English name).
    ranked = sorted(
        candidates,
        key=lambda c: _best_similarity(
            titles, [c.get("l", "")], strip_sequel=bool(sequel_number)
        ),
        reverse=True,
    )[:MAX_VERIFIED_CANDIDATES]

    best = None
    unreachable = False

    for candidate in ranked:
        candidate_id = candidate["id"]
        ok, meta = _verify_on_cinemeta(candidate_id, media_type, tmdb_id)

        if not ok:
            unreachable |= ok is None
            continue

        # Title search alone must not pick live-action or non-Asian shows
        # that share a title with the anime.
        if meta and not (_is_east_asian(meta) and _is_animation(meta)):
            continue

        candidate_titles = _unique([candidate.get("l"), (meta or {}).get("name")])
        candidate_year = _year_of(candidate) or _meta_year(meta)
        meta_tmdb = (meta or {}).get("moviedb_id")

        accepted, score = evaluate_candidate(
            titles=titles,
            year=year,
            media_type=media_type,
            candidate_titles=candidate_titles,
            candidate_year=candidate_year,
            sequel_number=sequel_number,
            tmdb_confirmed=bool(
                tmdb_id and meta_tmdb and int(meta_tmdb) == int(tmdb_id)
            ),
        )

        logger.info(
            f"MAL {mal_id}: candidate {candidate_id} {candidate_titles} "
            f"y={candidate_year} accepted={accepted} score={score:.3f}"
        )

        # Tie-break duplicate IMDb entries: prefer the one Cinemeta links to
        # TMDB, which has the fuller metadata.
        if meta_tmdb:
            score += 0.05

        if accepted and (best is None or score > best[1]):
            best = (candidate_id, score)

    if best:
        return best[0], f"title search (score={best[1]:.3f})"

    if unreachable:
        return None, "Cinemeta unreachable"

    return None, "no candidate passed checks"


# ============================================================
# Public API
# ============================================================


def _cache_result(mal_id, imdb_id, method):
    MAL_IMDB_CACHE.set(mal_id, (imdb_id, method), HIT_TTL if imdb_id else MISS_TTL)
    logger.info(f"MAL {mal_id} -> {imdb_id or 'no IMDb match'} ({method})")
    return imdb_id


def _iso_date(value):
    """MAL start date as an ISO-like string ("2026-10" / "2026-10-05"), or None."""
    if not value:
        return None
    if isinstance(value, date):
        return value.isoformat()
    value = str(value).strip()
    return value if re.match(r"\d{4}", value) else None


def _get_mal_details(mal_id):
    """
    MAL API details (titles, start date, media type, relations) for an anime.

    Returns None when no MAL client ID is configured or MAL has no such anime.
    Raises requests.RequestException when MAL cannot be reached.
    """
    client_id = os.environ.get("MAL_ID")

    if not client_id:
        return None

    cached = MAL_DETAILS_CACHE.get(mal_id, _TTLCache._MISSING)

    if cached is not _TTLCache._MISSING:
        return cached

    data = _http_get_json(
        MAL_ANIME_URL.format(mal_id=mal_id),
        params={"fields": MAL_DETAIL_FIELDS},
        headers={"X-MAL-CLIENT-ID": client_id},
        retries=2,
        timeout=10,
    )

    if not isinstance(data, dict) or not data.get("id"):
        data = None

    MAL_DETAILS_CACHE.set(mal_id, data, LOOKUP_TTL)
    return data


def _mal_titles(details):
    alt = details.get("alternative_titles") or {}
    return _unique([alt.get("en"), details.get("title"), *(alt.get("synonyms") or [])])


def titles_belong_to_series(entry_titles, series_titles):
    """
    True when an entry's title says it is part of a series: after removing
    season / part markers, a title matches closely or starts with the
    series title ("The Apothecary Diaries Chibi Anime" -> "The Apothecary
    Diaries", "Hotaru no Yomeiri: Choitashi" -> "Hotaru no Yomeiri").
    """
    entry_bases = [_strip_sequel(t) for t in entry_titles if _is_mostly_latin(t)]
    series_bases = [_strip_sequel(t) for t in series_titles if _is_mostly_latin(t)]

    for entry in entry_bases:
        for series in series_bases:
            if not entry or not series:
                continue
            if title_similarity(entry, series) >= MIN_TITLE_SCORE_SEQUEL_BASE:
                return True
            if len(series) >= 6 and entry.startswith(series + " "):
                return True

    return False


def _resolve_via_relations(mal_id, titles, year, start_date):
    """
    Map an ONA / OVA to the IMDb ID of the original series it belongs to.

    Walks MAL relations (parent story, full story, other, prequel) up to
    RELATION_MAX_DEPTH steps. A related entry is accepted when it is a
    series (not a movie / music video ...), started no later than this
    entry, resolves to an IMDb ID Cinemeta serves as a series that started
    no later than this entry, and its titles match this entry's base title.

    Returns (imdb_id, why). why is "MAL unreachable" when the walk could not
    be completed.
    """
    seen = {mal_id}
    frontier = [mal_id]

    for _ in range(RELATION_MAX_DEPTH):
        next_frontier = []

        for current in frontier:
            try:
                details = _get_mal_details(current)
            except requests.RequestException as error:
                logger.info(f"MAL details failed for {current}: {error}")
                return None, "MAL unreachable"

            if not details:
                continue

            relations = sorted(
                (
                    r
                    for r in details.get("related_anime") or []
                    if r.get("relation_type") in RELATION_FOLLOW_TYPES
                ),
                key=lambda r: RELATION_FOLLOW_TYPES.index(r["relation_type"]),
            )

            for relation in relations:
                related_id = (relation.get("node") or {}).get("id")

                if not related_id or related_id in seen:
                    continue

                seen.add(related_id)

                try:
                    related = _get_mal_details(related_id)
                except requests.RequestException as error:
                    logger.info(f"MAL details failed for {related_id}: {error}")
                    return None, "MAL unreachable"

                if not related:
                    continue

                related_type = str(related.get("media_type") or "").lower()

                if related_type in MOVIE_TYPES or related_type in NO_TITLE_SEARCH_TYPES:
                    continue

                related_start = _iso_date(related.get("start_date"))

                if start_date and related_start and related_start > start_date:
                    continue

                related_titles = _mal_titles(related)
                imdb_id = _resolve_related(related_id, related, related_titles)

                if imdb_id:
                    ok, meta = _verify_on_cinemeta(imdb_id, "tv")
                    meta_year = _meta_year(meta)

                    if (
                        ok
                        and not (year and meta_year and meta_year > year)
                        and titles_belong_to_series(
                            titles, [*related_titles, (meta or {}).get("name")]
                        )
                    ):
                        return imdb_id, (
                            f"{relation['relation_type']} of MAL {related_id}"
                        )

                if related_type in RELATION_MAPPED_TYPES:
                    # e.g. the previous chibi season: follow its relations.
                    next_frontier.append(related_id)

        frontier = next_frontier

        if not frontier:
            break

    return None, "no related series"


def _resolve_related(related_id, details, titles):
    """IMDb ID of a related entry without following its relations again."""
    cached = MAL_IMDB_CACHE.get(related_id)

    if cached is not None:
        return cached[0]

    imdb_id, method = _resolve_uncached(
        related_id,
        title=titles[0] if titles else None,
        alt_titles=titles[1:],
        media_type=details.get("media_type"),
        start_date=details.get("start_date"),
        follow_relations=False,
    )

    if imdb_id:
        _cache_result(related_id, imdb_id, method)

    return imdb_id


def resolve_mal_to_imdb(
    mal_id,
    title=None,
    year=None,
    media_type=None,
    alt_titles=None,
    start_date=None,
):
    """
    Resolve a MAL ID to an IMDb/Cinemeta ID such as "tt35346717", or None.

    title:       the main (preferably English) title
    alt_titles:  more titles (romaji, synonyms, Japanese) used for search
    year:        start year on MAL (derived from start_date when missing)
    media_type:  MAL media type ("tv", "ona", "movie", ...)
    start_date:  MAL start date (date or "YYYY-MM-DD"), used for relations
    """
    try:
        mal_id = int(mal_id)
    except (TypeError, ValueError):
        return None

    cached = MAL_IMDB_CACHE.get(mal_id)

    if cached is not None:
        return cached[0]

    imdb_id, method = _resolve_uncached(
        mal_id,
        title=title,
        year=year,
        media_type=media_type,
        alt_titles=alt_titles,
        start_date=start_date,
    )

    if method is None:
        # A lookup service was down: don't cache, retry next time.
        logger.info(f"MAL {mal_id}: lookup service unreachable, not caching")
        return None

    return _cache_result(mal_id, imdb_id, method)


def _resolve_uncached(
    mal_id,
    title=None,
    year=None,
    media_type=None,
    alt_titles=None,
    start_date=None,
    follow_relations=True,
):
    """Returns (imdb_id, method). method is None when a service was down."""
    media_type = str(media_type or "").strip().lower() or None
    start_date = _iso_date(start_date)

    if year is None and start_date:
        year = int(start_date[:4])

    # 1. Fribb
    imdb_id = MAL_INDEX.get(mal_id)

    if imdb_id:
        return imdb_id, "Fribb"

    record = MAL_RECORDS.get(mal_id) or {}
    tmdb_id = _fribb_tmdb_id(record, "movie" if media_type in MOVIE_TYPES else "tv")
    unreachable = False

    # 2. Wikidata
    for candidate_id in _get_wikidata_imdb_ids(mal_id):
        ok, _ = _verify_on_cinemeta(candidate_id, media_type, tmdb_id)

        if ok:
            return candidate_id, "Wikidata"

        unreachable |= ok is None

    # 3. TVDB bridge (regular seasons of TV / ONA series only)
    tvdb_id = record.get("tvdb_id")
    season = _get_fribb_season(record)

    if (
        tvdb_id
        and media_type not in MOVIE_TYPES
        and isinstance(season, int)
        and season >= 1
    ):
        known = TVDB_IMDB_INDEX.get(int(tvdb_id), set())
        bridged = next(iter(known)) if len(known) == 1 else None
        via = "Fribb TVDB bridge"

        if not bridged:
            bridged = _get_tvmaze_imdb(int(tvdb_id))
            via = "TVmaze TVDB lookup"

        if bridged:
            ok, _ = _verify_on_cinemeta(bridged, media_type, tmdb_id)

            if ok:
                return bridged, via

            unreachable |= ok is None

    # 4. Title search
    if media_type in NO_TITLE_SEARCH_TYPES:
        return None, f"no title search for {media_type}"

    titles = _unique([title, *(alt_titles or [])])

    if not titles:
        jikan_titles, jikan_year, jikan_type = _jikan_details(mal_id)
        titles = jikan_titles
        year = year or jikan_year
        media_type = media_type or jikan_type

        if not titles:
            # Don't cache: Jikan may just be down.
            logger.info(f"MAL {mal_id}: no title available")
            return None, None

    imdb_id, why = _search_by_title(mal_id, titles, year, media_type, tmdb_id)

    if imdb_id:
        return imdb_id, why

    unreachable |= why == "Cinemeta unreachable"

    # 5. ONA / OVA without an IMDb entry of its own: the original series
    if follow_relations and media_type in RELATION_MAPPED_TYPES:
        related_id, related_why = _resolve_via_relations(
            mal_id, titles, year, start_date
        )

        if related_id:
            return related_id, related_why

        unreachable |= related_why == "MAL unreachable"

    if unreachable:
        return None, None

    return None, why


def cached_imdb_id(mal_id):
    """(known, imdb_id) without any lookup. known is False when undecided."""
    mal_id = int(mal_id)

    if mal_id in MAL_INDEX:
        return True, MAL_INDEX[mal_id]

    cached = MAL_IMDB_CACHE.get(mal_id)
    return cached is not None, cached[0] if cached else None


def cinemeta_position(mal_id, imdb_id, titles, media_type=None):
    """
    Where a MAL entry sits inside its Cinemeta series: (season, offset).
    Episode N of the entry is episode N + offset of that season.

    season is "all" for one entry that spans every season, like One Piece. It
    is None when it isn't known, such as for spin-offs mapped to their
    original series: better no answer than another season's.
    """
    mal_id = int(mal_id)
    record = MAL_RECORDS.get(mal_id) or {}
    # Cinemeta follows TVDB's seasons, so TMDB's number is no help here.
    season = _tvdb_season(record)

    if season is not None:
        offset = (record.get("episode_offset") or {}).get("tvdb")
        return (season, offset or 0) if season else (None, 0)

    _, method = MAL_IMDB_CACHE.get(mal_id) or (None, "")

    if not imdb_id or media_type not in {"tv", "ona"} or " of MAL " in method:
        return None, 0

    others = [
        other
        for other in IMDB_INDEX.get(imdb_id, [])
        if other.get("mal_id") != mal_id and other.get("type") in {"TV", "ONA"}
    ]

    if mal_id in MAL_INDEX:
        return (None if others else "all"), 0

    titles = [_normalize_title(title) for title in titles if title]

    # "Part 2" is the second half of a season, not season 2.
    if any(re.search(r"\b(part|cour)\b", title) for title in titles):
        return None, 0

    for title in titles:
        _, number = parse_sequel(title)
        if number:
            return number, 0

    # Only a show Fribb doesn't know at all is taken to be a first season.
    return (None if others else 1), 0


def _tvdb_season(record):
    season = record.get("season")
    number = season.get("tvdb") if isinstance(season, dict) else None
    return number if isinstance(number, int) else None


def resolve_many(entries):
    """
    Resolve many MAL entries in parallel and warm the cache, so later
    resolve_mal_to_imdb() calls for them are instant.

    entries: iterable of dicts with the keyword arguments of
             resolve_mal_to_imdb (mal_id, title, alt_titles, year, ...).
    Returns {mal_id: imdb_id or None}.
    """
    entries = [e for e in entries if e.get("mal_id") is not None]

    unresolved = []

    for entry in entries:
        try:
            mal_id = int(entry["mal_id"])
        except (TypeError, ValueError):
            continue

        if MAL_IMDB_CACHE.get(mal_id) is None and mal_id not in MAL_INDEX:
            unresolved.append(mal_id)

    if unresolved:
        prefetch_wikidata(unresolved)

    def _resolve(entry):
        return entry["mal_id"], resolve_mal_to_imdb(**entry)

    with ThreadPoolExecutor(max_workers=PREFETCH_WORKERS) as pool:
        return dict(pool.map(_resolve, entries))


def _get_cinemeta_title(imdb_id):
    try:
        meta = _get_cinemeta_meta(imdb_id, "series")
    except requests.RequestException as error:
        logger.info(f"Cinemeta request failed for {imdb_id}: {error}")
        return None

    if not meta:
        return None

    return meta.get("name") or meta.get("originalName")


def _extract_mal_id(links):
    for link in links:
        if not isinstance(link, dict):
            continue

        if link.get("kind") != "myanimelist":
            continue

        match = re.search(
            r"/anime/(\d+)",
            link.get("url", ""),
        )

        if match:
            return int(match.group(1))

    return None


def _extract_anidb_id(links):
    for link in links:
        if not isinstance(link, dict):
            continue

        if link.get("kind") != "anime_db":
            continue

        match = re.search(
            r"(?:aid=|anime/)(\d+)",
            link.get("url", ""),
        )

        if match:
            return int(match.group(1))

    return None


def _search_shikimori(title):
    try:
        results = _http_get_json(
            SHIKIMORI_SEARCH_URL,
            params={
                "search": title,
                "limit": 20,
                "order": "ranked",
            },
        )
    except requests.RequestException as error:
        logger.info(f"Shikimori search failed: {error}")
        return []

    if not isinstance(results, list):
        return []

    scored = []

    for candidate in results:
        name = candidate.get(
            "name",
            "",
        )

        scored.append(
            (
                _similarity(
                    title,
                    name,
                ),
                candidate,
            )
        )

    scored.sort(
        key=lambda item: item[0],
        reverse=True,
    )

    return [candidate for _, candidate in scored[:SHIKIMORI_MAX_CANDIDATES]]


def _get_shikimori_links(shikimori_id):
    url = f"https://shikimori.one/api/animes/{shikimori_id}/external_links"

    try:
        return _http_get_json(url)

    except requests.RequestException as error:
        logger.info(f"Shikimori links failed for {shikimori_id}: {error}")

        return []


def _resolve_anidb_to_mal(anidb_id, title):
    cached = ANIDB_MAL_CACHE.get(anidb_id)

    if cached is not None:
        logger.info(f"AniDB {anidb_id} -> MAL {cached} (cache)")

        return cached

    candidates = _search_shikimori(title)

    for candidate in candidates:
        shikimori_id = candidate.get("id")

        if not shikimori_id:
            continue

        links = _get_shikimori_links(shikimori_id)

        linked_anidb = _extract_anidb_id(links)

        if linked_anidb != anidb_id:
            time.sleep(SHIKIMORI_DELAY)
            continue

        mal_id = _extract_mal_id(links)

        if mal_id is None:
            time.sleep(SHIKIMORI_DELAY)
            continue

        ANIDB_MAL_CACHE[anidb_id] = mal_id

        logger.info(f"AniDB {anidb_id} -> MAL {mal_id} (Shikimori exact match)")

        return mal_id

    return None


def mal_id_of_episode(imdb_id, season=None, episode=1):
    """
    The MAL entry an episode belongs to, or a film's (no season). None when
    that isn't certain.
    """
    if season is not None:
        resolved = resolve_cinemeta_episode(f"{imdb_id}:{season}:{episode}")
        if resolved:
            return resolved["mal_id"]

    records = [r for r in IMDB_INDEX.get(imdb_id, []) if r.get("mal_id")]
    main = [
        r
        for r in records
        if (r.get("type") in {"TV", "ONA"}) == (season is not None)
        # A known season would have matched above, if it was this one.
        and (season is None or _tvdb_season(r) is None)
    ]
    if season == 0 or len(main) != 1:
        return None
    return int(main[0]["mal_id"])


def resolve_cinemeta_episode(content_id):
    """
    Resolve:

        tt1234567:season:episode

    Returns:

        {
            "mal_id": int,
            "episode": int,
            "confidence": float,
            "method": str,
        }

    or None.
    """

    if not isinstance(
        content_id,
        str,
    ):
        return None

    parts = content_id.strip().split(":")

    if len(parts) != 3:
        return None

    imdb_id = parts[0]

    if not re.fullmatch(
        r"tt\d+",
        imdb_id,
    ):
        return None

    try:
        season = int(parts[1])
        episode = int(parts[2])

    except ValueError:
        return None

    if season < 0 or episode < 1:
        return None

    matches = IMDB_INDEX.get(
        imdb_id,
        [],
    )

    if not matches:
        return None

    exact_season = [record for record in matches if _get_fribb_season(record) == season]

    if not exact_season:
        return None

    # ========================================================
    # 1. Fribb -> MAL directly
    # ========================================================

    mal_candidates = [
        record for record in exact_season if record.get("mal_id") is not None
    ]

    valid = []

    for record in mal_candidates:
        offset = _get_episode_offset(record)

        mal_episode = episode - offset

        if mal_episode >= 1:
            valid.append(
                (
                    record,
                    mal_episode,
                    offset,
                )
            )

    if valid:
        valid.sort(
            key=lambda item: item[2],
            reverse=True,
        )

        record, mal_episode, offset = valid[0]

        return {
            "mal_id": int(record["mal_id"]),
            "episode": int(mal_episode),
            "confidence": 1.0,
            "method": "fribb",
        }

    # ========================================================
    # 2. Fribb -> AniDB -> Shikimori -> MAL
    # ========================================================

    anidb_record = next(
        (record for record in exact_season if record.get("anidb_id") is not None),
        None,
    )

    if anidb_record is None:
        return None

    anidb_id = int(anidb_record["anidb_id"])

    title = _get_cinemeta_title(imdb_id)

    if not title:
        return None

    mal_id = _resolve_anidb_to_mal(
        anidb_id,
        title,
    )

    if mal_id is None:
        return None

    return {
        "mal_id": mal_id,
        "episode": episode,
        "confidence": 1.0,
        "method": "shikimori_anidb",
    }
