"""Fetch, filter, rank, and compare daily trending airing anime from AniList.

Single source of truth for the all-English ``anime-atlas`` channel
("Anime Lore Atlas Studio"):
- Queries AniList public GraphQL API (no API key required) for currently airing
  non-adult anime ordered by ``TRENDING_DESC`` (``perPage: 15``).
- Applies defense-in-depth NSFW filtering (``isAdult`` flag and adult genres).
- Compares today's rankings against the previous snapshot stored via
  ``shared/history_store.py`` at ``history/anime-atlas.json`` on the shared
  ``upload-state`` branch to compute 24h rank movement
  (``▲ +3`` / ``▼ -2`` / ``—`` / ``NEW``).
- Enforces fail-closed quality gates (>= 5 valid non-adult anime with complete
  title, positive trending score, and valid cover image URL) before persisting
  ``output/latest_data.json`` and updating ``history/anime-atlas.json``.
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

from shared import history_store, http_utils

CHANNEL_SLUG = "anime-atlas"
CHANNEL_NAME = "Anime Lore Atlas Studio"
BOARD_TITLE = "Today's Top 5 Trending Anime"
SOURCE_NAME = "AniList GraphQL API"
SOURCE_DISCLAIMER = "Source: AniList Live Trending · Daily 24h Snapshot"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
ANILIST_PER_PAGE = 15
MIN_VALID_ANIME = 5
TOP_N = 5
HISTORY_TTL_DAYS = 30

NSFW_GENRES: frozenset[str] = frozenset({"hentai", "erotica"})
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ANILIST_TRENDING_QUERY = """
query ($page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    media(type: ANIME, status: RELEASING, sort: [TRENDING_DESC], isAdult: false) {
      id
      isAdult
      title {
        english
        romaji
      }
      averageScore
      trending
      popularity
      episodes
      nextAiringEpisode {
        episode
      }
      coverImage {
        large
        color
      }
      genres
    }
  }
}
""".strip()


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


def validate_cover_url(raw: Any) -> str:
    """Validate that a cover image URL is a non-empty HTTP(S) or image data URI."""
    url = _clean_text(raw)
    if not url:
        raise ValueError("Missing coverImage.large URL")
    lower = url.lower()
    if lower.startswith(("https://", "http://", "data:image/")):
        return url
    raise ValueError(f"Unsupported coverImage.large URL scheme: {url!r}")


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
# AniList GraphQL fetch & record normalization
# ---------------------------------------------------------------------------

def fetch_trending_media(
    *,
    per_page: int = ANILIST_PER_PAGE,
    page: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query AniList public GraphQL API for trending currently-airing anime."""
    payload = http_utils.post_json(
        ANILIST_GRAPHQL_URL,
        json_body={
            "query": ANILIST_TRENDING_QUERY,
            "variables": {"page": int(page), "perPage": int(per_page)},
        },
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
    page_obj = data_obj.get("Page") if isinstance(data_obj, dict) else None
    media_list = page_obj.get("media") if isinstance(page_obj, dict) else None
    if not isinstance(media_list, list):
        raise ValueError("AniList GraphQL response missing data.Page.media list")
    return media_list


def parse_media_record(media: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one AniList media object."""
    if not isinstance(media, dict):
        raise ValueError(f"Expected media object, got {type(media).__name__}")

    anime_id = _parse_positive_int(media.get("id"))
    if anime_id is None:
        raise ValueError(f"Invalid or missing anime id: {media.get('id')!r}")

    display_title, english_title, romaji_title = pick_english_title(media.get("title"))
    if not display_title:
        raise ValueError(f"Anime {anime_id} is missing both English and Romaji titles")

    trending = _parse_finite_positive_number(media.get("trending"))
    if trending is None:
        raise ValueError(f"Anime {anime_id} ({display_title}) has invalid trending value: {media.get('trending')!r}")

    cover_obj = media.get("coverImage")
    if not isinstance(cover_obj, dict):
        raise ValueError(f"Anime {anime_id} ({display_title}) is missing coverImage object")
    cover_url = validate_cover_url(cover_obj.get("large"))
    accent_color = normalize_hex_color(cover_obj.get("color"))

    popularity = _parse_non_negative_int(media.get("popularity"))
    score, score_label = format_score(media.get("averageScore"))
    latest_ep, next_ep, total_eps, episode_label = format_episode_info(
        media.get("nextAiringEpisode"),
        media.get("episodes"),
    )

    genres: list[str] = []
    if isinstance(media.get("genres"), list):
        for raw_g in media["genres"]:
            cleaned_g = _clean_text(raw_g)
            if cleaned_g and cleaned_g not in genres:
                genres.append(cleaned_g)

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
        "next_episode": next_ep,
        "latest_episode": latest_ep,
        "episode_label": episode_label,
        "cover_image_url": cover_url,
        "accent_color": accent_color,
        "genres": genres[:3],
        "genre_label": " · ".join(genres[:2]) if genres else "Anime",
    }


# ---------------------------------------------------------------------------
# History snapshot lookup & 24h rank delta calculation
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


def extract_previous_ranks(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
) -> tuple[str | None, dict[str, int]]:
    """Find the most recent snapshot strictly before ``current_date`` in HistoryStore data."""
    if not isinstance(history_data, dict):
        return None, {}
    entries = history_data.get("entries")
    if not isinstance(entries, dict) or not entries:
        return None, {}

    target_day = date.fromisoformat(current_date)
    candidates: list[tuple[date, str, dict[str, int]]] = []
    for raw_key, entry in entries.items():
        key = str(raw_key).strip()
        if not _ISO_DATE_RE.fullmatch(key):
            continue
        try:
            entry_day = date.fromisoformat(key)
        except ValueError:
            continue
        if entry_day >= target_day:
            continue
        ranks = _extract_ranks_from_entry(entry)
        if ranks:
            candidates.append((entry_day, key, ranks))

    if not candidates:
        return None, {}

    candidates.sort(key=lambda item: item[0], reverse=True)
    _day, prev_date, prev_ranks = candidates[0]
    return prev_date, prev_ranks


def compute_rank_delta(
    anime_id: int | str,
    current_rank: int,
    previous_ranks: dict[str, int] | None,
) -> tuple[int | None, int | None, str, str]:
    """Compute 24h rank movement: ``(prev_rank, delta, label, direction)``.

    Labels follow channel contract:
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
# Fail-closed quality gate & payload assembly
# ---------------------------------------------------------------------------

def validate_quality_gate(
    items: list[dict[str, Any]],
    *,
    min_valid: int = MIN_VALID_ANIME,
    fetched_count: int = 0,
    nsfw_filtered_count: int = 0,
    malformed_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed validation requiring >= 5 valid non-adult anime with complete data."""
    errors = list(malformed_errors or [])
    if len(items) < min_valid:
        detail = f"; malformed={errors[:3]}" if errors else ""
        raise RuntimeError(
            f"Quality gate failed: Only {len(items)} valid non-adult anime available "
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
            raise RuntimeError(f"Quality gate failed: item #{idx} has invalid or duplicate id {item.get('id')!r}")
        seen_ids.add(anime_id)

        if not _clean_text(item.get("title")):
            raise RuntimeError(f"Quality gate failed: item #{idx} has empty title")

        trending = _parse_finite_positive_number(item.get("trending"))
        if trending is None:
            raise RuntimeError(f"Quality gate failed: item #{idx} has invalid trending score")

        try:
            validate_cover_url(item.get("cover_image_url"))
        except ValueError as exc:
            raise RuntimeError(f"Quality gate failed: item #{idx} cover image invalid: {exc}") from exc

        if item.get("delta_direction") not in {"up", "down", "flat", "new"} or not _clean_text(
            item.get("delta_label")
        ):
            raise RuntimeError(f"Quality gate failed: item #{idx} missing valid 24h rank delta")

    return {
        "status": "pass",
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
            -int(item["rank"]),
        ),
    )


def build_daily_payload(
    raw_media: list[dict[str, Any]],
    *,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Filter, rank, compute 24h deltas, enforce fail-closed gate, and build daily JSON."""
    current_dt = (
        datetime.now(CHANNEL_TZ)
        if now is None
        else (now.replace(tzinfo=CHANNEL_TZ) if now.tzinfo is None else now.astimezone(CHANNEL_TZ))
    )
    market_date = current_dt.date().isoformat()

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
        try:
            record = parse_media_record(media)
        except (ValueError, KeyError, TypeError) as exc:
            malformed_errors.append(str(exc))
            continue
        if record["id"] in seen_ids:
            continue
        seen_ids.add(record["id"])
        valid_records.append(record)

    # Stable sort matching AniList TRENDING_DESC with popularity tie-break.
    ranked_records = sorted(
        valid_records,
        key=lambda item: (-int(item["trending"]), -int(item["popularity"])),
    )

    if len(ranked_records) < MIN_VALID_ANIME:
        validate_quality_gate(
            ranked_records,
            min_valid=MIN_VALID_ANIME,
            fetched_count=len(raw_media or []),
            nsfw_filtered_count=nsfw_filtered_count,
            malformed_errors=malformed_errors,
        )

    prev_date, prev_ranks = extract_previous_ranks(history_data, current_date=market_date)
    snapshot_ranks: dict[str, int] = {
        str(item["id"]): rank for rank, item in enumerate(ranked_records, start=1)
    }

    top_items: list[dict[str, Any]] = []
    for rank, item in enumerate(ranked_records[:TOP_N], start=1):
        prev_rank, rank_delta, delta_label, delta_direction = compute_rank_delta(
            item["id"], rank, prev_ranks
        )
        enriched = {
            **item,
            "rank": rank,
            "previous_rank": prev_rank,
            "rank_delta": rank_delta,
            "delta_label": delta_label,
            "delta_direction": delta_direction,
        }
        top_items.append(enriched)

    quality_gate = validate_quality_gate(
        top_items,
        min_valid=MIN_VALID_ANIME,
        fetched_count=len(raw_media or []),
        nsfw_filtered_count=nsfw_filtered_count,
        malformed_errors=malformed_errors,
    )

    lead = top_items[0]
    biggest_mover = _select_biggest_mover(top_items)
    highest_rated = _select_highest_rated(top_items)

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "board_title": BOARD_TITLE,
        "market_date": market_date,
        "previous_snapshot_date": prev_date,
        "has_previous_snapshot": prev_date is not None,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE_NAME,
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "summary": {
            "anime_count": len(top_items),
            "total_valid_fetched": len(ranked_records),
            "nsfw_filtered_count": nsfw_filtered_count,
            "lead_anime_id": lead["id"],
            "biggest_mover_id": biggest_mover["id"],
            "highest_rated_id": highest_rated["id"],
            "new_entries_count": sum(1 for a in top_items if a["delta_direction"] == "new"),
        },
        "anime": top_items,
        "snapshot_ranks": snapshot_ranks,
        "quality_gate": quality_gate,
    }


# ---------------------------------------------------------------------------
# HistoryStore integration (history/anime-atlas.json)
# ---------------------------------------------------------------------------

def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load persisted daily ranking snapshots from local file or shared HistoryStore."""
    if history_file is not None:
        if not history_file.is_file():
            return {
                "version": history_store.SCHEMA_VERSION,
                "channel": CHANNEL_SLUG,
                "updated_at": None,
                "entries": {},
            }
        raw = json.loads(history_file.read_text(encoding="utf-8"))
        return history_store._normalize_history(raw, CHANNEL_SLUG)

    active_store = store or history_store.HistoryStore(
        CHANNEL_SLUG,
        ttl_days=HISTORY_TTL_DAYS,
    )
    return active_store.load(now=now, prune=True)


def save_history_snapshot(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist today's ranking snapshot into ``history/anime-atlas.json`` for tomorrow's diff."""
    market_date = str(payload["market_date"])
    top5 = payload["anime"]
    snapshot_meta = {
        "market_date": market_date,
        "ranks": dict(payload["snapshot_ranks"]),
        "top5_ids": [str(item["id"]) for item in top5],
        "top5_titles": {str(item["id"]): item["title"] for item in top5},
    }
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")

    if history_file is not None:
        existing = load_history(history_file=history_file, now=now)
        history_store.prune_entries(existing, ttl_days=HISTORY_TTL_DAYS, now=now)
        existing["entries"][market_date] = {
            "recorded_at": timestamp,
            "meta": snapshot_meta,
        }
        existing["updated_at"] = timestamp
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return existing

    active_store = store or history_store.HistoryStore(
        CHANNEL_SLUG,
        ttl_days=HISTORY_TTL_DAYS,
    )
    return active_store.record(
        market_date,
        meta=snapshot_meta,
        message=f"Record anime-atlas trending snapshot for {market_date}",
        now=now,
    )


# ---------------------------------------------------------------------------
# Offline synthetic demo fixture (includes stylized SVG anime poster covers)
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


def demo_raw_media() -> list[dict[str, Any]]:
    """Deterministic offline AniList-shaped fixture (including NSFW traps to verify filtering)."""
    return [
        # NSFW trap 1: isAdult=True must always be filtered out despite massive trending score.
        {
            "id": 999001,
            "isAdult": True,
            "title": {"english": "Blocked Adult OVA", "romaji": "Blocked Adult OVA"},
            "averageScore": 72,
            "trending": 9999,
            "popularity": 80000,
            "episodes": 4,
            "nextAiringEpisode": {"episode": 3},
            "coverImage": {"large": "https://example.invalid/adult.jpg", "color": "#ff0055"},
            "genres": ["Drama", "Hentai"],
        },
        # NSFW trap 2: Hentai genre with missing isAdult flag must still be filtered out.
        {
            "id": 999002,
            "isAdult": False,
            "title": {"english": "Blocked Genre Entry", "romaji": "Blocked Genre Entry"},
            "averageScore": 65,
            "trending": 8888,
            "popularity": 50000,
            "episodes": 6,
            "nextAiringEpisode": {"episode": 2},
            "coverImage": {"large": "https://example.invalid/hentai.jpg", "color": "#ff0055"},
            "genres": ["Hentai"],
        },
        {
            "id": 176496,
            "isAdult": False,
            "title": {
                "english": "Solo Leveling Season 2: Arise from the Shadow",
                "romaji": "Ore dake Level Up na Ken Season 2",
            },
            "averageScore": 87,
            "trending": 1840,
            "popularity": 342000,
            "episodes": 13,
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
            "isAdult": False,
            "title": {
                "english": "Frieren: Beyond Journey's End Season 2",
                "romaji": "Sousou no Frieren 2nd Season",
            },
            "averageScore": 91,
            "trending": 1520,
            "popularity": 415000,
            "episodes": 24,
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
            "isAdult": False,
            "title": {
                "english": "DAN DA DAN Season 2",
                "romaji": "Dandadan 2nd Season",
            },
            "averageScore": 86,
            "trending": 1310,
            "popularity": 289000,
            "episodes": 12,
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
            "isAdult": False,
            "title": {
                "english": "SAKAMOTO DAYS",
                "romaji": "SAKAMOTO DAYS",
            },
            "averageScore": 82,
            "trending": 1140,
            "popularity": 212000,
            "episodes": 11,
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
            "isAdult": False,
            "title": {
                "english": "The Apothecary Diaries Season 2",
                "romaji": "Kusuriya no Hitorigoto 2nd Season",
            },
            "averageScore": 88,
            "trending": 980,
            "popularity": 238000,
            "episodes": 24,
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
            "isAdult": False,
            "title": {
                "english": "ONE PIECE",
                "romaji": "ONE PIECE",
            },
            "averageScore": 88,
            "trending": 870,
            "popularity": 590000,
            "episodes": None,
            "nextAiringEpisode": {"episode": 1134},
            "coverImage": {
                "large": _demo_poster_svg_data_uri(
                    "ONE PIECE", "Egghead Finale", "#ef4444", "#4338ca", "SHONEN"
                ),
                "color": "#ef4444",
            },
            "genres": ["Action", "Adventure", "Fantasy"],
        },
    ]


def demo_previous_history(current_date: str) -> dict[str, Any]:
    """Synthetic yesterday snapshot producing ▲ +2, —, ▼ -2, NEW, and ▲ +3 in demo Top 5."""
    prev_date = (date.fromisoformat(current_date) - timedelta(days=1)).isoformat()
    return {
        "version": history_store.SCHEMA_VERSION,
        "channel": CHANNEL_SLUG,
        "updated_at": f"{prev_date}T23:55:00+00:00",
        "entries": {
            prev_date: {
                "recorded_at": f"{prev_date}T23:55:00+00:00",
                "meta": {
                    "market_date": prev_date,
                    "ranks": {
                        "171018": 1,  # DAN DA DAN S2: #1 -> #3 (▼ -2)
                        "182255": 2,  # Frieren S2: #2 -> #2 (—)
                        "176496": 3,  # Solo Leveling S2: #3 -> #1 (▲ +2)
                        "21": 4,      # ONE PIECE: #4 -> #6
                        "176301": 8,  # Apothecary Diaries S2: #8 -> #5 (▲ +3)
                        # 177709 (SAKAMOTO DAYS) absent -> NEW
                    },
                    "top5_ids": ["171018", "182255", "176496", "21", "176301"],
                },
            }
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch AniList Top 5 Trending Airing Anime with 24h rank deltas."
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write standardized latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use deterministic offline demo fixture and synthetic yesterday history.",
    )
    parser.add_argument(
        "--history-file",
        default=None,
        help="Optional local JSON path instead of upload-state history/anime-atlas.json.",
    )
    parser.add_argument(
        "--no-save-history",
        action="store_true",
        help="Do not write today's snapshot back to history storage.",
    )
    args = parser.parse_args(argv)

    now_local = datetime.now(CHANNEL_TZ)
    market_date = now_local.date().isoformat()
    history_path = Path(args.history_file) if args.history_file else None

    if args.demo:
        raw_media = demo_raw_media()
        history_data = demo_previous_history(market_date)
        source_mode = "demo"
    else:
        raw_media = fetch_trending_media()
        history_data = load_history(history_file=history_path, now=now_local)
        source_mode = "live"

    payload = build_daily_payload(
        raw_media,
        history_data=history_data,
        now=now_local,
        source_mode=source_mode,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.demo and not args.no_save_history:
        save_history_snapshot(payload, history_file=history_path, now=now_local)

    print(
        f"Wrote Top {len(payload['anime'])} trending anime ({source_mode}) for "
        f"{payload['market_date']} to {out_path} "
        f"(prev_snapshot={payload['previous_snapshot_date'] or 'none'})"
    )
    for item in payload["anime"]:
        print(
            f"  #{item['rank']} {item['title']} | Score {item['score_label']} | "
            f"{item['episode_label']} | 24h {item['delta_label']} | Trend {item['trending']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
