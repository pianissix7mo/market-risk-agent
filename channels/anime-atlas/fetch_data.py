"""Fetch, filter, rank, and rotate 7 daily AniList anime charts for anime-atlas.

Single source of truth for the all-English ``anime-atlas`` channel
("Anime Lore Atlas Studio"), using only the free keyless AniList GraphQL API
(``https://graphql.anilist.co``) with weekday slot rotation in
``America/Toronto`` (and ``--slot mon|tue|wed|thu|fri|sat|sun`` for testing):

- **Mon (`mon`) — Weekly Top 5 Trending Airing**:
  Currently airing ``RELEASING`` Top 5 by ``TRENDING_DESC``, compared against
  the 7-day-old (last Monday) snapshot for ``▲/▼/—/NEW``.
- **Tue (`tue`) — Top 5 Highest Rated This Season**:
  Currently airing ``RELEASING`` by ``SCORE_DESC`` (``averageScore_greater: 70``),
  compared against last Tuesday's 7-day snapshot.
- **Wed (`wed`) — 5 Underrated Airing Gems**:
  Currently airing ``RELEASING`` with ``averageScore_greater: 74``, excluding
  the season's top 10 most popular airing anime. Weekly rankings can recur.
- **Thu (`thu`) — Dropping in the Next 24 Hours**:
  Queries AniList ``airingSchedules(airingAt_greater, airingAt_lesser, sort: [TIME])``
  for the next 24 hours (automatically falling back to 48 hours if fewer than 5
  valid non-adult anime air within 24h) and ranks the top 5 upcoming episodes
  (displaying ``EP XX · IN XH``).
- **Fri (`fri`) — Genre Spotlight Top 5**:
  Cycles through a curated pool of 60 (>= 52) ``(genre, decade_or_era)``
  combinations, permanently deduplicated in ``history/anime-atlas.json``.
- **Sat (`sat`) — Studio & Year Classics Top 5**:
  Cycles through a curated pool of 59 (>= 52) iconic animation studios and
  classic release years (1995–2025), permanently deduplicated in
  ``history/anime-atlas.json``.
- **Sun (`sun`) — Biggest Rank Movers This Week**:
  Fetches the current ``RELEASING`` Top 25 by ``TRENDING_DESC`` and compares
  against the 7-day-old snapshot to highlight the top 5 biggest rank climbers
  (gracefully degrading to season Top 5 Trending marked ``WEEKLY LAUNCH`` on
  week 1 when no 7-day history snapshot exists yet).

All 7 slots enforce strict defense-in-depth NSFW filtering (``isAdult: false``
and excluding ``Hentai``/``Erotica`` genres) and a fail-closed quality gate
requiring >= 5 valid non-adult anime with complete title and cover URL.
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, timedelta, timezone
import html
import json
import math
from pathlib import Path
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import cover_fetch, history_store, http_utils

CHANNEL_SLUG = "anime-atlas"
CHANNEL_NAME = "Anime Lore Atlas Studio"
BOARD_TITLE = "Weekly Top 5 Trending Airing"
SOURCE_NAME = "AniList GraphQL API"
SOURCE_DISCLAIMER = "Source: AniList GraphQL · 7-Day Weekly Chart"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
ANILIST_PER_PAGE = 25
ANILIST_CLASSICS_PER_PAGE = 50
ANILIST_SUN_PER_PAGE = 30
ANILIST_WED_PER_PAGE = 50
ANILIST_AIRING_PER_PAGE = 50
MIN_VALID_ANIME = 5
TOP_N = 5
FRANCHISE_RELATION_TYPES: frozenset[str] = frozenset(
    {
        "PREQUEL",
        "SEQUEL",
        "PARENT",
        "SIDE_STORY",
        "SUMMARY",
        "ALTERNATIVE",
        "SPIN_OFF",
        "COMPILATION",
        "CONTAINS",
    }
)
TOP_MOVER_POOL = 25
WED_POPULAR_EXCLUDE_COUNT = 10
WED_MIN_SCORE = 74
TUE_MIN_SCORE = 70
HISTORY_TTL_DAYS = 35
WEEKLY_MIN_AGE_DAYS = 5
WEEKLY_MAX_AGE_DAYS = 21

VALID_SLOTS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_TO_SLOT: dict[int, str] = {
    1: "mon",
    2: "tue",
    3: "wed",
    4: "thu",
    5: "fri",
    6: "sat",
    7: "sun",
}
SLOT_WEEKDAY_NAME: dict[str, str] = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

NSFW_GENRES: frozenset[str] = frozenset({"hentai", "erotica"})
VALID_BADGE_TONES: frozenset[str] = frozenset({"up", "down", "flat", "new", "countdown", "score", "gem"})
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SNAPSHOT_KEY_RE = re.compile(r"^snapshot:(mon|tue|wed|thu|fri|sat|sun):(\d{4}-\d{2}-\d{2})$")
_WED_GEM_KEY_RE = re.compile(r"^wed:gem:(\d+)$")


# ---------------------------------------------------------------------------
# Curated Friday (60 >= 52) & Saturday (59 >= 52) Permanent Dedup Pools
# ---------------------------------------------------------------------------

_ERA_FILTERS: dict[str, dict[str, Any]] = {
    "2020s": {
        "era_label": "2020s",
        "start_greater": 20191231,
        "start_lesser": 20300101,
        "min_popularity": None,
        "sort": ["SCORE_DESC"],
    },
    "2010s": {
        "era_label": "2010s",
        "start_greater": 20091231,
        "start_lesser": 20200101,
        "min_popularity": None,
        "sort": ["SCORE_DESC"],
    },
    "2000s": {
        "era_label": "2000s",
        "start_greater": 19991231,
        "start_lesser": 20100101,
        "min_popularity": None,
        "sort": ["SCORE_DESC"],
    },
    "1990s": {
        "era_label": "1990s",
        "start_greater": 19891231,
        "start_lesser": 20000101,
        "min_popularity": None,
        "sort": ["SCORE_DESC"],
    },
    "All-Time": {
        "era_label": "All-Time",
        "start_greater": None,
        "start_lesser": None,
        "min_popularity": None,
        "sort": ["FAVOURITES_DESC"],
    },
    "Top Rated": {
        "era_label": "Top Rated",
        "start_greater": None,
        "start_lesser": None,
        "min_popularity": 10000,
        "sort": ["SCORE_DESC"],
    },
}


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")


def _build_genre_spotlight_pool() -> tuple[dict[str, Any], ...]:
    """Build 60 interleaved (genre, era) combinations (strictly non-adult genres)."""
    raw_pairs: list[tuple[str, str]] = [
        ("Sci-Fi", "2010s"),
        ("Psychological", "All-Time"),
        ("Action", "2020s"),
        ("Romance", "Top Rated"),
        ("Fantasy", "2010s"),
        ("Mystery", "2000s"),
        ("Drama", "All-Time"),
        ("Sports", "2010s"),
        ("Adventure", "2020s"),
        ("Thriller", "All-Time"),
        ("Comedy", "2010s"),
        ("Mecha", "2000s"),
        ("Supernatural", "2020s"),
        ("Slice of Life", "Top Rated"),
        ("Action", "2010s"),
        ("Sci-Fi", "All-Time"),
        ("Fantasy", "2020s"),
        ("Mystery", "Top Rated"),
        ("Romance", "2010s"),
        ("Drama", "2000s"),
        ("Horror", "All-Time"),
        ("Adventure", "2010s"),
        ("Psychological", "2010s"),
        ("Comedy", "2020s"),
        ("Music", "Top Rated"),
        ("Action", "2000s"),
        ("Sci-Fi", "2020s"),
        ("Supernatural", "2010s"),
        ("Fantasy", "All-Time"),
        ("Romance", "2020s"),
        ("Drama", "2010s"),
        ("Sports", "2020s"),
        ("Thriller", "Top Rated"),
        ("Adventure", "1990s"),
        ("Mahou Shoujo", "All-Time"),
        ("Action", "1990s"),
        ("Slice of Life", "2010s"),
        ("Mystery", "2020s"),
        ("Sci-Fi", "2000s"),
        ("Comedy", "Top Rated"),
        ("Drama", "2020s"),
        ("Mecha", "1990s"),
        ("Fantasy", "2000s"),
        ("Psychological", "Top Rated"),
        ("Romance", "All-Time"),
        ("Supernatural", "2000s"),
        ("Adventure", "All-Time"),
        ("Sci-Fi", "1990s"),
        ("Action", "Top Rated"),
        ("Music", "All-Time"),
        ("Drama", "1990s"),
        ("Horror", "Top Rated"),
        ("Fantasy", "Top Rated"),
        ("Comedy", "2000s"),
        ("Thriller", "2010s"),
        ("Sports", "Top Rated"),
        ("Mecha", "All-Time"),
        ("Slice of Life", "2020s"),
        ("Mystery", "2010s"),
        ("Supernatural", "Top Rated"),
    ]
    pool: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for genre, era in raw_pairs:
        if genre.lower() in NSFW_GENRES or genre.lower() == "ecchi":
            raise ValueError(f"Refusing unsafe genre in spotlight pool: {genre!r}")
        era_cfg = _ERA_FILTERS[era]
        key = f"fri:genre:{_slugify(genre)}:{_slugify(era)}"
        if key in seen_keys:
            raise ValueError(f"Duplicate genre spotlight key: {key}")
        seen_keys.add(key)
        pool.append(
            {
                "key": key,
                "genre": genre,
                "era": era,
                "label": f"{genre} · {era_cfg['era_label']}",
                "start_greater": era_cfg["start_greater"],
                "start_lesser": era_cfg["start_lesser"],
                "min_popularity": era_cfg["min_popularity"],
                "sort": list(era_cfg["sort"]),
            }
        )
    return tuple(pool)


# Verified AniList Studio IDs (checked against graphql.anilist.co Studio catalogue).
_VERIFIED_CLASSIC_STUDIOS: tuple[tuple[int, str, str], ...] = (
    (569, "MAPPA", "MAPPA"),
    (43, "Ufotable", "ufotable"),
    (2, "Kyoto Animation", "Kyoto Animation"),
    (11, "Madhouse", "MADHOUSE"),
    (4, "Bones", "bones"),
    (858, "Wit Studio", "WIT STUDIO"),
    (14, "Sunrise", "Sunrise"),
    (10, "Production I.G", "Production I.G"),
    (21, "Studio Ghibli", "Studio Ghibli"),
    (561, "A-1 Pictures", "A-1 Pictures"),
    (44, "Shaft", "Shaft"),
    (803, "Trigger", "TRIGGER"),
    (6222, "CloverWorks", "CloverWorks"),
    (314, "White Fox", "WHITE FOX"),
    (287, "David Production", "david production"),
    (7, "J.C.Staff", "J.C.STAFF"),
    (6, "Gainax", "GAINAX"),
    (18, "Toei Animation", "Toei Animation"),
    (6145, "Science SARU", "Science SARU"),
    (1, "Studio Pierrot", "Studio Pierrot"),
    (95, "Doga Kobo", "Doga Kobo"),
    (132, "P.A. Works", "P.A.WORKS"),
    (291, "CoMix Wave Films", "CoMix Wave"),
    (73, "TMS Entertainment", "TMS Entertainment"),
    (290, "Kinema Citrus", "Kinema Citrus"),
    (28, "OLM", "OLM"),
    (112, "Brain's Base", "Brain's Base"),
    (32, "Manglobe", "Manglobe"),
)

# All 31 years from 1995 to 2025 inclusive, ordered to alternate modern & retro eras.
_CLASSIC_YEARS_ORDER: tuple[int, ...] = (
    2023, 2016, 2011, 1998, 2022, 2006, 2019, 1995,
    2024, 2013, 2009, 2001, 2021, 2014, 2004, 1997,
    2025, 2018, 2007, 1999, 2020, 2015, 2012, 2003,
    2017, 2010, 2008, 2005, 2002, 2000, 1996,
)


def _build_studio_year_classics_pool() -> tuple[dict[str, Any], ...]:
    """Build 59 interleaved Studio (28) & Year (31, 1995-2025) classics themes."""
    studios = [
        {
            "key": f"sat:studio:{_slugify(display)}",
            "kind": "studio",
            "studio_id": studio_id,
            "studio_name": display,
            "anilist_name": anilist_name,
            "label": f"{display} Classics",
            "board_title": f"{display} Classics Top 5",
            "slot_badge": "SAT · STUDIO CLASSICS",
        }
        for studio_id, display, anilist_name in _VERIFIED_CLASSIC_STUDIOS
    ]
    years = [
        {
            "key": f"sat:year:{year}",
            "kind": "year",
            "year": year,
            "start_greater": (year - 1) * 10000 + 1231,
            "start_lesser": (year + 1) * 10000 + 101,
            "label": f"Classics of {year}",
            "board_title": f"Best Anime of {year} Top 5",
            "slot_badge": "SAT · YEAR CLASSICS",
        }
        for year in _CLASSIC_YEARS_ORDER
    ]
    interleaved: list[dict[str, Any]] = []
    max_len = max(len(studios), len(years))
    for i in range(max_len):
        if i < len(studios):
            interleaved.append(studios[i])
        if i < len(years):
            interleaved.append(years[i])
    return tuple(interleaved)


GENRE_SPOTLIGHT_POOL: tuple[dict[str, Any], ...] = _build_genre_spotlight_pool()
STUDIO_YEAR_CLASSICS_POOL: tuple[dict[str, Any], ...] = _build_studio_year_classics_pool()


# ---------------------------------------------------------------------------
# AniList GraphQL Queries (Zero API Keys, Strict isAdult: false + Hentai ban)
# ---------------------------------------------------------------------------

_MEDIA_FIELDS = """
      id
      type
      isAdult
      title {
        english
        romaji
      }
      averageScore
      trending
      popularity
      episodes
      seasonYear
      format
      nextAiringEpisode {
        episode
        airingAt
      }
      coverImage {
        large
        color
      }
      genres
""".strip()

_CLASSICS_MEDIA_FIELDS = f"""
{_MEDIA_FIELDS}
      relations {{
        edges {{
          relationType
          node {{
            id
            type
          }}
        }}
      }}
""".strip()

ANILIST_TRENDING_QUERY = f"""
query ($page: Int, $perPage: Int) {{
  Page(page: $page, perPage: $perPage) {{
    media(
      type: ANIME
      status: RELEASING
      sort: [TRENDING_DESC]
      isAdult: false
      genre_not_in: ["Hentai", "Erotica"]
    ) {{
      {_MEDIA_FIELDS}
    }}
  }}
}}
""".strip()

ANILIST_SCORED_AIRING_QUERY = f"""
query ($page: Int, $perPage: Int, $minScore: Int) {{
  Page(page: $page, perPage: $perPage) {{
    media(
      type: ANIME
      status: RELEASING
      averageScore_greater: $minScore
      sort: [SCORE_DESC]
      isAdult: false
      genre_not_in: ["Hentai", "Erotica"]
    ) {{
      {_MEDIA_FIELDS}
    }}
  }}
}}
""".strip()

ANILIST_POPULAR_AIRING_QUERY = """
query ($page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    media(
      type: ANIME
      status: RELEASING
      sort: [POPULARITY_DESC]
      isAdult: false
      genre_not_in: ["Hentai", "Erotica"]
    ) {
      id
      isAdult
      popularity
      genres
    }
  }
}
""".strip()

ANILIST_AIRING_SCHEDULES_QUERY = f"""
query ($page: Int, $perPage: Int, $start: Int, $end: Int) {{
  Page(page: $page, perPage: $perPage) {{
    airingSchedules(
      airingAt_greater: $start
      airingAt_lesser: $end
      sort: [TIME]
    ) {{
      id
      airingAt
      timeUntilAiring
      episode
      media {{
        {_MEDIA_FIELDS}
      }}
    }}
  }}
}}
""".strip()

ANILIST_STUDIO_CLASSICS_QUERY = f"""
query ($studioId: Int, $page: Int, $perPage: Int) {{
  Studio(id: $studioId) {{
    id
    name
    media(sort: [SCORE_DESC], isMain: true, page: $page, perPage: $perPage) {{
      nodes {{
        {_CLASSICS_MEDIA_FIELDS}
      }}
    }}
  }}
}}
""".strip()

ANILIST_YEAR_CLASSICS_QUERY = f"""
query ($page: Int, $perPage: Int, $startGreater: FuzzyDateInt, $startLesser: FuzzyDateInt) {{
  Page(page: $page, perPage: $perPage) {{
    media(
      type: ANIME
      startDate_greater: $startGreater
      startDate_lesser: $startLesser
      sort: [SCORE_DESC]
      isAdult: false
      genre_not_in: ["Hentai", "Erotica"]
    ) {{
      {_CLASSICS_MEDIA_FIELDS}
    }}
  }}
}}
""".strip()


def _build_genre_spotlight_query(theme: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build a minimal GraphQL query + variables for a Friday (genre, era) combo."""
    var_defs = ["$page: Int", "$perPage: Int", "$genre: String", "$sort: [MediaSort]"]
    media_args = [
        "type: ANIME",
        "genre: $genre",
        "sort: $sort",
        "isAdult: false",
        'genre_not_in: ["Hentai", "Erotica"]',
    ]
    variables: dict[str, Any] = {
        "page": 1,
        "perPage": ANILIST_CLASSICS_PER_PAGE,
        "genre": str(theme["genre"]),
        "sort": list(theme.get("sort") or ["SCORE_DESC"]),
    }
    if theme.get("start_greater") is not None:
        var_defs.append("$startGreater: FuzzyDateInt")
        media_args.append("startDate_greater: $startGreater")
        variables["startGreater"] = int(theme["start_greater"])
    if theme.get("start_lesser") is not None:
        var_defs.append("$startLesser: FuzzyDateInt")
        media_args.append("startDate_lesser: $startLesser")
        variables["startLesser"] = int(theme["start_lesser"])
    if theme.get("min_popularity") is not None:
        var_defs.append("$minPopularity: Int")
        media_args.append("popularity_greater: $minPopularity")
        variables["minPopularity"] = int(theme["min_popularity"])

    args_block = "\n      ".join(media_args)
    query = f"""
query ({", ".join(var_defs)}) {{
  Page(page: $page, perPage: $perPage) {{
    media(
      {args_block}
    ) {{
      {_CLASSICS_MEDIA_FIELDS}
    }}
  }}
}}
""".strip()
    return query, variables


# ---------------------------------------------------------------------------
# Timezone & Slot Resolution
# ---------------------------------------------------------------------------

def resolve_toronto_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(CHANNEL_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=CHANNEL_TZ)
    return now.astimezone(CHANNEL_TZ)


def resolve_slot(slot_arg: str = "auto", *, now: datetime | None = None) -> str:
    """Resolve ``--slot`` (``auto|mon|tue|wed|thu|fri|sat|sun``) via America/Toronto weekday."""
    cleaned = (slot_arg or "auto").strip().lower()
    if cleaned in VALID_SLOTS:
        return cleaned
    if cleaned != "auto":
        raise ValueError(
            f"Unsupported slot {slot_arg!r}; expected auto|mon|tue|wed|thu|fri|sat|sun"
        )
    current = resolve_toronto_now(now)
    return WEEKDAY_TO_SLOT[current.isoweekday()]


# ---------------------------------------------------------------------------
# Low-level validators & formatters
# ---------------------------------------------------------------------------

def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"\s+", " ", raw).strip()


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val


def _parse_non_negative_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, val)


def _parse_finite_positive_number(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return int(round(val))


def _parse_finite_non_negative_number(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return int(round(val))


def is_nsfw_media(media: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(is_nsfw, reason)`` for an AniList media payload."""
    raw_adult = media.get("isAdult")
    if raw_adult is True:
        return True, "is_adult_flag"
    if isinstance(raw_adult, str) and raw_adult.strip().lower() in {"true", "1", "yes"}:
        return True, "is_adult_flag"

    raw_genres = media.get("genres")
    if isinstance(raw_genres, list):
        for genre in raw_genres:
            cleaned = _clean_text(genre).lower()
            if cleaned in NSFW_GENRES:
                return True, f"nsfw_genre:{cleaned}"

    return False, ""


def pick_english_title(title_obj: Any) -> tuple[str, str, str]:
    """Return ``(display_title, english_title, romaji_title)`` preferring English."""
    if not isinstance(title_obj, dict):
        return "", "", ""
    english = _clean_text(title_obj.get("english"))
    romaji = _clean_text(title_obj.get("romaji"))
    display = english or romaji
    return display, english, romaji


def validate_cover_url(raw: Any, *, allow_demo: bool = False) -> str:
    """Accept AniList CDN HTTPS covers; inline artwork is offline-demo only."""
    url = _clean_text(raw)
    if not url:
        raise ValueError("Missing coverImage.large URL")
    if allow_demo and url.lower().startswith("data:image/"):
        return url
    return cover_fetch.validate_cover_url(url, "anime")


def normalize_hex_color(raw: Any, fallback: str = "#8b5cf6") -> str:
    text = _clean_text(raw)
    if _HEX_COLOR_RE.fullmatch(text):
        return text.lower()
    return fallback


def format_episode_info(
    next_airing: Any,
    total_episodes: Any,
) -> tuple[int | None, int | None, int | None, str]:
    """Return ``(latest_episode, next_episode, total_episodes, episode_label)``.

    AniList ``nextAiringEpisode.episode`` reports the *next* episode to air, so
    when ``episode == 8`` the most recently aired episode is ``EP 07``.
    """
    next_ep: int | None = None
    if isinstance(next_airing, dict):
        next_ep = _parse_positive_int(next_airing.get("episode"))
    total_eps = _parse_positive_int(total_episodes)

    if next_ep is not None:
        if next_ep >= 2:
            latest_ep = next_ep - 1
            return latest_ep, next_ep, total_eps, f"EP {latest_ep:02d}"
        # Episode 1 has not aired yet; avoid rendering "EP 00".
        return 1, 1, total_eps, "EP 01"

    if total_eps is not None:
        return None, None, total_eps, f"{total_eps} EPS"

    return None, None, None, "AIRING"


def format_classic_episode_label(
    season_year: int | None,
    total_episodes: int | None,
    media_format: str | None,
) -> str:
    """Format crisp episode/format + year pill for classic archive charts (Fri/Sat)."""
    fmt = _clean_text(media_format).upper()
    if fmt == "MOVIE":
        unit = "FILM"
    elif total_episodes is not None:
        unit = "FILM" if total_episodes == 1 and fmt in {"", "MOVIE"} else f"{total_episodes} EPS"
    else:
        unit = fmt or "SERIES"

    if season_year is not None:
        return f"{season_year} · {unit}"
    return unit


def format_countdown_label(seconds_until: int) -> tuple[int, str]:
    """Format countdown seconds into ``(hours_rounded, badge_label)`` (e.g. ``IN 5H``)."""
    secs = max(0, int(seconds_until))
    if secs < 3600:
        mins = max(1, int(math.ceil(secs / 60.0)))
        return 0, f"IN {mins}M"
    hours = max(1, int(round(secs / 3600.0)))
    return hours, f"IN {hours}H"


def format_score(raw_score: Any) -> tuple[int | None, str]:
    """Format AniList averageScore (0-100) into ``(int_score, display_label)``."""
    if raw_score is None or isinstance(raw_score, bool):
        return None, "NR"
    try:
        val = float(raw_score)
    except (TypeError, ValueError):
        return None, "NR"
    if not math.isfinite(val) or val <= 0 or val > 100:
        return None, "NR"
    rounded = int(round(val))
    return rounded, f"{rounded}%"


def format_compact_int(value: int) -> str:
    n = max(0, int(value))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.0f}K"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"


_TRAILING_STOPWORDS: frozenset[str] = frozenset(
    {"a", "an", "and", "at", "by", "for", "from", "in", "into", "of", "on", "or", "the", "to", "with"}
)


def shorten_display_title(title: str, max_chars: int = 38) -> str:
    cleaned = _clean_text(title)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1].rstrip(" :;,-—/|")
    if " " in cut and len(cut) > max_chars // 2:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" :;,-—/|")
        if len(word_cut) >= max_chars // 2:
            cut = word_cut
    words = cut.split(" ")
    while len(words) > 2 and words[-1].rstrip(":;,-—/|").lower() in _TRAILING_STOPWORDS:
        words.pop()
    cut = " ".join(words).rstrip(" :;,-—/|")
    return f"{cut}…"


# ---------------------------------------------------------------------------
# AniList GraphQL Client & Record Normalization
# ---------------------------------------------------------------------------

def query_anilist(
    query: str,
    variables: dict[str, Any],
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """POST one GraphQL query to AniList and return the validated ``data`` dict."""
    payload = http_utils.post_json(
        ANILIST_GRAPHQL_URL,
        json_body={"query": query, "variables": variables},
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        timeout=timeout,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from AniList, got {type(payload).__name__}")
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        messages = [
            str(err.get("message") or err) if isinstance(err, dict) else str(err)
            for err in errors[:3]
        ]
        raise RuntimeError(f"AniList GraphQL errors: {'; '.join(messages)}")

    data_obj = payload.get("data")
    if not isinstance(data_obj, dict):
        raise ValueError("AniList GraphQL response missing data object")
    return data_obj


def _extract_page_media(data_obj: dict[str, Any]) -> list[dict[str, Any]]:
    page_obj = data_obj.get("Page")
    media_list = page_obj.get("media") if isinstance(page_obj, dict) else None
    if not isinstance(media_list, list):
        raise ValueError("AniList GraphQL response missing data.Page.media list")
    return media_list


def fetch_trending_media(
    *,
    per_page: int = ANILIST_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList public GraphQL API for trending currently-airing anime."""
    data_obj = query_anilist(
        ANILIST_TRENDING_QUERY,
        {"page": int(page), "perPage": int(per_page)},
        timeout=timeout,
    )
    return _extract_page_media(data_obj)


def fetch_scored_airing_media(
    *,
    min_score: int = TUE_MIN_SCORE,
    per_page: int = ANILIST_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList for currently-airing anime sorted by SCORE_DESC above ``min_score``."""
    data_obj = query_anilist(
        ANILIST_SCORED_AIRING_QUERY,
        {"page": int(page), "perPage": int(per_page), "minScore": int(min_score)},
        timeout=timeout,
    )
    return _extract_page_media(data_obj)


def fetch_popular_airing_media(
    *,
    per_page: int = 15,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList for currently-airing anime sorted by POPULARITY_DESC."""
    data_obj = query_anilist(
        ANILIST_POPULAR_AIRING_QUERY,
        {"page": int(page), "perPage": int(per_page)},
        timeout=timeout,
    )
    return _extract_page_media(data_obj)


def fetch_airing_schedules(
    *,
    start_ts: int,
    end_ts: int,
    per_page: int = ANILIST_AIRING_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList ``airingSchedules`` within ``(start_ts, end_ts)`` sorted by TIME."""
    data_obj = query_anilist(
        ANILIST_AIRING_SCHEDULES_QUERY,
        {
            "page": int(page),
            "perPage": int(per_page),
            "start": int(start_ts),
            "end": int(end_ts),
        },
        timeout=timeout,
    )
    page_obj = data_obj.get("Page")
    schedules = page_obj.get("airingSchedules") if isinstance(page_obj, dict) else None
    if not isinstance(schedules, list):
        raise ValueError("AniList GraphQL response missing data.Page.airingSchedules list")
    return schedules


def fetch_genre_spotlight_media(
    theme: dict[str, Any],
    *,
    per_page: int = ANILIST_CLASSICS_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList for one Friday ``(genre, decade_or_era)`` combination."""
    query, variables = _build_genre_spotlight_query(theme)
    variables["page"] = int(page)
    variables["perPage"] = int(per_page)
    data_obj = query_anilist(query, variables, timeout=timeout)
    return _extract_page_media(data_obj)


def fetch_studio_classics_media(
    studio_id: int,
    *,
    per_page: int = ANILIST_CLASSICS_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList ``Studio(id)`` main anime productions sorted by SCORE_DESC."""
    data_obj = query_anilist(
        ANILIST_STUDIO_CLASSICS_QUERY,
        {"studioId": int(studio_id), "page": int(page), "perPage": int(per_page)},
        timeout=timeout,
    )
    studio_obj = data_obj.get("Studio")
    media_conn = studio_obj.get("media") if isinstance(studio_obj, dict) else None
    nodes = media_conn.get("nodes") if isinstance(media_conn, dict) else None
    if not isinstance(nodes, list):
        raise ValueError(f"AniList GraphQL response missing Studio({studio_id}).media.nodes list")
    return nodes


def fetch_year_classics_media(
    year: int,
    *,
    per_page: int = ANILIST_CLASSICS_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList top-rated non-adult anime released in calendar ``year``."""
    data_obj = query_anilist(
        ANILIST_YEAR_CLASSICS_QUERY,
        {
            "page": int(page),
            "perPage": int(per_page),
            "startGreater": (int(year) - 1) * 10000 + 1231,
            "startLesser": (int(year) + 1) * 10000 + 101,
        },
        timeout=timeout,
    )
    return _extract_page_media(data_obj)


def parse_media_record(
    media: dict[str, Any],
    *,
    require_positive_trending: bool = True,
    allow_demo: bool = False,
) -> dict[str, Any]:
    """Validate and normalize one AniList media object."""
    if not isinstance(media, dict):
        raise ValueError(f"Expected media object, got {type(media).__name__}")

    media_type = _clean_text(media.get("type")).upper()
    if media_type and media_type != "ANIME":
        raise ValueError(f"Non-anime media type rejected: {media_type!r}")

    anime_id = _parse_positive_int(media.get("id"))
    if anime_id is None:
        raise ValueError(f"Invalid or missing anime id: {media.get('id')!r}")

    display_title, english_title, romaji_title = pick_english_title(media.get("title"))
    if not display_title:
        raise ValueError(f"Anime {anime_id} is missing both English and Romaji titles")

    if require_positive_trending:
        trending = _parse_finite_positive_number(media.get("trending"))
        if trending is None:
            raise ValueError(
                f"Anime {anime_id} ({display_title}) has invalid trending value: {media.get('trending')!r}"
            )
    else:
        parsed_trending = _parse_finite_non_negative_number(media.get("trending"))
        trending = parsed_trending if parsed_trending is not None else 0

    cover_obj = media.get("coverImage")
    if not isinstance(cover_obj, dict):
        raise ValueError(f"Anime {anime_id} ({display_title}) is missing coverImage object")
    cover_url = validate_cover_url(cover_obj.get("large"), allow_demo=allow_demo)
    accent_color = normalize_hex_color(cover_obj.get("color"))

    popularity = _parse_non_negative_int(media.get("popularity"))
    score, score_label = format_score(media.get("averageScore"))
    latest_ep, next_ep, total_eps, episode_label = format_episode_info(
        media.get("nextAiringEpisode"),
        media.get("episodes"),
    )
    season_year = _parse_positive_int(media.get("seasonYear"))
    media_format = _clean_text(media.get("format")).upper() or None

    genres: list[str] = []
    if isinstance(media.get("genres"), list):
        for raw_g in media["genres"]:
            cleaned_g = _clean_text(raw_g)
            if cleaned_g and cleaned_g not in genres:
                genres.append(cleaned_g)

    related_anime_ids = _extract_related_anime_ids(media.get("relations"), self_id=anime_id)

    return {
        "id": anime_id,
        "is_adult": False,
        "title": display_title,
        "short_title": shorten_display_title(display_title),
        "title_english": english_title or None,
        "title_romaji": romaji_title or None,
        "average_score": score,
        "score_label": score_label,
        "trending": trending,
        "trending_label": format_compact_int(trending),
        "popularity": popularity,
        "popularity_label": format_compact_int(popularity),
        "episodes": total_eps,
        "season_year": season_year,
        "format": media_format,
        "next_episode": next_ep,
        "latest_episode": latest_ep,
        "episode_label": episode_label,
        "cover_image_url": cover_url,
        "accent_color": accent_color,
        "genres": genres[:3],
        "genre_label": " · ".join(genres[:2]) if genres else "Anime",
        "related_anime_ids": related_anime_ids,
    }


def _extract_related_anime_ids(raw_relations: Any, *, self_id: int) -> list[int]:
    """Extract anime IDs belonging to the same franchise from AniList ``relations.edges``."""
    if not isinstance(raw_relations, dict):
        return []
    edges = raw_relations.get("edges")
    if not isinstance(edges, list):
        return []
    related: set[int] = set()
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        rel_type = _clean_text(edge.get("relationType")).upper()
        if rel_type not in FRANCHISE_RELATION_TYPES:
            continue
        node = edge.get("node")
        if not isinstance(node, dict):
            continue
        node_type = _clean_text(node.get("type")).upper()
        if node_type and node_type != "ANIME":
            continue
        nid = _parse_positive_int(node.get("id"))
        if nid is not None and nid != self_id:
            related.add(nid)
    return sorted(related)


_FRANCHISE_SUFFIX_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:season|part|cour|stage|series|chapter)\s*[0-9ivx]+\b.*$"
    r"|\b(?:\d+(?:st|nd|rd|th)|first|second|third|fourth|fifth)\s+season\b.*$"
    r"|\b(?:the\s+)?(?:final\s+(?:season|chapter|arc|part)|the\s+movie|movie\s*\d*|ova)\b.*$"
    r"|[\[\(].*$"
    r"|\s+(?:ii|iii|iv|v|vi|vii|viii|ix)(?=\s*(?:$|[!?.:;\-–—/\(\[]))\b.*$"
    r"|\s+r\d+\b.*$"
    r")"
)
_FRANCHISE_TRAIL_DIGIT_RE = re.compile(r"\s+[0-9]$")
_FRANCHISE_SPLIT_RE = re.compile(r"(?::|\s[-–—]\s|/)")


def _franchise_title_keys(item: dict[str, Any]) -> set[str]:
    """Derive conservative normalized franchise stems/prefixes from English and Romaji titles."""
    keys: set[str] = set()
    for raw in (item.get("title_english"), item.get("title_romaji"), item.get("title")):
        text = _clean_text(raw).lower()
        if not text:
            continue
        # 1. Strip explicit sequel/season/movie/chapter suffixes.
        stripped = _FRANCHISE_SUFFIX_RE.sub("", text).strip(" °'.!?☆★-–—:;/")
        stripped = _FRANCHISE_TRAIL_DIGIT_RE.sub("", stripped).strip(" °'.!?☆★-–—:;/")
        stem = re.sub(r"[^a-z0-9]+", "", stripped)
        if len(stem) >= 4:
            keys.add(f"stem:{stem}")
            keys.add(f"prefix:{stem}")

        # 2. Extract explicit colon/dash/slash franchise prefix when substantial (>= 4 alnum chars).
        parts = _FRANCHISE_SPLIT_RE.split(text, maxsplit=1)
        if len(parts) > 1:
            head = _FRANCHISE_SUFFIX_RE.sub("", parts[0]).strip(" °'.!?☆★-–—:;/")
            head = _FRANCHISE_TRAIL_DIGIT_RE.sub("", head).strip(" °'.!?☆★-–—:;/")
            prefix = re.sub(r"[^a-z0-9]+", "", head)
            if len(prefix) >= 4:
                keys.add(f"prefix:{prefix}")
    return keys


def deduplicate_by_franchise(
    ranked: list[dict[str, Any]],
    *,
    min_keep: int = TOP_N,
) -> tuple[list[dict[str, Any]], int]:
    """Keep at most one highest-ranked entry per anime franchise (same IP = 1 slot).

    Links entries belonging to the same franchise via connected components over:
    1. AniList ``relations`` edges (PREQUEL/SEQUEL/PARENT/SIDE_STORY/SUMMARY/ALTERNATIVE/SPIN_OFF/etc.)
    2. Conservative normalized title stems/prefixes (handles distant multi-hop seasons and offline fixtures).

    If fewer than ``min_keep`` distinct franchises exist in ``ranked``, backfills remaining slots
    in rank order so valid narrow pools still meet the fail-closed quality gate.
    """
    if len(ranked) <= 1:
        return list(ranked), 0

    parent: dict[tuple[str, Any], tuple[str, Any]] = {}

    def find(node: tuple[str, Any]) -> tuple[str, Any]:
        root = node
        while parent.get(root, root) != root:
            root = parent[root]
        while parent.get(node, node) != root:
            nxt = parent[node]
            parent[node] = root
            node = nxt
        return root

    def union(a: tuple[str, Any], b: tuple[str, Any]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for idx, item in enumerate(ranked):
        item_node = ("item", idx)
        parent.setdefault(item_node, item_node)
        anime_node = ("anime", int(item["id"]))
        parent.setdefault(anime_node, anime_node)
        union(item_node, anime_node)
        for rid in item.get("related_anime_ids") or ():
            rel_node = ("anime", int(rid))
            parent.setdefault(rel_node, rel_node)
            union(item_node, rel_node)
        for tkey in _franchise_title_keys(item):
            title_node = ("title", tkey)
            parent.setdefault(title_node, title_node)
            union(item_node, title_node)

    unique_items: list[dict[str, Any]] = []
    overflow_dups: list[dict[str, Any]] = []
    seen_roots: set[tuple[str, Any]] = set()

    for idx, item in enumerate(ranked):
        root = find(("item", idx))
        if root not in seen_roots:
            seen_roots.add(root)
            unique_items.append(item)
        else:
            overflow_dups.append(item)

    if len(unique_items) < min_keep and overflow_dups:
        needed = min_keep - len(unique_items)
        backfilled = overflow_dups[:needed]
        skipped = len(overflow_dups) - len(backfilled)
        return unique_items + backfilled, skipped

    return unique_items, len(overflow_dups)


def _collect_valid_records(
    raw_media: list[dict[str, Any]],
    *,
    require_positive_trending: bool,
    exclude_music_format: bool = False,
    allow_demo: bool = False,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Filter NSFW / malformed / duplicate entries and return ``(records, nsfw_count, errors)``."""
    nsfw_filtered_count = 0
    malformed_errors: list[str] = []
    valid_records: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for idx, media in enumerate(raw_media or [], start=1):
        if not isinstance(media, dict):
            malformed_errors.append(f"entry#{idx}: non-object payload")
            continue
        nsfw, _reason = is_nsfw_media(media)
        if nsfw:
            nsfw_filtered_count += 1
            continue
        if exclude_music_format and _clean_text(media.get("format")).upper() == "MUSIC":
            continue
        try:
            record = parse_media_record(
                media,
                require_positive_trending=require_positive_trending,
                allow_demo=allow_demo,
            )
        except (ValueError, KeyError, TypeError) as exc:
            malformed_errors.append(str(exc))
            continue
        if record["id"] in seen_ids:
            continue
        seen_ids.add(record["id"])
        valid_records.append(record)

    return valid_records, nsfw_filtered_count, malformed_errors


# ---------------------------------------------------------------------------
# History Lookup Helpers (7-Day Snapshots, Permanent Pools)
# ---------------------------------------------------------------------------

def _extract_ranks_from_entry(entry: Any) -> dict[str, int]:
    """Extract ``{anime_id_str: rank_int}`` from a stored HistoryStore entry."""
    if not isinstance(entry, dict):
        return {}
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else entry
    if not isinstance(meta, dict):
        return {}

    raw_ranks = meta.get("ranks")
    ranks: dict[str, int] = {}
    if isinstance(raw_ranks, dict):
        for raw_id, raw_rank in raw_ranks.items():
            key = str(raw_id).strip()
            rank_val = _parse_positive_int(raw_rank)
            if key and rank_val is not None:
                ranks[key] = rank_val
        if ranks:
            return ranks

    top_ids = meta.get("top5_ids")
    if isinstance(top_ids, list):
        for idx, raw_id in enumerate(top_ids, start=1):
            key = str(raw_id).strip()
            if key and key not in ranks:
                ranks[key] = idx
    return ranks


def extract_weekly_ranks(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    slot: str = "mon",
    min_age_days: int = WEEKLY_MIN_AGE_DAYS,
    max_age_days: int = WEEKLY_MAX_AGE_DAYS,
    allow_legacy_date_keys: bool | None = None,
) -> tuple[str | None, dict[str, int]]:
    """Find the closest ~7-day-old snapshot for ``slot`` (strictly ignoring < 5-day snapshots).

    Prioritizes same-slot snapshots (``snapshot:<slot>:YYYY-MM-DD``) closest to
    7 days before ``current_date``. For ``mon`` and ``sun`` (trending charts),
    legacy plain ``YYYY-MM-DD`` keys from prior versions are accepted as a
    lower-priority fallback when >= ``min_age_days`` old.
    """
    if not isinstance(history_data, dict):
        return None, {}
    entries = history_data.get("entries")
    if not isinstance(entries, dict) or not entries:
        return None, {}

    slot_norm = slot.strip().lower()
    use_legacy = (
        slot_norm in {"mon", "sun"}
        if allow_legacy_date_keys is None
        else bool(allow_legacy_date_keys)
    )
    target_day = date.fromisoformat(current_date)
    # (tier, distance_from_7d, -entry_ordinal, iso_date, ranks)
    candidates: list[tuple[int, int, int, str, dict[str, int]]] = []

    for raw_key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        key = str(raw_key).strip()
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        meta_slot = _clean_text(meta.get("slot")).lower()

        entry_day: date | None = None
        iso_str: str | None = None
        tier: int | None = None

        snap_match = _SNAPSHOT_KEY_RE.fullmatch(key)
        if snap_match:
            key_slot, iso_str = snap_match.group(1), snap_match.group(2)
            if key_slot != slot_norm:
                continue
            tier = 0
        elif _ISO_DATE_RE.fullmatch(key):
            iso_str = key
            if meta_slot == slot_norm:
                tier = 0
            elif use_legacy and meta_slot in {"", "mon", "sun", "trending"}:
                tier = 1
            else:
                continue
        else:
            continue

        try:
            entry_day = date.fromisoformat(iso_str)
        except ValueError:
            continue

        age_days = (target_day - entry_day).days
        if age_days < min_age_days or age_days > max_age_days:
            continue

        ranks = _extract_ranks_from_entry(entry)
        if ranks:
            candidates.append((tier, abs(age_days - 7), -entry_day.toordinal(), iso_str, ranks))

    if not candidates:
        return None, {}

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    _tier, _dist, _neg_ord, prev_date, prev_ranks = candidates[0]
    return prev_date, prev_ranks


def extract_previous_ranks(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    slot: str = "mon",
) -> tuple[str | None, dict[str, int]]:
    """Backwards-compatible alias for weekly (~7-day) snapshot rank lookup."""
    return extract_weekly_ranks(history_data, current_date=current_date, slot=slot)


def extract_permanent_seen_keys(
    history_data: dict[str, Any] | None,
    *,
    prefix: str,
) -> set[str]:
    """Return permanently recorded theme keys starting with ``prefix``."""
    if not isinstance(history_data, dict):
        return set()
    entries = history_data.get("entries")
    if not isinstance(entries, dict):
        return set()
    return {
        str(key).strip()
        for key in entries.keys()
        if str(key).strip().startswith(prefix)
    }


def select_next_genre_spotlight(
    history_data: dict[str, Any] | None,
    *,
    skip_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Pick the next permanently unseen Friday ``(genre, era)`` theme."""
    used = extract_permanent_seen_keys(history_data, prefix="fri:genre:")
    if skip_keys:
        used |= set(skip_keys)
    for theme in GENRE_SPOTLIGHT_POOL:
        if theme["key"] not in used:
            return dict(theme)
    raise RuntimeError(
        f"All {len(GENRE_SPOTLIGHT_POOL)} Friday Genre Spotlight combinations have already been published."
    )


def select_next_studio_year_classic(
    history_data: dict[str, Any] | None,
    *,
    skip_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Pick the next permanently unseen Saturday Studio or Year classic theme."""
    used = extract_permanent_seen_keys(history_data, prefix="sat:")
    if skip_keys:
        used |= set(skip_keys)
    for theme in STUDIO_YEAR_CLASSICS_POOL:
        if theme["key"] not in used:
            return dict(theme)
    raise RuntimeError(
        f"All {len(STUDIO_YEAR_CLASSICS_POOL)} Saturday Studio & Year Classic themes have already been published."
    )


def compute_rank_delta(
    anime_id: int | str,
    current_rank: int,
    previous_ranks: dict[str, int] | None,
) -> tuple[int | None, int | None, str, str]:
    """Compute rank movement: ``(prev_rank, delta, label, direction)``.

    - Climbed: ``▲ +3`` (direction ``up``)
    - Dropped: ``▼ -2`` (direction ``down``)
    - Unchanged: ``—`` (direction ``flat``)
    - Newly entered chart: ``NEW`` (direction ``new``)
    """
    key = str(anime_id).strip()
    if not previous_ranks or key not in previous_ranks:
        return None, None, "NEW", "new"

    prev_rank = int(previous_ranks[key])
    delta = prev_rank - int(current_rank)
    if delta > 0:
        return prev_rank, delta, f"▲ +{delta}", "up"
    if delta < 0:
        return prev_rank, delta, f"▼ {delta}", "down"
    return prev_rank, 0, "—", "flat"


# ---------------------------------------------------------------------------
# Fail-closed Quality Gate
# ---------------------------------------------------------------------------

def validate_quality_gate(
    items: list[dict[str, Any]],
    *,
    slot: str = "mon",
    min_valid: int = MIN_VALID_ANIME,
    fetched_count: int = 0,
    nsfw_filtered_count: int = 0,
    malformed_errors: list[str] | None = None,
    allow_demo: bool = False,
) -> dict[str, Any]:
    """Fail-closed validation requiring >= 5 valid non-adult anime with complete data."""
    slot_norm = (slot or "mon").strip().lower()
    errors = list(malformed_errors or [])
    if len(items) < min_valid:
        detail = f"; malformed={errors[:3]}" if errors else ""
        raise RuntimeError(
            f"Quality gate failed ({slot_norm}): Only {len(items)} valid non-adult anime available "
            f"(minimum required: {min_valid}, fetched: {fetched_count}, "
            f"nsfw_filtered: {nsfw_filtered_count}){detail}"
        )

    seen_ids: set[int] = set()
    for idx, item in enumerate(items, start=1):
        if item.get("is_adult") is True:
            raise RuntimeError(f"Quality gate failed: item #{idx} flagged as adult content")
        genres_lower = {_clean_text(g).lower() for g in (item.get("genres") or [])}
        if genres_lower & NSFW_GENRES:
            raise RuntimeError(f"Quality gate failed: item #{idx} contains NSFW genre")

        anime_id = _parse_positive_int(item.get("id"))
        if anime_id is None or anime_id in seen_ids:
            raise RuntimeError(
                f"Quality gate failed: item #{idx} has invalid or duplicate id {item.get('id')!r}"
            )
        seen_ids.add(anime_id)

        if not _clean_text(item.get("title")):
            raise RuntimeError(f"Quality gate failed: item #{idx} has empty title")

        try:
            validate_cover_url(item.get("cover_image_url"), allow_demo=allow_demo)
        except ValueError as exc:
            raise RuntimeError(f"Quality gate failed: item #{idx} cover image invalid: {exc}") from exc

        if slot_norm in {"mon", "sun"}:
            if _parse_finite_positive_number(item.get("trending")) is None:
                raise RuntimeError(f"Quality gate failed: item #{idx} has invalid trending score")
        elif slot_norm == "tue":
            score = item.get("average_score")
            if score is None or int(score) <= TUE_MIN_SCORE:
                raise RuntimeError(
                    f"Quality gate failed: item #{idx} score {score!r} does not exceed {TUE_MIN_SCORE}"
                )
        elif slot_norm == "wed":
            score = item.get("average_score")
            if score is None or int(score) <= WED_MIN_SCORE:
                raise RuntimeError(
                    f"Quality gate failed: item #{idx} score {score!r} does not exceed {WED_MIN_SCORE}"
                )
        elif slot_norm == "thu":
            if not _clean_text(item.get("countdown_label")) or "EP " not in _clean_text(
                item.get("episode_label")
            ):
                raise RuntimeError(f"Quality gate failed: item #{idx} missing Thursday countdown/episode")
        elif slot_norm in {"fri", "sat"}:
            score = item.get("average_score")
            pop = _parse_non_negative_int(item.get("popularity"))
            if (score is None or int(score) <= 0) and pop <= 0:
                raise RuntimeError(f"Quality gate failed: item #{idx} missing score and popularity")

        if item.get("delta_direction") not in {"up", "down", "flat", "new"} or not _clean_text(
            item.get("delta_label")
        ):
            raise RuntimeError(f"Quality gate failed: item #{idx} missing valid delta fields")

        if not _clean_text(item.get("badge_label")) or item.get("badge_tone") not in VALID_BADGE_TONES:
            raise RuntimeError(f"Quality gate failed: item #{idx} missing valid featured badge")

    return {
        "status": "pass",
        "slot": slot_norm,
        "valid_count": len(items),
        "minimum_required": min_valid,
        "fetched_count": fetched_count,
        "nsfw_filtered_count": nsfw_filtered_count,
        "malformed_count": len(errors),
        "malformed_errors": errors[:10],
    }


def _select_biggest_mover(top_items: list[dict[str, Any]]) -> dict[str, Any]:
    climbers = [item for item in top_items if (item.get("rank_delta") or 0) > 0]
    if climbers:
        return max(climbers, key=lambda item: (int(item["rank_delta"]), -int(item["rank"])))
    new_entries = [item for item in top_items if item.get("delta_direction") == "new"]
    if new_entries:
        return new_entries[0]
    movers = [item for item in top_items if item.get("rank_delta") not in (None, 0)]
    if movers:
        return max(movers, key=lambda item: (abs(int(item["rank_delta"])), -int(item["rank"])))
    return top_items[0]


def _select_highest_rated(top_items: list[dict[str, Any]]) -> dict[str, Any]:
    return max(
        top_items,
        key=lambda item: (
            item["average_score"] if item.get("average_score") is not None else -1,
            int(item.get("popularity") or 0),
            -int(item["rank"]),
        ),
    )


def _select_most_popular(top_items: list[dict[str, Any]]) -> dict[str, Any]:
    return max(
        top_items,
        key=lambda item: (
            int(item.get("popularity") or 0),
            item["average_score"] if item.get("average_score") is not None else -1,
            -int(item["rank"]),
        ),
    )


def _select_soonest_airing(top_items: list[dict[str, Any]]) -> dict[str, Any]:
    return min(
        top_items,
        key=lambda item: (
            int(item.get("airing_at") if item.get("airing_at") is not None else 10**18),
            int(item["rank"]),
        ),
    )


def extract_recent_cover_leads(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    lookback_days: int = 2,
) -> dict[str, str]:
    """Extract ``{iso_date: lead_anime_id_str}`` for the previous ``lookback_days`` days."""
    if not isinstance(history_data, dict):
        return {}
    try:
        target_day = date.fromisoformat(str(current_date)[:10])
    except ValueError:
        return {}

    leads_by_day: dict[str, str] = {}
    recent_leads = history_data.get("recent_leads")
    if isinstance(recent_leads, dict):
        for raw_day, raw_id in recent_leads.items():
            d_str = str(raw_day).strip()[:10]
            try:
                age = (target_day - date.fromisoformat(d_str)).days
            except ValueError:
                continue
            if 1 <= age <= lookback_days and str(raw_id or "").strip():
                leads_by_day[d_str] = str(raw_id).strip()

    entries = history_data.get("entries")
    if isinstance(entries, dict):
        for raw_key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
            d_str = str(meta.get("market_date") or entry.get("date_toronto") or "").strip()[:10]
            if not d_str:
                m = _SNAPSHOT_KEY_RE.fullmatch(str(raw_key).strip())
                if m:
                    d_str = m.group(2)
                elif _ISO_DATE_RE.fullmatch(str(raw_key).strip()):
                    d_str = str(raw_key).strip()
            if not d_str:
                continue
            try:
                age = (target_day - date.fromisoformat(d_str)).days
            except ValueError:
                continue
            if not (1 <= age <= lookback_days):
                continue
            lead_raw = meta.get("lead_anime_id")
            if lead_raw is None and isinstance(meta.get("top5_ids"), list) and meta["top5_ids"]:
                lead_raw = meta["top5_ids"][0]
            if lead_raw is not None and str(lead_raw).strip():
                leads_by_day.setdefault(d_str, str(lead_raw).strip())
    return leads_by_day


def select_cover_lead(
    top_items: list[dict[str, Any]],
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
) -> tuple[dict[str, Any], bool]:
    """Soft 3-day IP dedup: avoid making the same anime cover protagonist 3 consecutive days."""
    if len(top_items) < 2:
        return top_items[0], False
    leads_by_day = extract_recent_cover_leads(history_data, current_date=current_date, lookback_days=2)
    try:
        target_day = date.fromisoformat(str(current_date)[:10])
    except ValueError:
        return top_items[0], False
    d1 = (target_day - timedelta(days=1)).isoformat()
    d2 = (target_day - timedelta(days=2)).isoformat()
    top_id = str(top_items[0]["id"])
    if leads_by_day.get(d1) == top_id and leads_by_day.get(d2) == top_id:
        for candidate in top_items[1:]:
            if str(candidate["id"]) != top_id:
                return candidate, True
    return top_items[0], False


def _finalize_payload(
    *,
    slot: str,
    market_date: str,
    source_mode: str,
    top_items: list[dict[str, Any]],
    total_valid_fetched: int,
    fetched_count: int,
    nsfw_filtered_count: int,
    malformed_errors: list[str],
    snapshot_ranks: dict[str, int],
    previous_snapshot_date: str | None,
    comparison_mode: str,
    is_weekly_launch: bool,
    history_key: str | None,
    history_keys_to_record: list[str],
    history_permanent: bool,
    slot_meta: dict[str, Any],
    presentation: dict[str, Any],
    featured_card1: dict[str, Any],
    featured_card2: dict[str, Any],
    history_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate final Top 5 items through the fail-closed quality gate and assemble JSON."""
    cleaned_top_items = [
        {k: v for k, v in item.items() if k != "related_anime_ids"}
        for item in top_items
    ]
    quality_gate = validate_quality_gate(
        cleaned_top_items,
        slot=slot,
        min_valid=MIN_VALID_ANIME,
        fetched_count=fetched_count,
        nsfw_filtered_count=nsfw_filtered_count,
        malformed_errors=malformed_errors,
        allow_demo=source_mode == "demo",
    )
    lead, soft_dedup_applied = select_cover_lead(cleaned_top_items, history_data, current_date=market_date)
    highest_rated = _select_highest_rated(cleaned_top_items)

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "slot": slot,
        "slot_name": SLOT_WEEKDAY_NAME[slot],
        "slot_badge": presentation["slot_badge"],
        "slot_eyebrow": presentation["slot_eyebrow"],
        "board_title": presentation["board_title"],
        "board_subtitle": presentation["board_subtitle"],
        "footer_tag": presentation["footer_tag"],
        "spotlight_pill": presentation["spotlight_pill"],
        "spotlight_sub": presentation["spotlight_sub"],
        "hero_badge_label": presentation["hero_badge_label"],
        "hero_badge_tone": presentation["hero_badge_tone"],
        "stat2_label": presentation["stat2_label"],
        "bar_label": presentation["bar_label"],
        "scene3_eyebrow": presentation["scene3_eyebrow"],
        "scene3_title": presentation["scene3_title"],
        "scene3_card1_tag": presentation["scene3_card1_tag"],
        "scene3_card2_tag": presentation["scene3_card2_tag"],
        "cta_main": presentation["cta_main"],
        "cta_sub": presentation["cta_sub"],
        "ticker_text": presentation["ticker_text"],
        "market_date": market_date,
        "previous_snapshot_date": previous_snapshot_date,
        "has_previous_snapshot": previous_snapshot_date is not None,
        "comparison_mode": comparison_mode,
        "is_weekly_launch": is_weekly_launch,
        "history_key": history_key,
        "history_keys_to_record": list(history_keys_to_record),
        "history_permanent": bool(history_permanent),
        "slot_meta": dict(slot_meta),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE_NAME,
        "source_mode": source_mode,
        "source_disclaimer": presentation["source_disclaimer"],
        "summary": {
            "anime_count": len(cleaned_top_items),
            "total_valid_fetched": total_valid_fetched,
            "nsfw_filtered_count": nsfw_filtered_count,
            "lead_anime_id": lead["id"],
            "cover_lead_soft_dedup": soft_dedup_applied,
            "biggest_mover_id": featured_card1["id"],
            "highest_rated_id": highest_rated["id"],
            "featured_card1_id": featured_card1["id"],
            "featured_card2_id": featured_card2["id"],
            "new_entries_count": sum(1 for a in cleaned_top_items if a["delta_direction"] == "new"),
        },
        "anime": cleaned_top_items,
        "snapshot_ranks": snapshot_ranks,
        "quality_gate": quality_gate,
    }


# ---------------------------------------------------------------------------
# 7 Daily Slot Builders (Pure & Offline-Testable)
# ---------------------------------------------------------------------------

def build_monday_payload(
    raw_media: list[dict[str, Any]],
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Mon (`mon`) — Weekly Top 5 Trending Airing compared against 7-day snapshot."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()

    valid_records, nsfw_count, malformed = _collect_valid_records(
        raw_media, require_positive_trending=True, allow_demo=source_mode == "demo"
    )
    ranked = sorted(
        valid_records,
        key=lambda item: (-int(item["trending"]), -int(item["popularity"])),
    )
    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="mon",
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    prev_date, prev_ranks = extract_weekly_ranks(history_data, current_date=market_date, slot="mon")
    snapshot_ranks = {str(item["id"]): r for r, item in enumerate(ranked[:TOP_MOVER_POOL], start=1)}

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        prev_rank, rank_delta, delta_label, delta_direction = compute_rank_delta(
            item["id"], rank, prev_ranks
        )
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "previous_rank": prev_rank,
                "rank_delta": rank_delta,
                "delta_label": delta_label,
                "delta_direction": delta_direction,
                "badge_label": delta_label,
                "badge_tone": delta_direction,
                "row_top_pill": f"★ {item['score_label']}",
                "stat2_value": item["trending_label"],
                "metric_bar_label": f"HEAT {item['trending_label']}",
                "metric_bar_value": int(item["trending"]),
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    mover = _select_biggest_mover(top_items)
    rated = _select_highest_rated(top_items)
    lead = top_items[0]
    hist_key = f"snapshot:mon:{market_date}"

    mover_tag = (
        "BIGGEST 7D CLIMBER"
        if mover["delta_direction"] == "up"
        else ("HOTTEST NEW ENTRY" if mover["delta_direction"] == "new" else "7-DAY RANK RADAR")
    )
    presentation = {
        "slot_badge": "MON · TRENDING",
        "slot_eyebrow": "MONDAY CHART · WEEKLY AIRING PULSE",
        "board_title": "Weekly Top 5 Trending Airing",
        "board_subtitle": "7-DAY RANK DELTA · ANILIST SCORE · LATEST EPISODE",
        "footer_tag": "MON · WEEKLY TRENDING",
        "spotlight_pill": "#1 TRENDING THIS WEEK",
        "spotlight_sub": "WEEKLY AIRING LEADER",
        "hero_badge_label": f"7D {lead['badge_label']}",
        "hero_badge_tone": lead["badge_tone"],
        "stat2_label": "TRENDING HEAT",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": "7-DAY RANK RADAR · VS LAST MONDAY",
        "scene3_title": "WHO SURGED THIS WEEK?",
        "scene3_card1_tag": mover_tag,
        "scene3_card2_tag": "HIGHEST RATED IN TOP 5",
        "cta_main": "WHICH AIRING ANIME IS YOUR #1?",
        "cta_sub": "Drop your pick in the comments · 7 unique AniList charts weekly!",
        "ticker_text": "★ WEEKLY TOP 5 TRENDING AIRING · MONDAY CHART · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": "Source: AniList GraphQL · 7-Day Trending Snapshot",
    }

    return _finalize_payload(
        slot="mon",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(ranked),
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks=snapshot_ranks,
        previous_snapshot_date=prev_date,
        comparison_mode="weekly_7d",
        is_weekly_launch=False,
        history_key=hist_key,
        history_keys_to_record=[hist_key],
        history_permanent=False,
        slot_meta={"chart_kind": "weekly_trending_airing", "comparison_window_days": 7},
        presentation=presentation,
        featured_card1=mover,
        featured_card2=rated,
        history_data=history_data,
    )


def build_tuesday_payload(
    raw_media: list[dict[str, Any]],
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Tue (`tue`) — Top 5 Highest Rated This Season (RELEASING, score > 70, 7-day diff)."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()

    valid_records, nsfw_count, malformed = _collect_valid_records(
        raw_media, require_positive_trending=False, allow_demo=source_mode == "demo"
    )
    qualified = [
        item for item in valid_records
        if item.get("average_score") is not None and int(item["average_score"]) > TUE_MIN_SCORE
    ]
    ranked = sorted(
        qualified,
        key=lambda item: (
            -int(item["average_score"]),
            -int(item["popularity"]),
            -int(item["trending"]),
        ),
    )
    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="tue",
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    prev_date, prev_ranks = extract_weekly_ranks(
        history_data, current_date=market_date, slot="tue", allow_legacy_date_keys=False
    )
    snapshot_ranks = {str(item["id"]): r for r, item in enumerate(ranked[:TOP_MOVER_POOL], start=1)}

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        prev_rank, rank_delta, delta_label, delta_direction = compute_rank_delta(
            item["id"], rank, prev_ranks
        )
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "previous_rank": prev_rank,
                "rank_delta": rank_delta,
                "delta_label": delta_label,
                "delta_direction": delta_direction,
                "badge_label": delta_label,
                "badge_tone": delta_direction,
                "row_top_pill": f"★ {item['score_label']}",
                "stat2_value": item["popularity_label"],
                "metric_bar_label": f"FANS {item['popularity_label']}",
                "metric_bar_value": max(1, int(item["popularity"])),
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    mover = _select_biggest_mover(top_items)
    popular = _select_most_popular(top_items)
    lead = top_items[0]
    hist_key = f"snapshot:tue:{market_date}"

    mover_tag = (
        "BIGGEST SCORE CLIMBER"
        if mover["delta_direction"] == "up"
        else ("NEW TOP-RATED ENTRY" if mover["delta_direction"] == "new" else "7-DAY SCORE RADAR")
    )
    presentation = {
        "slot_badge": "TUE · TOP RATED",
        "slot_eyebrow": "TUESDAY CHART · CRITICS & FANS SCOREBOARD",
        "board_title": "Top 5 Highest Rated This Season",
        "board_subtitle": "AIRING SCORE > 70 · 7-DAY RANK DELTA · ANILIST RATING",
        "footer_tag": "TUE · HIGHEST RATED",
        "spotlight_pill": "#1 RATED THIS SEASON",
        "spotlight_sub": "TOP COMMUNITY RATING",
        "hero_badge_label": f"7D {lead['badge_label']}",
        "hero_badge_tone": lead["badge_tone"],
        "stat2_label": "FANS TRACKING",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": "7-DAY RATING SHIFT · VS LAST TUESDAY",
        "scene3_title": "TOP SEASONAL STANDOUTS",
        "scene3_card1_tag": mover_tag,
        "scene3_card2_tag": "MOST TRACKED IN TOP 5",
        "cta_main": "DOES THE #1 SCORE DESERVE THE CROWN?",
        "cta_sub": "Vote in the comments · New AniList rankings every day!",
        "ticker_text": "★ TOP 5 HIGHEST RATED THIS SEASON · TUESDAY SCOREBOARD · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": "Source: AniList GraphQL · Weekly Score Snapshot (above 70)",
    }

    return _finalize_payload(
        slot="tue",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(ranked),
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks=snapshot_ranks,
        previous_snapshot_date=prev_date,
        comparison_mode="weekly_7d",
        is_weekly_launch=False,
        history_key=hist_key,
        history_keys_to_record=[hist_key],
        history_permanent=False,
        slot_meta={
            "chart_kind": "weekly_highest_rated_airing",
            "min_score": TUE_MIN_SCORE,
            "comparison_window_days": 7,
        },
        presentation=presentation,
        featured_card1=mover,
        featured_card2=popular,
        history_data=history_data,
    )


def build_wednesday_payload(
    high_score_media: list[dict[str, Any]],
    *,
    popular_media: list[dict[str, Any]] | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Wed (`wed`) — 5 Underrated Airing Gems (score > 74, excl. top 10 popular)."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()

    # Determine season top 10 most popular non-adult airing IDs to exclude.
    pop_source = popular_media if popular_media is not None else high_score_media
    pop_candidates: list[tuple[int, int]] = []
    seen_pop: set[int] = set()
    for media in pop_source or []:
        if not isinstance(media, dict):
            continue
        nsfw, _ = is_nsfw_media(media)
        if nsfw:
            continue
        aid = _parse_positive_int(media.get("id"))
        if aid is None or aid in seen_pop:
            continue
        seen_pop.add(aid)
        pop_candidates.append((_parse_non_negative_int(media.get("popularity")), aid))
    pop_candidates.sort(key=lambda item: (-item[0], item[1]))
    excluded_popular_ids = {aid for _pop, aid in pop_candidates[:WED_POPULAR_EXCLUDE_COUNT]}

    valid_records, nsfw_count, malformed = _collect_valid_records(
        high_score_media, require_positive_trending=False, allow_demo=source_mode == "demo"
    )
    excluded_popular_hit = 0
    gems: list[dict[str, Any]] = []
    for item in valid_records:
        if item.get("average_score") is None or int(item["average_score"]) <= WED_MIN_SCORE:
            continue
        if item["id"] in excluded_popular_ids:
            excluded_popular_hit += 1
            continue
        gems.append(item)

    # Highest rated first; among ties, lower popularity = more underrated dark horse.
    ranked = sorted(
        gems,
        key=lambda item: (
            -int(item["average_score"]),
            int(item["popularity"]),
            -int(item["trending"]),
            int(item["id"]),
        ),
    )
    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="wed",
            fetched_count=len(high_score_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        score_val = int(item["average_score"])
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "previous_rank": None,
                "rank_delta": None,
                "delta_label": "NEW",
                "delta_direction": "new",
                "badge_label": f"SCORE {score_val}",
                "badge_tone": "gem",
                "row_top_pill": f"{item['popularity_label']} FANS",
                "stat2_value": item["popularity_label"],
                "metric_bar_label": f"FANS {item['popularity_label']}",
                "metric_bar_value": score_val,
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    lead = top_items[0]
    most_hidden = min(
        top_items,
        key=lambda item: (int(item.get("popularity") or 0), -int(item["average_score"])),
    )
    highest_rated = _select_highest_rated(top_items)
    gem_keys = [f"wed:gem:{item['id']}" for item in top_items]

    presentation = {
        "slot_badge": "WED · HIDDEN GEMS",
        "slot_eyebrow": "WEDNESDAY DISCOVERY · SLEPT-ON AIRING SHOWS",
        "board_title": "5 Underrated Airing Gems",
        "board_subtitle": "SCORE 75+ · EXCLUDING TOP 10 POPULAR · AIRING NOW",
        "footer_tag": "WED · UNDERRATED GEMS",
        "spotlight_pill": "#1 UNDERRATED GEM",
        "spotlight_sub": "HIGH-SCORE DARK HORSE",
        "hero_badge_label": f"GEM · SCORE {lead['average_score']}",
        "hero_badge_tone": "gem",
        "stat2_label": "FANS TRACKING",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": "HIDDEN GEM RADAR · OUTSIDE TOP 10 POPULAR",
        "scene3_title": "SLEEPER HITS WORTH WATCHING",
        "scene3_card1_tag": "DEEPEST SLEEPER PICK",
        "scene3_card2_tag": "HIGHEST RATED GEM",
        "cta_main": "WHICH HIDDEN GEM ARE YOU WATCHING?",
        "cta_sub": "Share an underrated airing pick · Rankings every Wednesday!",
        "ticker_text": "★ 5 UNDERRATED AIRING GEMS · SCORE 75+ · OUTSIDE TOP 10 POPULAR · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": "Source: AniList GraphQL · Score above 74 · Currently Airing",
    }

    return _finalize_payload(
        slot="wed",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(ranked),
        fetched_count=len(high_score_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks={str(item["id"]): item["rank"] for item in top_items},
        previous_snapshot_date=None,
        comparison_mode="live_ranking",
        is_weekly_launch=False,
        history_key=gem_keys[0],
        history_keys_to_record=gem_keys,
        history_permanent=False,
        slot_meta={
            "chart_kind": "underrated_airing_gems",
            "min_score": WED_MIN_SCORE,
            "excluded_popular_count": len(excluded_popular_ids),
            "excluded_popular_hits": excluded_popular_hit,
        },
        presentation=presentation,
        featured_card1=most_hidden,
        featured_card2=highest_rated,
        history_data=history_data,
    )


def _parse_airing_schedule_candidates(
    schedule_items: list[dict[str, Any]],
    *,
    now_ts: int,
    allow_demo: bool = False,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Validate, NSFW-filter, and deduplicate AniList ``airingSchedules`` rows."""
    nsfw_count = 0
    malformed: list[str] = []
    by_anime_id: dict[int, dict[str, Any]] = {}

    for idx, row in enumerate(schedule_items or [], start=1):
        if not isinstance(row, dict):
            malformed.append(f"schedule#{idx}: non-object payload")
            continue
        media = row.get("media")
        if not isinstance(media, dict):
            malformed.append(f"schedule#{idx}: missing media object")
            continue
        nsfw, _ = is_nsfw_media(media)
        if nsfw:
            nsfw_count += 1
            continue
        episode_num = _parse_positive_int(row.get("episode"))
        airing_at = _parse_positive_int(row.get("airingAt"))
        if episode_num is None or airing_at is None:
            malformed.append(f"schedule#{idx}: missing episode or airingAt")
            continue
        try:
            record = parse_media_record(media, require_positive_trending=False, allow_demo=allow_demo)
        except (ValueError, KeyError, TypeError) as exc:
            malformed.append(str(exc))
            continue

        seconds_until = max(0, airing_at - now_ts)
        if seconds_until == 0 and isinstance(row.get("timeUntilAiring"), (int, float)):
            seconds_until = max(0, int(row["timeUntilAiring"]))
        hours_until, countdown_label = format_countdown_label(seconds_until)
        candidate = {
            **record,
            "next_episode": episode_num,
            "episode_label": f"EP {episode_num:02d} · {countdown_label}",
            "airing_at": airing_at,
            "seconds_until_airing": seconds_until,
            "hours_until_airing": hours_until,
            "countdown_label": countdown_label,
        }

        existing = by_anime_id.get(record["id"])
        if existing is None or airing_at < int(existing["airing_at"]):
            by_anime_id[record["id"]] = candidate

    return list(by_anime_id.values()), nsfw_count, malformed


def build_thursday_payload(
    schedule_items: list[dict[str, Any]],
    *,
    window_hours: int = 24,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Thu (`thu`) — Dropping in the Next 24 Hours (or 48h fallback) from airingSchedules."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()
    now_ts = int(current_dt.astimezone(timezone.utc).timestamp())

    candidates, nsfw_count, malformed = _parse_airing_schedule_candidates(
        schedule_items, now_ts=now_ts, allow_demo=source_mode == "demo"
    )
    ranked = sorted(
        candidates,
        key=lambda item: (
            -int(item["trending"]),
            -(item["average_score"] if item.get("average_score") is not None else -1),
            -int(item["popularity"]),
            int(item["airing_at"]),
            int(item["id"]),
        ),
    )
    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="thu",
            fetched_count=len(schedule_items or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        bar_val = int(item["trending"]) if int(item["trending"]) > 0 else max(1, int(item["popularity"]))
        bar_lbl = (
            f"HEAT {item['trending_label']}"
            if int(item["trending"]) > 0
            else f"FANS {item['popularity_label']}"
        )
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "previous_rank": None,
                "rank_delta": None,
                "delta_label": item["countdown_label"],
                "delta_direction": "new",
                "badge_label": item["countdown_label"],
                "badge_tone": "countdown",
                "row_top_pill": f"★ {item['score_label']}",
                "stat2_value": item["countdown_label"],
                "metric_bar_label": bar_lbl,
                "metric_bar_value": bar_val,
            }
        )

    lead = top_items[0]
    soonest = _select_soonest_airing(top_items)
    highest_rated = _select_highest_rated(top_items)
    hours_int = int(window_hours)
    fallback_used = hours_int > 24

    presentation = {
        "slot_badge": f"THU · NEXT {hours_int}H",
        "slot_eyebrow": f"THURSDAY DROP RADAR · AIRING IN NEXT {hours_int} HOURS",
        "board_title": f"Dropping in the Next {hours_int} Hours",
        "board_subtitle": f"UPCOMING NEW EPISODES · RANKED BY HEAT & SCORE · {hours_int}H WINDOW",
        "footer_tag": f"THU · NEXT {hours_int}H DROPS",
        "spotlight_pill": f"#1 DROP IN NEXT {hours_int}H",
        "spotlight_sub": "NEW EPISODE COUNTDOWN",
        "hero_badge_label": lead["countdown_label"],
        "hero_badge_tone": "countdown",
        "stat2_label": "AIRING IN",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": f"LIVE AIRING SCHEDULE · NEXT {hours_int} HOURS",
        "scene3_title": "DON'T MISS THESE DROPS",
        "scene3_card1_tag": "DROPPING SOONEST",
        "scene3_card2_tag": "HIGHEST RATED DROP",
        "cta_main": "WHICH NEW EPISODE ARE YOU HYPED FOR?",
        "cta_sub": "Set your reminders · Fresh airing countdowns every Thursday!",
        "ticker_text": f"★ DROPPING IN THE NEXT {hours_int} HOURS · LIVE AIRING COUNTDOWN · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": f"Source: AniList Airing Schedules · Next {hours_int}h Window",
    }

    return _finalize_payload(
        slot="thu",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(ranked),
        fetched_count=len(schedule_items or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks={},
        previous_snapshot_date=None,
        comparison_mode="airing_schedule",
        is_weekly_launch=False,
        history_key=None,
        history_keys_to_record=[],
        history_permanent=False,
        slot_meta={
            "chart_kind": "dropping_next_hours",
            "window_hours": hours_int,
            "fallback_48h_used": fallback_used,
        },
        presentation=presentation,
        featured_card1=soonest,
        featured_card2=highest_rated,
        history_data=history_data,
    )


def build_friday_payload(
    raw_media: list[dict[str, Any]],
    *,
    theme: dict[str, Any] | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Fri (`fri`) — Genre Spotlight Top 5 (permanent dedup across >= 52 combos)."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()
    active_theme = dict(theme) if theme is not None else select_next_genre_spotlight(history_data)

    valid_records, nsfw_count, malformed = _collect_valid_records(
        raw_media, require_positive_trending=False, exclude_music_format=True, allow_demo=source_mode == "demo"
    )
    sort_primary = (active_theme.get("sort") or ["SCORE_DESC"])[0]
    if sort_primary == "FAVOURITES_DESC":
        ranked = sorted(
            valid_records,
            key=lambda item: (
                -int(item["popularity"]),
                -(item["average_score"] if item.get("average_score") is not None else -1),
                int(item["id"]),
            ),
        )
    else:
        ranked = sorted(
            valid_records,
            key=lambda item: (
                -(item["average_score"] if item.get("average_score") is not None else -1),
                -int(item["popularity"]),
                int(item["id"]),
            ),
        )

    ranked, franchise_dedup_skipped = deduplicate_by_franchise(ranked, min_keep=TOP_N)

    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="fri",
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        score_val = item.get("average_score")
        badge_lbl = f"SCORE {score_val}" if score_val is not None else "TOP PICK"
        ep_lbl = format_classic_episode_label(
            item.get("season_year"), item.get("episodes"), item.get("format")
        )
        top_pill = str(item["season_year"]) if item.get("season_year") else f"{item['popularity_label']}"
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "episode_label": ep_lbl,
                "previous_rank": None,
                "rank_delta": None,
                "delta_label": badge_lbl,
                "delta_direction": "new",
                "badge_label": badge_lbl,
                "badge_tone": "score",
                "row_top_pill": top_pill,
                "stat2_value": item["popularity_label"],
                "metric_bar_label": f"FANS {item['popularity_label']}",
                "metric_bar_value": max(1, int(item["popularity"])),
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    lead = top_items[0]
    most_popular = _select_most_popular(top_items)
    highest_rated = _select_highest_rated(top_items)
    theme_label = str(active_theme["label"])
    theme_key = str(active_theme["key"])

    presentation = {
        "slot_badge": "FRI · GENRE SPOTLIGHT",
        "slot_eyebrow": f"FRIDAY GENRE SPOTLIGHT · {theme_label.upper()}",
        "board_title": f"{theme_label} Top 5",
        "board_subtitle": "GENRE SPOTLIGHT TOP 5 · ANILIST SCORE VAULT · NO REPEATS",
        "footer_tag": "FRI · GENRE SPOTLIGHT",
        "spotlight_pill": f"#1 {active_theme['genre'].upper()}",
        "spotlight_sub": f"{active_theme['era'].upper()} SPOTLIGHT",
        "hero_badge_label": lead["badge_label"],
        "hero_badge_tone": "score",
        "stat2_label": "FANS TRACKING",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": f"GENRE VAULT · {theme_label.upper()}",
        "scene3_title": "ESSENTIAL GENRE CLASSICS",
        "scene3_card1_tag": "MOST POPULAR PICK",
        "scene3_card2_tag": "HIGHEST RATED IN TOP 5",
        "cta_main": f"WHAT IS YOUR #1 {active_theme['genre'].upper()} ANIME?",
        "cta_sub": "Drop your all-time pick · New genre vault spotlight every Friday!",
        "ticker_text": f"★ GENRE SPOTLIGHT TOP 5 · {theme_label.upper()} · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": f"Source: AniList GraphQL · Genre Spotlight ({theme_label})",
    }

    return _finalize_payload(
        slot="fri",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(valid_records),
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks={},
        previous_snapshot_date=None,
        comparison_mode="permanent_pool",
        is_weekly_launch=False,
        history_key=theme_key,
        history_keys_to_record=[theme_key],
        history_permanent=True,
        slot_meta={
            "chart_kind": "genre_spotlight",
            "theme_key": theme_key,
            "theme_label": theme_label,
            "genre": active_theme["genre"],
            "era": active_theme["era"],
            "pool_size": len(GENRE_SPOTLIGHT_POOL),
            "franchise_dedup_skipped": franchise_dedup_skipped,
        },
        presentation=presentation,
        featured_card1=most_popular,
        featured_card2=highest_rated,
        history_data=history_data,
    )


def build_saturday_payload(
    raw_media: list[dict[str, Any]],
    *,
    theme: dict[str, Any] | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Sat (`sat`) — Studio & Year Classics Top 5 (permanent dedup across >= 52 themes)."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()
    active_theme = dict(theme) if theme is not None else select_next_studio_year_classic(history_data)

    valid_records, nsfw_count, malformed = _collect_valid_records(
        raw_media, require_positive_trending=False, exclude_music_format=True, allow_demo=source_mode == "demo"
    )
    ranked = sorted(
        valid_records,
        key=lambda item: (
            -(item["average_score"] if item.get("average_score") is not None else -1),
            -int(item["popularity"]),
            int(item["id"]),
        ),
    )
    ranked, franchise_dedup_skipped = deduplicate_by_franchise(ranked, min_keep=TOP_N)
    if len(ranked) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked,
            slot="sat",
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    is_studio = active_theme.get("kind") == "studio"
    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked[:TOP_N], start=1):
        score_val = item.get("average_score")
        badge_lbl = f"SCORE {score_val}" if score_val is not None else "CLASSIC"
        ep_lbl = format_classic_episode_label(
            item.get("season_year"), item.get("episodes"), item.get("format")
        )
        if is_studio and item.get("season_year"):
            top_pill = str(item["season_year"])
        else:
            top_pill = f"{item['popularity_label']} FANS"
        top_items.append(
            {
                **item,
                "rank": rank,
                "chart_rank": rank,
                "episode_label": ep_lbl,
                "previous_rank": None,
                "rank_delta": None,
                "delta_label": badge_lbl,
                "delta_direction": "new",
                "badge_label": badge_lbl,
                "badge_tone": "score",
                "row_top_pill": top_pill,
                "stat2_value": item["popularity_label"],
                "metric_bar_label": f"FANS {item['popularity_label']}",
                "metric_bar_value": max(1, int(item["popularity"])),
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    lead = top_items[0]
    most_popular = _select_most_popular(top_items)
    highest_rated = _select_highest_rated(top_items)
    theme_key = str(active_theme["key"])
    theme_label = str(active_theme["label"])
    board_title = str(active_theme["board_title"])

    if is_studio:
        studio_name = str(active_theme["studio_name"])
        eyebrow = f"SATURDAY STUDIO VAULT · {studio_name.upper()}"
        spotlight_pill = f"#1 {studio_name.upper()}"
        spotlight_sub = "STUDIO MASTERPIECE"
        cta_main = f"WHAT IS {studio_name.upper()}'S GREATEST ANIME?"
    else:
        yr = int(active_theme["year"])
        eyebrow = f"SATURDAY YEAR ARCHIVE · ANIME OF {yr}"
        spotlight_pill = f"#1 ANIME OF {yr}"
        spotlight_sub = f"{yr} CLASSIC CROWN"
        cta_main = f"WHICH {yr} ANIME STILL HOLDS UP BEST?"

    presentation = {
        "slot_badge": str(active_theme["slot_badge"]),
        "slot_eyebrow": eyebrow,
        "board_title": board_title,
        "board_subtitle": "STUDIO & YEAR CLASSICS TOP 5 · ANILIST SCORE ARCHIVE",
        "footer_tag": "SAT · CLASSICS VAULT",
        "spotlight_pill": spotlight_pill,
        "spotlight_sub": spotlight_sub,
        "hero_badge_label": lead["badge_label"],
        "hero_badge_tone": "score",
        "stat2_label": "FANS TRACKING",
        "bar_label": "COMMUNITY SCORE METER",
        "scene3_eyebrow": f"CLASSICS ARCHIVE · {theme_label.upper()}",
        "scene3_title": "TIMELESS ANIME HALL OF FAME",
        "scene3_card1_tag": "FAN FAVORITE CLASSIC",
        "scene3_card2_tag": "TOP RATED CLASSIC",
        "cta_main": cta_main,
        "cta_sub": "Debate the classics below · New studio or year every Saturday!",
        "ticker_text": f"★ {board_title.upper()} · STUDIO & YEAR CLASSICS · ANIME LORE ATLAS STUDIO · ",
        "source_disclaimer": f"Source: AniList GraphQL · Classics Vault ({theme_label})",
    }

    return _finalize_payload(
        slot="sat",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(valid_records),
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks={},
        previous_snapshot_date=None,
        comparison_mode="permanent_pool",
        is_weekly_launch=False,
        history_key=theme_key,
        history_keys_to_record=[theme_key],
        history_permanent=True,
        slot_meta={
            "chart_kind": "studio_year_classics",
            "theme_kind": active_theme["kind"],
            "theme_key": theme_key,
            "theme_label": theme_label,
            "studio_id": active_theme.get("studio_id"),
            "studio_name": active_theme.get("studio_name"),
            "year": active_theme.get("year"),
            "pool_size": len(STUDIO_YEAR_CLASSICS_POOL),
            "franchise_dedup_skipped": franchise_dedup_skipped,
        },
        presentation=presentation,
        featured_card1=most_popular,
        featured_card2=highest_rated,
        history_data=history_data,
    )


def build_sunday_payload(
    raw_media: list[dict[str, Any]],
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Sun (`sun`) — Biggest Rank Movers This Week (Top 25 vs 7d ago, or WEEKLY LAUNCH)."""
    current_dt = resolve_toronto_now(now)
    market_date = current_dt.date().isoformat()

    valid_records, nsfw_count, malformed = _collect_valid_records(
        raw_media, require_positive_trending=True, allow_demo=source_mode == "demo"
    )
    ranked_top25 = sorted(
        valid_records,
        key=lambda item: (-int(item["trending"]), -int(item["popularity"])),
    )[:TOP_MOVER_POOL]

    if len(ranked_top25) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked_top25,
            slot="sun",
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_count,
            malformed_errors=malformed,
            allow_demo=source_mode == "demo",
        )

    snapshot_ranks = {str(item["id"]): r for r, item in enumerate(ranked_top25, start=1)}
    prev_date, prev_ranks = extract_weekly_ranks(history_data, current_date=market_date, slot="sun")
    is_weekly_launch = prev_date is None or not prev_ranks

    if is_weekly_launch:
        selected: list[tuple[int, dict[str, Any], int | None, int | None, str, str]] = [
            (chart_rank, item, None, None, "NEW", "new")
            for chart_rank, item in enumerate(ranked_top25[:TOP_N], start=1)
        ]
    else:
        enriched_all: list[tuple[int, dict[str, Any], int | None, int | None, str, str]] = []
        for chart_rank, item in enumerate(ranked_top25, start=1):
            prev_rank, delta, delta_label, delta_dir = compute_rank_delta(
                item["id"], chart_rank, prev_ranks
            )
            enriched_all.append((chart_rank, item, prev_rank, delta, delta_label, delta_dir))

        climbers = [e for e in enriched_all if (e[3] or 0) > 0]
        climbers.sort(key=lambda e: (-int(e[3]), e[0]))
        new_entries = [e for e in enriched_all if e[5] == "new"]
        new_entries.sort(key=lambda e: e[0])
        others = [e for e in enriched_all if e not in climbers and e not in new_entries]
        others.sort(key=lambda e: (-(e[3] if e[3] is not None else -999), e[0]))
        selected = (climbers + new_entries + others)[:TOP_N]

    top_items: list[dict[str, Any]] = []
    for display_rank, (chart_rank, item, prev_rank, rank_delta, delta_label, delta_dir) in enumerate(
        selected, start=1
    ):
        if is_weekly_launch:
            ep_lbl = item["episode_label"]
            badge_lbl = "WEEKLY LAUNCH"
            badge_tone = "new"
        else:
            ep_lbl = f"NOW #{chart_rank:02d} · {item['episode_label']}"
            badge_lbl = delta_label
            badge_tone = delta_dir
        top_items.append(
            {
                **item,
                "rank": display_rank,
                "chart_rank": chart_rank,
                "episode_label": ep_lbl,
                "previous_rank": prev_rank,
                "rank_delta": rank_delta,
                "delta_label": delta_label,
                "delta_direction": delta_dir,
                "badge_label": badge_lbl,
                "badge_tone": badge_tone,
                "row_top_pill": f"★ {item['score_label']}",
                "stat2_value": item["trending_label"],
                "metric_bar_label": f"HEAT {item['trending_label']}",
                "metric_bar_value": int(item["trending"]),
                "airing_at": None,
                "hours_until_airing": None,
                "countdown_label": None,
            }
        )

    lead = top_items[0]
    highest_rated = _select_highest_rated(top_items)
    hist_key = f"snapshot:sun:{market_date}"

    if is_weekly_launch:
        presentation = {
            "slot_badge": "SUN · WEEKLY LAUNCH",
            "slot_eyebrow": "SUNDAY WEEKLY LAUNCH · TOP 25 BASELINE SNAPSHOT",
            "board_title": "Biggest Rank Movers This Week",
            "board_subtitle": "WEEKLY LAUNCH · SEASON TOP 5 AIRING BASELINE",
            "footer_tag": "SUN · WEEKLY LAUNCH",
            "spotlight_pill": "WEEKLY LAUNCH · #1",
            "spotlight_sub": "SEASON BASELINE LEADER",
            "hero_badge_label": "WEEKLY LAUNCH",
            "hero_badge_tone": "new",
            "stat2_label": "TRENDING HEAT",
            "bar_label": "COMMUNITY SCORE METER",
            "scene3_eyebrow": "WEEKLY LAUNCH · NEXT SUNDAY TRACKS 7D JUMPS",
            "scene3_title": "SEASON TOP 25 BASELINE SET",
            "scene3_card1_tag": "WEEKLY LAUNCH LEADER",
            "scene3_card2_tag": "HIGHEST RATED IN TOP 5",
            "cta_main": "WHO WILL SURGE BIGGEST NEXT WEEK?",
            "cta_sub": "Call your dark horse below · 7-day rank jumps start next Sunday!",
            "ticker_text": "★ BIGGEST RANK MOVERS THIS WEEK · WEEKLY LAUNCH · ANIME LORE ATLAS STUDIO · ",
            "source_disclaimer": "Source: AniList GraphQL · Weekly Launch Top 25 Baseline",
        }
    else:
        presentation = {
            "slot_badge": "SUN · BIGGEST MOVERS",
            "slot_eyebrow": "SUNDAY BREAKOUT CHART · TOP 25 7-DAY SURGERS",
            "board_title": "Biggest Rank Movers This Week",
            "board_subtitle": "TOP 25 AIRING · BIGGEST 7-DAY RANK JUMPS VS LAST SUNDAY",
            "footer_tag": "SUN · BIGGEST MOVERS",
            "spotlight_pill": "#1 BIGGEST MOVER",
            "spotlight_sub": f"NOW #{lead['chart_rank']:02d} IN TOP 25",
            "hero_badge_label": lead["badge_label"],
            "hero_badge_tone": lead["badge_tone"],
            "stat2_label": "TRENDING HEAT",
            "bar_label": "COMMUNITY SCORE METER",
            "scene3_eyebrow": "7-DAY BREAKOUT RADAR · TOP 25 AIRING",
            "scene3_title": "WEEK'S HOTTEST DARK HORSES",
            "scene3_card1_tag": "#1 WEEKLY BREAKOUT",
            "scene3_card2_tag": "HIGHEST RATED MOVER",
            "cta_main": "DID YOUR FAVORITE SURGE THIS WEEK?",
            "cta_sub": "Comment who climbs next · Weekly breakout recap every Sunday!",
            "ticker_text": "★ BIGGEST RANK MOVERS THIS WEEK · TOP 25 7-DAY SURGERS · ANIME LORE ATLAS STUDIO · ",
            "source_disclaimer": "Source: AniList GraphQL · Top 25 7-Day Movers",
        }

    return _finalize_payload(
        slot="sun",
        market_date=market_date,
        source_mode=source_mode,
        top_items=top_items,
        total_valid_fetched=len(ranked_top25),
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_count,
        malformed_errors=malformed,
        snapshot_ranks=snapshot_ranks,
        previous_snapshot_date=prev_date,
        comparison_mode="weekly_launch" if is_weekly_launch else "weekly_7d_movers",
        is_weekly_launch=is_weekly_launch,
        history_key=hist_key,
        history_keys_to_record=[hist_key],
        history_permanent=False,
        slot_meta={
            "chart_kind": "weekly_biggest_movers",
            "pool_size_tracked": len(ranked_top25),
            "is_weekly_launch": is_weekly_launch,
        },
        presentation=presentation,
        featured_card1=lead,
        featured_card2=highest_rated,
        history_data=history_data,
    )


def build_daily_payload(
    raw_media: list[dict[str, Any]],
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Backwards-compatible Monday trending chart builder."""
    return build_monday_payload(
        raw_media,
        history_data=history_data,
        now=now,
        source_mode=source_mode,
    )


# ---------------------------------------------------------------------------
# Live Slot Fetch Dispatcher
# ---------------------------------------------------------------------------

def fetch_slot_data(
    slot: str,
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch live AniList data for one resolved weekday slot and return validated payload."""
    slot_norm = resolve_slot(slot, now=now)
    current_dt = resolve_toronto_now(now)

    if slot_norm == "mon":
        raw = fetch_trending_media(per_page=ANILIST_PER_PAGE, timeout=timeout)
        return build_monday_payload(raw, history_data=history_data, now=current_dt, source_mode="live")

    if slot_norm == "tue":
        raw = fetch_scored_airing_media(
            min_score=TUE_MIN_SCORE, per_page=ANILIST_PER_PAGE, timeout=timeout
        )
        return build_tuesday_payload(raw, history_data=history_data, now=current_dt, source_mode="live")

    if slot_norm == "wed":
        popular_raw = fetch_popular_airing_media(per_page=15, timeout=timeout)
        high_score_raw = fetch_scored_airing_media(
            min_score=WED_MIN_SCORE, per_page=ANILIST_WED_PER_PAGE, timeout=timeout
        )
        return build_wednesday_payload(
            high_score_raw,
            popular_media=popular_raw,
            history_data=history_data,
            now=current_dt,
            source_mode="live",
        )

    if slot_norm == "thu":
        now_ts = int(current_dt.astimezone(timezone.utc).timestamp())
        schedules_24h = fetch_airing_schedules(
            start_ts=now_ts,
            end_ts=now_ts + 86400,
            per_page=ANILIST_AIRING_PER_PAGE,
            timeout=timeout,
        )
        valid_24h, _nsfw, _err = _parse_airing_schedule_candidates(schedules_24h, now_ts=now_ts)
        if len(valid_24h) >= MIN_VALID_ANIME:
            return build_thursday_payload(
                schedules_24h, window_hours=24, history_data=history_data, now=current_dt, source_mode="live"
            )
        schedules_48h = fetch_airing_schedules(
            start_ts=now_ts,
            end_ts=now_ts + 172800,
            per_page=ANILIST_AIRING_PER_PAGE,
            timeout=timeout,
        )
        return build_thursday_payload(
            schedules_48h, window_hours=48, history_data=history_data, now=current_dt, source_mode="live"
        )

    if slot_norm == "fri":
        skipped: set[str] = set()
        last_exc: Exception | None = None
        for _attempt in range(3):
            theme = select_next_genre_spotlight(history_data, skip_keys=skipped)
            raw = fetch_genre_spotlight_media(theme, per_page=ANILIST_CLASSICS_PER_PAGE, timeout=timeout)
            try:
                return build_friday_payload(
                    raw, theme=theme, history_data=history_data, now=current_dt, source_mode="live"
                )
            except RuntimeError as exc:
                last_exc = exc
                skipped.add(theme["key"])
        assert last_exc is not None
        raise last_exc

    if slot_norm == "sat":
        skipped_sat: set[str] = set()
        last_sat_exc: Exception | None = None
        for _attempt in range(3):
            theme = select_next_studio_year_classic(history_data, skip_keys=skipped_sat)
            if theme["kind"] == "studio":
                raw = fetch_studio_classics_media(
                    int(theme["studio_id"]), per_page=ANILIST_CLASSICS_PER_PAGE, timeout=timeout
                )
                # AniList caps Studio.media.nodes at 25 per page; for franchise-dense studios
                # (e.g. Ufotable), fetch page 2 on demand if page 1 has fewer than TOP_N unique IPs.
                if len(raw) >= ANILIST_PER_PAGE:
                    valid_p1, _, _ = _collect_valid_records(
                        raw, require_positive_trending=False, exclude_music_format=True, allow_demo=False
                    )
                    unique_p1, _ = deduplicate_by_franchise(valid_p1, min_keep=0)
                    if len(unique_p1) < TOP_N:
                        try:
                            raw = raw + fetch_studio_classics_media(
                                int(theme["studio_id"]),
                                per_page=ANILIST_CLASSICS_PER_PAGE,
                                page=2,
                                timeout=timeout,
                            )
                        except Exception:
                            pass
            else:
                raw = fetch_year_classics_media(
                    int(theme["year"]), per_page=ANILIST_CLASSICS_PER_PAGE, timeout=timeout
                )
            try:
                return build_saturday_payload(
                    raw, theme=theme, history_data=history_data, now=current_dt, source_mode="live"
                )
            except RuntimeError as exc:
                last_sat_exc = exc
                skipped_sat.add(theme["key"])
        assert last_sat_exc is not None
        raise last_sat_exc

    # slot_norm == "sun"
    raw = fetch_trending_media(per_page=ANILIST_SUN_PER_PAGE, timeout=timeout)
    return build_sunday_payload(raw, history_data=history_data, now=current_dt, source_mode="live")


# ---------------------------------------------------------------------------
# HistoryStore Integration (history/anime-atlas.json)
# ---------------------------------------------------------------------------

def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load persisted snapshots & dedup history from local file or shared HistoryStore."""
    if history_file is not None:
        if not history_file.is_file():
            return {
                "version": history_store.SCHEMA_VERSION,
                "channel": CHANNEL_SLUG,
                "updated_at": None,
                "entries": {},
            }
        raw = json.loads(history_file.read_text(encoding="utf-8"))
        normalized = history_store._normalize_history(raw, CHANNEL_SLUG)
        history_store.prune_entries(normalized, ttl_days=HISTORY_TTL_DAYS, now=now)
        return normalized

    active_store = store or history_store.HistoryStore(
        CHANNEL_SLUG,
        ttl_days=HISTORY_TTL_DAYS,
    )
    history = active_store.load(now=now, prune=True)
    # Project the separate snapshot file into the existing comparison format.
    # Legacy history entries remain readable until their normal expiry.
    recent_leads: dict[str, str] = {}
    for day, row in active_store.recent_snapshots(now=now).items():
        meta = dict(row["data"])
        lead_id = meta.get("lead_anime_id")
        if lead_id is None and isinstance(meta.get("top5"), list) and meta["top5"]:
            lead_id = meta["top5"][0].get("id")
        if lead_id is not None and str(lead_id).strip():
            recent_leads[str(day)[:10]] = str(lead_id).strip()
        slot = meta.get("slot")
        if slot not in {"mon", "tue", "sun"}:
            continue
        meta["ranks"] = meta.get("snapshot_ranks", {})
        history["entries"][f"snapshot:{slot}:{day}"] = {**row, "meta": meta}
    if recent_leads:
        history["recent_leads"] = recent_leads
    return history


def build_history_record_spec(
    payload: dict[str, Any],
) -> tuple[list[str], dict[str, Any], dict[str, dict[str, Any]], bool, str]:
    """Return ``(keys, base_meta, meta_by_id, permanent, commit_msg)`` for anime-atlas history."""
    slot = str(payload.get("slot") or "mon").strip().lower()
    market_date = str(payload["market_date"])
    top5 = list(payload["anime"])[:TOP_N]
    keys = [str(k).strip() for k in (payload.get("history_keys_to_record") or []) if str(k).strip()]
    permanent = slot in {"fri", "sat"}

    if not keys and slot in {"mon", "tue", "sun"}:
        keys = [f"snapshot:{slot}:{market_date}"]

    lead_anime_id = (payload.get("summary") or {}).get("lead_anime_id") or (top5[0]["id"] if top5 else None)
    base_meta: dict[str, Any] = {
        "slot": slot,
        "market_date": market_date,
        "board_title": payload.get("board_title"),
        "lead_anime_id": str(lead_anime_id) if lead_anime_id is not None else None,
        "top5_ids": [str(item["id"]) for item in top5],
        "top5_titles": {str(item["id"]): item["title"] for item in top5},
    }
    meta_by_id: dict[str, dict[str, Any]] = {}

    if slot in {"mon", "tue", "sun"}:
        base_meta["ranks"] = dict(payload.get("snapshot_ranks") or {})
        commit_msg = f"Record anime-atlas {slot} weekly snapshot for {market_date}"
    elif slot == "wed":
        for item in top5:
            meta_by_id[f"wed:gem:{item['id']}"] = {
                "anime_id": item["id"],
                "title": item["title"],
                "average_score": item.get("average_score"),
            }
        commit_msg = f"Record {len(keys)} anime-atlas Wed underrated gem(s) for {market_date}"
    elif keys:
        slot_meta = payload.get("slot_meta") or {}
        base_meta["theme_label"] = slot_meta.get("theme_label")
        base_meta["theme_key"] = keys[0]
        commit_msg = f"Record permanent anime-atlas {slot} theme {keys[0]} for {market_date}"
    else:
        commit_msg = f"No anime-atlas history entries for {slot} {market_date}"

    return keys, base_meta, meta_by_id, permanent, commit_msg


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/anime-atlas.json``."""
    top5 = list(payload.get("anime") or [])[:TOP_N]
    lead_anime_id = (payload.get("summary") or {}).get("lead_anime_id") or (top5[0].get("id") if top5 else None)
    return {
        "market_date": str(payload.get("market_date") or ""),
        "slot": payload.get("slot"),
        "board_title": payload.get("board_title"),
        "lead_anime_id": lead_anime_id,
        "top5": [
            {
                "id": item.get("id"),
                "rank": item.get("rank"),
                "title": item.get("title"),
                "average_score": item.get("average_score"),
                "trending": item.get("trending"),
                "popularity": item.get("popularity"),
                "delta_label": item.get("delta_label"),
            }
            for item in top5
        ],
        "snapshot_ranks": dict(payload.get("snapshot_ranks") or {}),
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    keys, base_meta, meta_by_id, permanent, commit_msg = build_history_record_spec(payload)
    keys = [key for key in keys if not key.startswith("snapshot:")]
    base_meta.pop("ranks", None)
    market_date = str(payload["market_date"])
    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel=CHANNEL_SLUG,
        item_ids=keys,
        meta=base_meta,
        meta_by_id=meta_by_id or None,
        permanent=permanent,
        ttl_days=HISTORY_TTL_DAYS,
        market_date=market_date,
        message=commit_msg,
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel=CHANNEL_SLUG,
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record anime-atlas snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def save_history_for_payload(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Persist weekly snapshot, Wed gem IDs, or Fri/Sat permanent theme key."""
    keys, base_meta, meta_by_id, permanent, commit_msg = build_history_record_spec(payload)
    if not keys:
        return None

    ref_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    timestamp = ref_utc.isoformat(timespec="seconds")
    day_str = history_store.toronto_date_str(ref_utc)

    if history_file is not None:
        existing = load_history(history_file=history_file, now=ref_utc)
        history_store.prune_entries(existing, ttl_days=HISTORY_TTL_DAYS, now=ref_utc)
        for key in keys:
            entry_meta = dict(base_meta)
            if key in meta_by_id:
                entry_meta.update(meta_by_id[key])
            entry: dict[str, Any] = {
                "recorded_at": timestamp,
                "date_toronto": day_str,
                "meta": entry_meta,
            }
            if permanent:
                entry["permanent"] = True
            existing["entries"][key] = entry
        existing["updated_at"] = timestamp
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return existing

    raise ValueError("Local history_file required. For publication use stage_pending_records and commit_after_upload.")


def save_history_snapshot(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Backwards-compatible alias for ``save_history_for_payload``."""
    return save_history_for_payload(
        payload, history_file=history_file, store=store, now=now
    )


# ---------------------------------------------------------------------------
# Offline Synthetic Demo Fixtures (All 7 Slots + Stylized SVG Poster Covers)
# ---------------------------------------------------------------------------

def _demo_poster_svg_data_uri(
    title: str,
    subtitle: str,
    primary: str,
    secondary: str,
    badge: str,
) -> str:
    """Create a crisp portrait 460x650 anime-styled SVG poster encoded as a data URI."""
    safe_title = html.escape(title.upper()[:22])
    safe_sub = html.escape(subtitle.upper()[:24])
    safe_badge = html.escape(badge.upper()[:10])
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="460" height="650" viewBox="0 0 460 650">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0b0820"/>
      <stop offset="48%" stop-color="{primary}"/>
      <stop offset="100%" stop-color="{secondary}"/>
    </linearGradient>
    <radialGradient id="glow" cx="50%" cy="36%" r="52%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.38"/>
      <stop offset="55%" stop-color="{primary}" stop-opacity="0.24"/>
      <stop offset="100%" stop-color="#090717" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="fade" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#070514" stop-opacity="0.05"/>
      <stop offset="65%" stop-color="#070514" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="#070514" stop-opacity="0.92"/>
    </linearGradient>
  </defs>
  <rect width="460" height="650" fill="url(#bg)"/>
  <circle cx="230" cy="235" r="195" fill="url(#glow)"/>
  <g stroke="#ffffff" stroke-opacity="0.22" fill="none" stroke-width="2">
    <circle cx="230" cy="245" r="142"/>
    <circle cx="230" cy="245" r="112" stroke-dasharray="10 8"/>
    <polygon points="230,96 348,298 112,298" stroke-opacity="0.32"/>
    <polygon points="230,392 348,192 112,192" stroke-opacity="0.18"/>
  </g>
  <g fill="#ffffff" fill-opacity="0.14">
    <polygon points="0,0 130,0 0,210"/>
    <polygon points="460,0 355,0 460,170"/>
  </g>
  <g fill="#ffffff" fill-opacity="0.82">
    <circle cx="76" cy="118" r="3"/><circle cx="384" cy="96" r="4"/>
    <circle cx="358" cy="364" r="3"/><circle cx="94" cy="390" r="2.5"/>
    <circle cx="230" cy="245" r="18" fill-opacity="0.9"/>
  </g>
  <rect width="460" height="650" fill="url(#fade)"/>
  <rect x="28" y="28" width="136" height="40" rx="10" fill="#090717" fill-opacity="0.72" stroke="#ffffff" stroke-opacity="0.35"/>
  <text x="96" y="55" text-anchor="middle" fill="#ffffff" font-family="DejaVu Sans, sans-serif" font-weight="700" font-size="20" letter-spacing="2">{safe_badge}</text>
  <text x="32" y="548" fill="#ffffff" font-family="DejaVu Sans, sans-serif" font-weight="800" font-size="30" letter-spacing="1">{safe_title}</text>
  <text x="32" y="592" fill="#e0e7ff" font-family="DejaVu Sans, sans-serif" font-weight="600" font-size="20" letter-spacing="3">{safe_sub}</text>
</svg>"""
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def _demo_nsfw_traps() -> list[dict[str, Any]]:
    return [
        {
            "id": 999001,
            "type": "ANIME",
            "isAdult": True,
            "title": {"english": "Blocked Adult OVA", "romaji": "Blocked Adult OVA"},
            "averageScore": 95,
            "trending": 9999,
            "popularity": 80000,
            "episodes": 4,
            "seasonYear": 2026,
            "format": "OVA",
            "nextAiringEpisode": {"episode": 3},
            "coverImage": {"large": "https://example.invalid/adult.jpg", "color": "#ff0055"},
            "genres": ["Drama", "Hentai"],
        },
        {
            "id": 999002,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Blocked Genre Entry", "romaji": "Blocked Genre Entry"},
            "averageScore": 92,
            "trending": 8888,
            "popularity": 50000,
            "episodes": 6,
            "seasonYear": 2026,
            "format": "OVA",
            "nextAiringEpisode": {"episode": 2},
            "coverImage": {"large": "https://example.invalid/hentai.jpg", "color": "#ff0055"},
            "genres": ["Hentai"],
        },
    ]


def demo_raw_media() -> list[dict[str, Any]]:
    """Deterministic offline AniList-shaped airing fixture (including NSFW traps)."""
    return [
        *_demo_nsfw_traps(),
        {
            "id": 176496,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "Solo Leveling Season 2: Arise from the Shadow",
                "romaji": "Ore dake Level Up na Ken Season 2",
            },
            "averageScore": 87,
            "trending": 1840,
            "popularity": 342000,
            "episodes": 13,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 8},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "Solo Leveling S2", "Shadow Monarch Arc", "#4f46e5", "#7c3aed", "ACTION"
                ),
                "color": "#6366f1",
            },
            "genres": ["Action", "Adventure", "Fantasy"],
        },
        {
            "id": 182255,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "Frieren: Beyond Journey's End Season 2",
                "romaji": "Sousou no Frieren 2nd Season",
            },
            "averageScore": 91,
            "trending": 1520,
            "popularity": 415000,
            "episodes": 24,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 15},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "Frieren S2", "Northern Plateau", "#0ea5e9", "#6d28d9", "FANTASY"
                ),
                "color": "#38bdf8",
            },
            "genres": ["Adventure", "Drama", "Fantasy"],
        },
        {
            "id": 171018,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "DAN DA DAN Season 2",
                "romaji": "Dandadan 2nd Season",
            },
            "averageScore": 86,
            "trending": 1310,
            "popularity": 289000,
            "episodes": 12,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 10},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "DAN DA DAN S2", "Turbo Occult Rush", "#ec4899", "#6d28d9", "SCI-FI"
                ),
                "color": "#ec4899",
            },
            "genres": ["Action", "Comedy", "Supernatural"],
        },
        {
            "id": 177709,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "SAKAMOTO DAYS",
                "romaji": "SAKAMOTO DAYS",
            },
            "averageScore": 82,
            "trending": 1140,
            "popularity": 212000,
            "episodes": 11,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 6},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "SAKAMOTO DAYS", "Storefront Hitman", "#f59e0b", "#7c3aed", "COMEDY"
                ),
                "color": "#f59e0b",
            },
            "genres": ["Action", "Comedy"],
        },
        {
            "id": 176301,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "The Apothecary Diaries Season 2",
                "romaji": "Kusuriya no Hitorigoto 2nd Season",
            },
            "averageScore": 88,
            "trending": 980,
            "popularity": 238000,
            "episodes": 24,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 7},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "Apothecary S2", "Imperial Mystery", "#10b981", "#4f46e5", "MYSTERY"
                ),
                "color": "#10b981",
            },
            "genres": ["Drama", "Mystery"],
        },
        {
            "id": 21,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "ONE PIECE",
                "romaji": "ONE PIECE",
            },
            "averageScore": 88,
            "trending": 870,
            "popularity": 590000,
            "episodes": None,
            "seasonYear": 1999,
            "format": "TV",
            "nextAiringEpisode": {"episode": 1134},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "ONE PIECE", "Egghead Finale", "#ef4444", "#4338ca", "SHONEN"
                ),
                "color": "#ef4444",
            },
            "genres": ["Action", "Adventure", "Fantasy"],
        },
        {
            "id": 180501,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "Orb: On the Movements of the Earth",
                "romaji": "Chi. Chikyuu no Undou ni Tsuite",
            },
            "averageScore": 86,
            "trending": 760,
            "popularity": 68000,
            "episodes": 25,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 19},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "Orb: Earth Motion", "Heliocentric Drama", "#6366f1", "#0f172a", "DRAMA"
                ),
                "color": "#818cf8",
            },
            "genres": ["Drama", "Mystery"],
        },
        {
            "id": 180502,
            "type": "ANIME",
            "isAdult": False,
            "title": {
                "english": "Medalist",
                "romaji": "Medalist",
            },
            "averageScore": 84,
            "trending": 640,
            "popularity": 42000,
            "episodes": 13,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 9},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "Medalist", "Silver Rink Dream", "#06b6d4", "#4f46e5", "SPORTS"
                ),
                "color": "#22d3ee",
            },
            "genres": ["Drama", "Sports"],
        },
    ]


def _demo_wednesday_media() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    popular = [
        {"id": 9000 + i, "isAdult": False, "popularity": 500_000 - i * 30_000, "genres": ["Action"]}
        for i in range(1, 11)
    ]
    gems = [
        *_demo_nsfw_traps(),
        # One entry from popular top-10 to confirm exclusion
        {
            "id": 9001,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Mega Popular Hit", "romaji": "Mega Popular Hit"},
            "averageScore": 91,
            "trending": 2200,
            "popularity": 500_000,
            "episodes": 24,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 12},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Mega Hit", "Top Popular", "#ef4444", "#4f46e5", "HIT"),
                "color": "#ef4444",
            },
            "genres": ["Action", "Fantasy"],
        },
        {
            "id": 21001,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Orb: On the Movements of the Earth", "romaji": "Chi."},
            "averageScore": 86,
            "trending": 420,
            "popularity": 48_000,
            "episodes": 25,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 18},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Orb: Movements", "Starlight Heresy", "#4f46e5", "#1e1b4b", "DRAMA"),
                "color": "#818cf8",
            },
            "genres": ["Drama", "Mystery"],
        },
        {
            "id": 21002,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Medalist", "romaji": "Medalist"},
            "averageScore": 84,
            "trending": 310,
            "popularity": 29_000,
            "episodes": 13,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 9},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Medalist", "Ice Rink Glory", "#0ea5e9", "#6d28d9", "SPORTS"),
                "color": "#38bdf8",
            },
            "genres": ["Drama", "Sports"],
        },
        {
            "id": 21003,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Zenshu", "romaji": "Zenshu"},
            "averageScore": 80,
            "trending": 265,
            "popularity": 34_000,
            "episodes": 12,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 8},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Zenshu", "Animator Isekai", "#ec4899", "#4f46e5", "FANTASY"),
                "color": "#f472b6",
            },
            "genres": ["Action", "Fantasy"],
        },
        {
            "id": 21004,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Ameku M.D.: Doctor Detective", "romaji": "Ameku Takao no Suiri Karte"},
            "averageScore": 78,
            "trending": 195,
            "popularity": 21_500,
            "episodes": 12,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 7},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Ameku M.D.", "Clinical Mystery", "#10b981", "#312e81", "MYSTERY"),
                "color": "#34d399",
            },
            "genres": ["Mystery", "Slice of Life"],
        },
        {
            "id": 21005,
            "type": "ANIME",
            "isAdult": False,
            "title": {"english": "Sorairo Utility", "romaji": "Sorairo Utility"},
            "averageScore": 77,
            "trending": 150,
            "popularity": 14_200,
            "episodes": 12,
            "seasonYear": 2026,
            "format": "TV",
            "nextAiringEpisode": {"episode": 10},
            "coverImage": {
                "large": _demo_poster_svg_data_uri("Sorairo Utility", "Skyline Fairway", "#f59e0b", "#4f46e5", "SOL"),
                "color": "#fbbf24",
            },
            "genres": ["Slice of Life", "Sports"],
        },
    ]
    return gems, popular


def _demo_thursday_schedules(now_dt: datetime) -> list[dict[str, Any]]:
    now_ts = int(now_dt.astimezone(timezone.utc).timestamp())
    base_media = [m for m in demo_raw_media() if not m.get("isAdult") and "Hentai" not in (m.get("genres") or [])]
    offsets_hours = [5, 9, 13, 18, 22, 23]
    rows: list[dict[str, Any]] = [
        {
            "id": 999001,
            "airingAt": now_ts + 2 * 3600,
            "timeUntilAiring": 2 * 3600,
            "episode": 4,
            "media": _demo_nsfw_traps()[0],
        }
    ]
    for idx, (media, hrs) in enumerate(zip(base_media, offsets_hours), start=1):
        ep = int((media.get("nextAiringEpisode") or {}).get("episode") or (idx + 3))
        rows.append(
            {
                "id": 50000 + idx,
                "airingAt": now_ts + hrs * 3600,
                "timeUntilAiring": hrs * 3600,
                "episode": ep,
                "media": media,
            }
        )
    return rows


def _demo_classics_media(slot: str) -> list[dict[str, Any]]:
    if slot == "fri":
        # Matches first Friday pool theme: Sci-Fi · 2010s
        specs = [
            (9253, "Steins;Gate", 89, 1_120_000, 24, 2011, "TV", ["Drama", "Sci-Fi", "Thriller"], "#0ea5e9"),
            (13601, "PSYCHO-PASS", 83, 620_000, 22, 2012, "TV", ["Action", "Sci-Fi"], "#6366f1"),
            (20623, "Parasyte -the maxim-", 82, 740_000, 24, 2014, "TV", ["Action", "Horror", "Sci-Fi"], "#10b981"),
            (97986, "Made in Abyss", 86, 540_000, 13, 2017, "TV", ["Adventure", "Fantasy", "Sci-Fi"], "#ec4899"),
            (101348, "Dr. STONE", 81, 590_000, 24, 2019, "TV", ["Adventure", "Sci-Fi"], "#f59e0b"),
        ]
    else:
        # Matches first Saturday pool theme: MAPPA Classics
        specs = [
            (113415, "JUJUTSU KAISEN Season 2", 88, 790_000, 23, 2023, "TV", ["Action", "Supernatural"], "#6366f1"),
            (110277, "Attack on Titan Final Season", 87, 860_000, 16, 2020, "TV", ["Action", "Drama"], "#ef4444"),
            (136430, "Vinland Saga Season 2", 88, 410_000, 24, 2023, "TV", ["Action", "Adventure", "Drama"], "#f59e0b"),
            (127230, "Chainsaw Man", 84, 710_000, 12, 2022, "TV", ["Action", "Fantasy"], "#ec4899"),
            (20661, "Terror in Resonance", 79, 430_000, 11, 2014, "TV", ["Mystery", "Psychological"], "#0ea5e9"),
        ]
    items: list[dict[str, Any]] = [*_demo_nsfw_traps()]
    for aid, title, score, pop, eps, yr, fmt, genres, color in specs:
        items.append(
            {
                "id": aid,
                "type": "ANIME",
                "isAdult": False,
                "title": {"english": title, "romaji": title},
                "averageScore": score,
                "trending": 0,  # Explicitly verify classic anime with trending=0 passes!
                "popularity": pop,
                "episodes": eps,
                "seasonYear": yr,
                "format": fmt,
                "nextAiringEpisode": None,
                "coverImage": {
                    "large": _demo_poster_svg_data_uri(
                        title, f"{yr} Classic", color, "#312e81", genres[0]
                    ),
                    "color": color,
                },
                "genres": genres,
            }
        )
    return items


def demo_previous_history(current_date: str, *, slot: str = "mon") -> dict[str, Any]:
    """Synthetic 7-day-old snapshot for offline demo runs."""
    prev_date = (date.fromisoformat(current_date) - timedelta(days=7)).isoformat()
    slot_norm = slot.strip().lower()
    if slot_norm == "tue":
        ranks = {
            "182255": 2,  # Frieren S2 #2 -> #1 (▲ +1)
            "176301": 1,  # Apothecary S2 #1 -> #2 (▼ -1)
            "21": 3,      # ONE PIECE #3 -> #3 (—)
            "176496": 6,  # Solo Leveling S2 #6 -> #4 (▲ +2)
            # 171018 absent -> NEW
        }
    elif slot_norm == "sun":
        ranks = {
            "176496": 7,   # #7 -> #1 (▲ +6)
            "182255": 5,   # #5 -> #2 (▲ +3)
            "171018": 11,  # #11 -> #3 (▲ +8)
            "177709": 10,  # #10 -> #4 (▲ +6)
            "176301": 14,  # #14 -> #5 (▲ +9)
            "21": 6,       # #6 -> #6 (—)
            "180501": 12,  # #12 -> #7 (▲ +5)
            "180502": 13,  # #13 -> #8 (▲ +5)
        }
    else:
        ranks = {
            "171018": 1,  # DAN DA DAN S2: #1 -> #3 (▼ -2)
            "182255": 2,  # Frieren S2: #2 -> #2 (—)
            "176496": 3,  # Solo Leveling S2: #3 -> #1 (▲ +2)
            "21": 4,      # ONE PIECE: #4 -> #6
            "176301": 8,  # Apothecary Diaries S2: #8 -> #5 (▲ +3)
            # 177709 (SAKAMOTO DAYS) absent -> NEW
        }
    key = f"snapshot:{slot_norm}:{prev_date}"
    return {
        "version": history_store.SCHEMA_VERSION,
        "channel": CHANNEL_SLUG,
        "updated_at": f"{prev_date}T23:55:00+00:00",
        "entries": {
            key: {
                "recorded_at": f"{prev_date}T23:55:00+00:00",
                "meta": {
                    "slot": slot_norm,
                    "market_date": prev_date,
                    "ranks": ranks,
                    "top5_ids": list(ranks.keys())[:5],
                },
            }
        },
    }


def demo_slot_payload(
    slot_arg: str = "auto",
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a complete validated offline demo payload for any of the 7 weekday slots."""
    current_dt = resolve_toronto_now(now)
    slot = resolve_slot(slot_arg, now=current_dt)
    market_date = current_dt.date().isoformat()

    if slot == "mon":
        return build_monday_payload(
            demo_raw_media(),
            history_data=demo_previous_history(market_date, slot="mon"),
            now=current_dt,
            source_mode="demo",
        )
    if slot == "tue":
        return build_tuesday_payload(
            demo_raw_media(),
            history_data=demo_previous_history(market_date, slot="tue"),
            now=current_dt,
            source_mode="demo",
        )
    if slot == "wed":
        gems, popular = _demo_wednesday_media()
        return build_wednesday_payload(
            gems,
            popular_media=popular,
            history_data=None,
            now=current_dt,
            source_mode="demo",
        )
    if slot == "thu":
        return build_thursday_payload(
            _demo_thursday_schedules(current_dt),
            window_hours=24,
            now=current_dt,
            source_mode="demo",
        )
    if slot == "fri":
        return build_friday_payload(
            _demo_classics_media("fri"),
            theme=GENRE_SPOTLIGHT_POOL[0],
            now=current_dt,
            source_mode="demo",
        )
    if slot == "sat":
        return build_saturday_payload(
            _demo_classics_media("sat"),
            theme=STUDIO_YEAR_CLASSICS_POOL[0],
            now=current_dt,
            source_mode="demo",
        )
    # slot == "sun"
    return build_sunday_payload(
        demo_raw_media(),
        history_data=demo_previous_history(market_date, slot="sun"),
        now=current_dt,
        source_mode="demo",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch daily rotating AniList Top 5 anime chart (Mon-Sun schedule)."
    )
    parser.add_argument(
        "--slot",
        default="auto",
        choices=("auto", *VALID_SLOTS),
        help="Weekday chart slot (default: auto via America/Toronto weekday).",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional YYYY-MM-DD override in America/Toronto for local testing.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write standardized latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use deterministic offline demo fixture for the resolved slot.",
    )
    parser.add_argument(
        "--history-file",
        default=None,
        help="Optional local JSON path instead of upload-state history/anime-atlas.json.",
    )
    parser.add_argument(
        "--no-save-history",
        action="store_true",
        help="Do not write snapshot/dedup state back to history storage.",
    )
    args = parser.parse_args(argv)

    if args.date:
        parsed_day = date.fromisoformat(args.date)
        now_local = datetime(parsed_day.year, parsed_day.month, parsed_day.day, 19, 0, tzinfo=CHANNEL_TZ)
    else:
        now_local = datetime.now(CHANNEL_TZ)

    slot = resolve_slot(args.slot, now=now_local)
    history_path = Path(args.history_file) if args.history_file else None

    if args.demo:
        payload = demo_slot_payload(slot, now=now_local)
        source_mode = "demo"
    else:
        history_data = (
            load_history(history_file=history_path, now=now_local)
            if slot != "thu"
            else None
        )
        payload = fetch_slot_data(slot, history_data=history_data, now=now_local)
        source_mode = "live"

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.demo and not args.no_save_history:
        stage_pending_records(payload, out_path.parent)

    print(
        f"Wrote {payload['board_title']} [slot={payload['slot']}] ({source_mode}) for "
        f"{payload['market_date']} to {out_path} "
        f"(prev_snapshot={payload['previous_snapshot_date'] or 'none'})"
    )
    for item in payload["anime"]:
        print(
            f"  #{item['rank']} {item['title']} | Score {item['score_label']} | "
            f"{item['episode_label']} | Badge {item['badge_label']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
