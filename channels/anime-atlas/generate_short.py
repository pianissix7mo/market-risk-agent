"""Render the 16-second all-English 9:16 YouTube Short for anime-atlas ("Anime Lore Atlas Studio").

Consumes standardized JSON produced by ``fetch_data.py`` across all 7 rotating
weekday chart slots (Mon-Sun), prefetches and validates HD anime cover
thumbnails (passing offline data URIs straight through), renders still cards
and 480 JPEG frames (30 fps x 16 s) via Playwright + ``templates/short.html``,
verifies Shorts safe-area/overlap/image invariants, encodes a BT.709 faststart
MP4 with ``shared/video_utils.py``, and writes slot-aware all-English YouTube
metadata (``title_description.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import date
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse

from PIL import Image
from playwright.async_api import Page, async_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import audio_pool, cover_fetch, history_store, http_utils, video_utils, youtube_metadata

CHANNEL_DIR = Path(__file__).resolve().parent
TEMPLATE = CHANNEL_DIR / "templates" / "short.html"

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (3.5, 8.5, 4.0)
DURATION_SECONDS = 16
CARD_NAMES = ("01_spotlight.png", "02_top5_board.png", "03_movers_cta.png")
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
MIN_ANIME_COUNT = 5
COVER_MAX_SIZE = (480, 680)
COVER_JPEG_QUALITY = 82

NSFW_GENRES: frozenset[str] = frozenset({"hentai", "erotica"})
VALID_BADGE_TONES: frozenset[str] = frozenset({"up", "down", "flat", "new", "countdown", "score", "gem"})
TRENDING_REQUIRED_SLOTS: frozenset[str] = frozenset({"mon", "sun"})

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "anime_atlas_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Anime Lore Atlas"

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


def date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return day.strftime("%b %d, %Y").upper()


def short_date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.strftime('%b')} {day.day}"


def resolve_music_file(
    preferred: Path | None = None,
    fallback: Path = FALLBACK_MUSIC_FILE,
    *,
    last_track: str | Path | None = None,
) -> Path:
    """Pick BGM from shared audio_pool by default; preserve explicit preferred/fallback overrides."""
    if preferred is not None:
        if preferred.exists():
            return video_utils.ensure_music(preferred)
        print(
            f"WARNING: Preferred audio {preferred} not found; falling back to {fallback}.",
            file=sys.stderr,
            flush=True,
        )
        return video_utils.ensure_music(fallback)
    return video_utils.ensure_music(
        audio_pool.pick_track(fallback=fallback, last_track=last_track)
    )


def validate_input_data(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise ValueError("Input JSON root must be an object")
    market_date = str(data.get("market_date") or "").strip()
    if not market_date:
        raise ValueError("Input JSON is missing market_date")
    date.fromisoformat(market_date)

    slot = str(data.get("slot") or "mon").strip().lower()
    anime_list = data.get("anime")
    if not isinstance(anime_list, list) or len(anime_list) < MIN_ANIME_COUNT:
        raise ValueError(
            f"Input JSON must contain at least {MIN_ANIME_COUNT} validated anime; "
            f"got {len(anime_list) if isinstance(anime_list, list) else type(anime_list).__name__}"
        )

    for idx, item in enumerate(anime_list[:5], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Anime #{idx} must be an object")
        if item.get("is_adult") is True:
            raise ValueError(f"Anime #{idx} is flagged as adult content")
        genres_lower = {str(g or "").strip().lower() for g in (item.get("genres") or [])}
        if genres_lower & NSFW_GENRES:
            raise ValueError(f"Anime #{idx} contains NSFW genre")

        for field in (
            "title",
            "score_label",
            "episode_label",
            "delta_label",
            "delta_direction",
            "cover_image_url",
        ):
            if not str(item.get(field) or "").strip():
                raise ValueError(f"Anime #{idx} is missing required display field: {field}")
        if item.get("delta_direction") not in {"up", "down", "flat", "new"}:
            raise ValueError(f"Anime #{idx} has invalid delta_direction: {item.get('delta_direction')!r}")

        badge_tone = item.get("badge_tone")
        if badge_tone is not None and str(badge_tone).strip() not in VALID_BADGE_TONES:
            raise ValueError(f"Anime #{idx} has invalid badge_tone: {badge_tone!r}")

        trending = item.get("trending")
        if slot in TRENDING_REQUIRED_SLOTS:
            if trending is None or float(trending) <= 0:
                raise ValueError(f"Anime #{idx} has invalid trending score: {trending!r}")
        else:
            if trending is not None and float(trending) < 0:
                raise ValueError(f"Anime #{idx} has negative trending score: {trending!r}")


def _save_resized_bitmap(img: Image.Image, dest: Path) -> Path:
    img.thumbnail(COVER_MAX_SIZE, Image.Resampling.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, format="JPEG", quality=COVER_JPEG_QUALITY, optimize=True)
    return dest


def prepare_cover_file(
    url: str,
    cover_dir: Path,
    *,
    index: int = 0,
    timeout: float = 20.0,
    allow_demo: bool = False,
) -> Path:
    """Prefetch verified CDN bitmaps. Only explicit offline demos may use local/SVG art."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Cover image URL is empty")
    cover_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:10]
    stem = f"cover_{index:02d}_{digest}" if index > 0 else f"cover_{digest}"
    lower = cleaned.lower()

    if allow_demo and lower.startswith("data:image/"):
        if len(cleaned) > 14 * 1024 * 1024:
            raise ValueError("Oversized demo cover")
        header, sep, payload = cleaned.partition(",")
        if not sep:
            raise ValueError("Malformed demo cover")
        raw = base64.b64decode(payload) if ";base64" in header.lower() else unquote(payload).encode("utf-8")
        if not raw or len(raw) > cover_fetch.MAX_COVER_BYTES:
            raise ValueError("Empty or oversized demo cover")
        if "image/svg+xml" in header.lower():
            dest = cover_dir / f"{stem}.svg"
            dest.write_bytes(raw)
            return dest
        with cover_fetch.decode_bitmap(raw) as img:
            return _save_resized_bitmap(img, cover_dir / f"{stem}.jpg")

    if allow_demo and not lower.startswith(("https://", "http://")):
        parsed = urlparse(cleaned) if lower.startswith("file://") else None
        if parsed is not None and (parsed.netloc not in ("", "localhost") or parsed.query or parsed.fragment):
            raise ValueError("Invalid demo file URL")
        local = Path(unquote(parsed.path)) if parsed else Path(cleaned)
        if not local.is_file() or local.stat().st_size > cover_fetch.MAX_COVER_BYTES:
            raise ValueError("Demo cover file missing or oversized")
        raw = local.read_bytes()
        if len(raw) > cover_fetch.MAX_COVER_BYTES:
            raise ValueError("Oversized demo cover")
        if local.suffix.lower() == ".svg":
            dest = cover_dir / f"{stem}.svg"
            if local.resolve() != dest.resolve():
                dest.write_bytes(raw)
            return dest
        with cover_fetch.decode_bitmap(raw) as img:
            return _save_resized_bitmap(img, cover_dir / f"{stem}.jpg")

    with cover_fetch.fetch_cover_bitmap(cleaned, "anime", timeout=timeout, max_attempts=3) as img:
        return _save_resized_bitmap(img, cover_dir / f"{stem}.jpg")


STYLES = ("compact", "versus", "poster")
STYLE_META: dict[str, dict[str, str]] = {
    "compact": {
        "theme_name": "Sakura Crimson",
        "badge": "MANGA CHART",
        "eyebrow_tag": "SAKURA EDITION · TRENDING CHART",
    },
    "versus": {
        "theme_name": "Electric Blue",
        "badge": "VS MATCHUP",
        "eyebrow_tag": "ELECTRIC EDITION · HEAD-TO-HEAD DUEL",
    },
    "poster": {
        "theme_name": "Dark Gold",
        "badge": "COVER ISSUE",
        "eyebrow_tag": "GOLD EDITION · MASTERPIECE SPOTLIGHT",
    },
}


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    """Rotate 3 anime magazine layouts (`compact` / `versus` / `poster`) by weekday or STYLE_OVERRIDE."""
    day = date.fromisoformat(str(data["market_date"]))
    wd = day.weekday()
    if wd in (0, 3):
        default_style = "compact"
    elif wd in (1, 6):
        default_style = "versus"
    else:
        default_style = "poster"
    return video_utils.resolve_style(STYLES, default_style, override=override)


def _pick_versus_pair(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick 2 anime from Top 5 with the closest trending/score heat for a VS matchup."""
    if len(items) < 2:
        return list(items)
    best_pair = (items[0], items[1])
    best_key: tuple[float, int] | None = None
    pool = items[: min(4, len(items))]
    for i in range(len(pool)):
        for j in range(i + 1, len(pool)):
            a, b = pool[i], pool[j]
            ma = max(1.0, float(a.get("metric_bar_value") or 1.0))
            mb = max(1.0, float(b.get("metric_bar_value") or 1.0))
            rel_gap = abs(ma - mb) / max(ma, mb)
            score_a = float(a.get("average_score") or 75)
            score_b = float(b.get("average_score") or 75)
            score_gap = abs(score_a - score_b) / 100.0
            key = (round(rel_gap * 0.7 + score_gap * 0.3, 4), i + j)
            if best_key is None or key < best_key:
                best_key = key
                best_pair = (a, b)
    return [best_pair[0], best_pair[1]]


def view_model(
    data: dict[str, Any],
    *,
    prefetch_covers: bool = True,
    cover_dir: Path | None = None,
    style_override: str | int | None = None,
) -> dict[str, Any]:
    """Build the slot-aware presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    slot = str(data.get("slot") or "mon").strip().lower()
    style, style_index = resolve_style(data, override=style_override)
    anime_items = list(data["anime"])[:5]
    by_id = {str(a.get("id")): a for a in anime_items}
    summary = data.get("summary") or {}

    lead_raw = by_id.get(str(summary.get("lead_anime_id") or "")) or anime_items[0]
    climbers = [a for a in anime_items if (a.get("rank_delta") or 0) > 0]
    default_mover = (
        max(climbers, key=lambda a: (int(a["rank_delta"]), -int(a.get("rank") or 99)))
        if climbers
        else next((a for a in anime_items if a.get("delta_direction") == "new"), anime_items[0])
    )
    mover_raw = by_id.get(str(summary.get("biggest_mover_id") or "")) or default_mover
    rated_raw = by_id.get(str(summary.get("highest_rated_id") or "")) or max(
        anime_items,
        key=lambda a: (
            a["average_score"] if a.get("average_score") is not None else -1,
            -int(a.get("rank") or 99),
        ),
    )
    card1_raw = by_id.get(str(summary.get("featured_card1_id") or "")) or mover_raw
    card2_raw = by_id.get(str(summary.get("featured_card2_id") or "")) or rated_raw

    resolved_cover_dir = (
        cover_dir
        if cover_dir is not None
        else Path(tempfile.gettempdir()) / "anime-atlas-covers"
    )
    normalized: list[dict[str, Any]] = []
    allow_demo = data.get("source_mode") == "demo"
    for idx, item in enumerate(anime_items, start=1):
        cover_url = str(item["cover_image_url"]).strip()
        if prefetch_covers:
            cover_path = prepare_cover_file(cover_url, resolved_cover_dir, index=idx, allow_demo=allow_demo)
            cover_src = cover_path.resolve().as_uri()
        else:
            if not allow_demo:
                cover_fetch.validate_cover_url(cover_url, "anime")
            cover_src = cover_url
        title_str = str(item["title"]).strip()
        short_title = str(item.get("short_title") or title_str).strip()
        trending_val = int(item.get("trending") or 0)
        trending_lbl = str(item.get("trending_label") or f"{trending_val:,}")
        pop_val = int(item.get("popularity") or 0)
        pop_lbl = str(item.get("popularity_label") or "—")
        delta_lbl = str(item["delta_label"])
        delta_dir = str(item["delta_direction"])
        badge_lbl = str(item.get("badge_label") or delta_lbl)
        badge_tone = str(item.get("badge_tone") or delta_dir)
        row_top_pill = str(item.get("row_top_pill") or f"★ {item['score_label']}")
        stat2_val = str(item.get("stat2_value") or trending_lbl)
        metric_bar_lbl = str(item.get("metric_bar_label") or f"HEAT {trending_lbl}")
        metric_bar_val = int(
            item.get("metric_bar_value")
            if item.get("metric_bar_value") is not None
            else (trending_val if trending_val > 0 else max(1, pop_val))
        )

        normalized.append(
            {
                "id": item.get("id"),
                "rank": int(item.get("rank") or idx),
                "chart_rank": int(item.get("chart_rank") or item.get("rank") or idx),
                "title": title_str,
                "short_title": short_title,
                "average_score": item.get("average_score"),
                "score_label": str(item["score_label"]),
                "trending": trending_val,
                "trending_label": trending_lbl,
                "popularity": pop_val,
                "popularity_label": pop_lbl,
                "episode_label": str(item["episode_label"]),
                "genre_label": str(item.get("genre_label") or "Anime"),
                "delta_label": delta_lbl,
                "delta_direction": delta_dir,
                "badge_label": badge_lbl,
                "badge_tone": badge_tone,
                "row_top_pill": row_top_pill,
                "stat2_value": stat2_val,
                "metric_bar_label": metric_bar_lbl,
                "metric_bar_value": metric_bar_val,
                "countdown_label": item.get("countdown_label"),
                "accent_color": str(item.get("accent_color") or "#8b5cf6"),
                "cover_src": cover_src,
            }
        )

    def _pick_norm(raw_item: dict[str, Any]) -> dict[str, Any]:
        for idx, orig in enumerate(anime_items):
            if orig is raw_item or orig.get("id") == raw_item.get("id"):
                return normalized[idx]
        return normalized[0]

    lead_norm = _pick_norm(lead_raw)
    rated_norm = _pick_norm(rated_raw)
    # Poster masterpiece prefers highest score unless soft-dedup explicitly rotated cover lead
    poster_pick = lead_norm if summary.get("cover_lead_soft_dedup") else rated_norm
    versus_pair = _pick_versus_pair(normalized)
    board_title = str(data.get("board_title") or "Weekly Top 5 Trending Airing")
    slot_badge = str(data.get("slot_badge") or f"{slot.upper()} · ANILIST")

    return {
        "durations": list(SCENE_SECONDS),
        "style": style,
        "style_index": style_index,
        "style_meta": STYLE_META[style],
        "slot": slot,
        "slot_name": str(data.get("slot_name") or slot.upper()),
        "slot_badge": slot_badge,
        "slot_eyebrow": str(data.get("slot_eyebrow") or "WEEKLY ANIME CHART · ANILIST"),
        "channel_name": str(data.get("channel_name") or "Anime Lore Atlas Studio"),
        "brand_short": "ANIME LORE ATLAS",
        "board_title": board_title,
        "board_subtitle": str(
            data.get("board_subtitle") or "7-DAY RANK DELTA · ANILIST SCORE · LATEST EPISODE"
        ),
        "footer_tag": str(data.get("footer_tag") or f"TOP {len(normalized)} ANIME"),
        "spotlight_pill": str(data.get("spotlight_pill") or "#1 THIS WEEK"),
        "spotlight_sub": str(data.get("spotlight_sub") or "ANILIST SPOTLIGHT"),
        "hero_badge_label": str(data.get("hero_badge_label") or lead_norm["badge_label"]),
        "hero_badge_tone": str(data.get("hero_badge_tone") or lead_norm["badge_tone"]),
        "stat2_label": str(data.get("stat2_label") or "TRENDING HEAT"),
        "bar_label": str(data.get("bar_label") or "COMMUNITY SCORE METER"),
        "scene3_eyebrow": str(data.get("scene3_eyebrow") or "WEEKLY RANK RADAR · MOMENTUM CHECK"),
        "scene3_title": str(data.get("scene3_title") or "STANDOUT PICKS THIS WEEK"),
        "scene3_card1_tag": str(data.get("scene3_card1_tag") or "TOP SPOTLIGHT"),
        "scene3_card2_tag": str(data.get("scene3_card2_tag") or "HIGHEST RATED IN TOP 5"),
        "cta_main": str(data.get("cta_main") or "WHICH ANIME IS YOUR #1 PICK?"),
        "cta_sub": str(
            data.get("cta_sub") or "Drop your pick in the comments · 7 unique AniList charts weekly!"
        ),
        "ticker_text": str(
            data.get("ticker_text")
            or f"★ {board_title.upper()} · ANILIST CHART · ANIME LORE ATLAS STUDIO · "
        ),
        "source_disclaimer": str(
            data.get("source_disclaimer") or "Source: AniList GraphQL · Weekly Chart"
        ),
        "date_label": date_label(str(data["market_date"])),
        "lead": lead_norm,
        "versus_pair": versus_pair,
        "poster_pick": poster_pick,
        "biggest_mover": _pick_norm(mover_raw),
        "highest_rated": rated_norm,
        "featured_card1": _pick_norm(card1_raw),
        "featured_card2": _pick_norm(card2_raw),
        "anime": normalized,
    }


def validate_cards(cards: list[Path]) -> None:
    if len(cards) != len(CARD_NAMES):
        raise RuntimeError(f"Expected {len(CARD_NAMES)} cards, got {len(cards)}")
    if [card.name for card in cards] != list(CARD_NAMES):
        raise RuntimeError(f"Unexpected card order/names: {[card.name for card in cards]}")
    for card in cards:
        if not card.exists() or card.stat().st_size == 0:
            raise FileNotFoundError(f"Missing rendered card: {card}")
        with Image.open(card) as image:
            if image.size != (W, H):
                raise RuntimeError(f"Unexpected image size for {card}: {image.size}")
            if image.mode != "RGB":
                raise RuntimeError(f"Expected RGB image for {card}, got {image.mode}")


def _fit_youtube_title(prefix: str, core: str, suffix: str, fallback: str) -> str:
    max_core = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)
    if max_core < 4:
        title = fallback[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(core) > max_core:
        trimmed = core[: max_core - 1].rstrip(" :;,-—/|") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{core}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )
    return title


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    """Build slot-aware all-English YouTube Shorts title (<=100 chars) and description."""
    validate_input_data(data)
    slot = str(data.get("slot") or "mon").strip().lower()
    anime_items = list(data["anime"])[:5]
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)
    day_full = date_label(market_date)
    board_title = str(data.get("board_title") or "Weekly Top 5 Trending Airing").strip()
    slot_badge = str(data.get("slot_badge") or f"{slot.upper()} · ANILIST").strip()
    lead = anime_items[0]
    lead_name = str(lead.get("short_title") or lead["title"]).strip()

    if slot == "thu":
        prefix = f"{board_title}: "
        suffix = f" ({day_short}) #Shorts"
    elif slot == "sun" and data.get("is_weekly_launch"):
        prefix = f"{board_title} (Launch): "
        suffix = f" #1 ({day_short}) #Shorts"
    else:
        prefix = f"{board_title}: "
        suffix = f" #1 ({day_short}) #Shorts"

    title = _fit_youtube_title(
        prefix,
        lead_name,
        suffix,
        fallback=f"{board_title} ({day_short}) #Shorts",
    )

    slot_intros: dict[str, str] = {
        "mon": "Weekly currently-airing anime trending chart from AniList (7-day rank delta vs last Monday):",
        "tue": "Highest-rated currently-airing anime this season on AniList (score above 70, 7-day rank delta):",
        "wed": "Underrated currently-airing anime gems on AniList (score above 74, outside top 10 most popular):",
        "thu": "Top upcoming anime episodes dropping soon via live AniList airing schedules:",
        "fri": "Friday Genre Spotlight from the AniList vault (unique non-repeating genre & era charts):",
        "sat": "Saturday Studio & Year Classics from the AniList archive (top-rated timeless picks):",
        "sun": (
            "Sunday Weekly Launch baseline for AniList Top 25 currently-airing anime (7-day rank jumps begin next week):"
            if data.get("is_weekly_launch")
            else "Biggest 7-day rank climbers across AniList's Top 25 currently-airing anime:"
        ),
    }

    lines = [
        f"{board_title} | {slot_badge} | {day_full}",
        slot_intros.get(slot, "Weekly anime chart powered by AniList GraphQL:"),
        "",
    ]
    for item in anime_items:
        badge = str(item.get("badge_label") or item["delta_label"])
        ep_label = str(item["episode_label"])
        trailing = "" if badge in ep_label else f" | {badge}"
        lines.append(
            f"#{item['rank']} {item['title']} — Score {item['score_label']} | "
            f"{ep_label}{trailing}"
        )

    cta_line = str(
        data.get("cta_main") or "Which anime is your #1 pick? Drop it in the comments!"
    ).strip()
    slot_hashtags: dict[str, str] = {
        "mon": "#Shorts #Anime #TrendingAnime #Top5Anime #AnimeRanking #AniList #SeasonalAnime #AnimeLoreAtlas",
        "tue": "#Shorts #Anime #TopRatedAnime #BestAnime #AnimeRanking #AniList #SeasonalAnime #AnimeLoreAtlas",
        "wed": "#Shorts #Anime #UnderratedAnime #HiddenGemAnime #Top5Anime #AniList #SeasonalAnime #AnimeLoreAtlas",
        "thu": "#Shorts #Anime #NewAnimeEpisode #AnimeSchedule #AiringAnime #AniList #SeasonalAnime #AnimeLoreAtlas",
        "fri": "#Shorts #Anime #AnimeRecommendations #Top5Anime #BestAnime #AniList #AnimeClassics #AnimeLoreAtlas",
        "sat": "#Shorts #Anime #AnimeClassics #AnimeStudio #Top5Anime #AniList #BestAnime #AnimeLoreAtlas",
        "sun": "#Shorts #Anime #TrendingAnime #AnimeRanking #Top5Anime #AniList #SeasonalAnime #AnimeLoreAtlas",
    }

    lines.extend(
        [
            "",
            f"{cta_line} Drop your pick in the comments!",
            "Subscribe to Anime Lore Atlas Studio for 7 unique AniList anime charts every week.",
            str(data.get("source_disclaimer") or "Source: AniList GraphQL · Weekly Chart"),
            "",
            slot_hashtags.get(
                slot,
                "#Shorts #Anime #Top5Anime #AnimeRanking #AniList #AnimeLoreAtlas",
            ),
        ]
    )
    title, description = youtube_metadata.normalize(title, "\n".join(lines))
    description += "\n"
    content = f"TITLE\n{title}\n\nDESCRIPTION\n{description}"
    return title, description, content


def chrome_path() -> str | None:
    """Prefer installed Chrome (GitHub runners ship one); None falls back to Playwright Chromium."""
    configured = os.environ.get("CHROME_PATH", "").strip()
    return configured or shutil.which("google-chrome") or shutil.which("chromium")


async def _open(browser, model: dict[str, Any]) -> Page:
    page = await browser.new_page(viewport={"width": W, "height": H})
    # Covers are prefetched above; never let browser rendering request an
    # unexpected remote resource (including references in local demo SVGs).
    await page.route(re.compile(r"^https?://", re.I), lambda route: route.abort())
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    await page.add_init_script(f"window.DATA = {json.dumps(model, ensure_ascii=False)};")
    await page.goto(TEMPLATE.as_uri(), wait_until="load")
    fonts = await page.evaluate("document.fonts.load('40px Smiley', 'ANIME 01').then(f => f.length)")
    if errors or not fonts:
        raise RuntimeError(f"Short template failed to load: {errors or 'display font missing'}")
    await page.evaluate(
        """() => Promise.all(
            [...document.querySelectorAll('img.cover-img')].map(img =>
                img.complete
                    ? Promise.resolve()
                    : new Promise(res => { img.onload = res; img.onerror = res; })
            )
        )"""
    )
    problems = await page.evaluate("layout()")
    if problems:
        raise RuntimeError("Short layout check failed: " + "; ".join(problems))
    return page


async def _render_async(
    data: dict[str, Any],
    output_dir: Path,
    frames_dir: Path | None,
) -> list[Path]:
    cards = [output_dir / name for name in CARD_NAMES]
    with tempfile.TemporaryDirectory(prefix="anime-atlas-covers-") as cover_tmp:
        model = view_model(data, prefetch_covers=True, cover_dir=Path(cover_tmp))
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=chrome_path())
            try:
                page = await _open(browser, model)
                end = 0.0
                for card, seconds in zip(cards, SCENE_SECONDS):
                    end += seconds
                    await page.evaluate("t => seek(t)", end - 0.05)
                    await page.screenshot(path=card)
                if frames_dir is not None:
                    pages = [page, *[await _open(browser, model) for _ in range(RENDER_PAGES - 1)]]
                    total = round(sum(SCENE_SECONDS) * FPS)

                    async def draw(worker: Page, first: int) -> None:
                        for index in range(first, total, RENDER_PAGES):
                            await worker.evaluate("t => seek(t)", index / FPS)
                            await worker.screenshot(
                                path=frames_dir / f"{index:04d}.jpg",
                                type="jpeg",
                                quality=95,
                            )

                    await asyncio.gather(*(draw(worker, i) for i, worker in enumerate(pages)))
            finally:
                await browser.close()
    return cards


def render(data: dict[str, Any], output_dir: Path, frames_dir: Path | None = None) -> list[Path]:
    """Render scene PNG cards and, when frames_dir is given, 480 video JPEG frames."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if frames_dir is not None:
        frames_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_render_async(data, output_dir, frames_dir))


def build_video_with_music(
    frames_dir: Path,
    output: Path,
    title: str,
    *,
    music_file: Path | None = None,
) -> dict[str, Any]:
    """Encode rendered frames + BGM via shared.video_utils (BT.709, faststart, full validation)."""
    resolved_music = music_file if music_file is not None else resolve_music_file()
    return video_utils.encode_frames_with_music(
        frames_dir,
        output,
        title,
        fps=FPS,
        duration_seconds=DURATION_SECONDS,
        music_file=resolved_music,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render 16s 9:16 Short for anime-atlas.")
    parser.add_argument(
        "--input",
        default=str(CHANNEL_DIR / "output" / "latest_data.json"),
        help="Path to latest_data.json produced by fetch_data.py.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(CHANNEL_DIR / "output" / "media"),
        help="Directory to write still cards, title_description.txt, and final MP4.",
    )
    parser.add_argument(
        "--music",
        default=None,
        help="Optional explicit BGM audio file override.",
    )
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    validate_input_data(data)

    market_date = str(data["market_date"])
    live_render = data.get("source_mode") != "demo"
    privacy = history_store.music_privacy()
    last_track = history_store.last_published_music_track("anime-atlas", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="anime-atlas-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(
            Path(frames),
            video_path,
            title,
            music_file=selected_music,
        )

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="anime-atlas", market_date=market_date,
            music_track=media_info["music_track"], privacy=privacy,
        )

    print(
        json.dumps(
            {
                "slot": data.get("slot", "mon"),
                "title": title,
                "youtube_title": yt_title,
                "cards": [str(p) for p in cards],
                "metadata": str(metadata_path),
                "video": str(video_path),
                "media_info": media_info,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
