"""Render the 16-second all-English 9:16 YouTube Short for anime-atlas ("Anime Lore Atlas Studio").

Consumes standardized JSON produced by ``fetch_data.py``, prefetches and validates
HD anime cover thumbnails (passing offline data URIs straight through), renders
still cards and 480 JPEG frames (30 fps x 16 s) via Playwright +
``templates/short.html``, verifies Shorts safe-area/overlap/image invariants,
encodes a BT.709 faststart MP4 with ``shared/video_utils.py``, and writes
all-English YouTube metadata (``title_description.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import date
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any

from PIL import Image
from playwright.async_api import Page, async_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import http_utils, video_utils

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
    preferred: Path = PREFERRED_MUSIC_FILE,
    fallback: Path = FALLBACK_MUSIC_FILE,
) -> Path:
    """Prefer anime_atlas_16s.mp3; fall back to a_night_alone_16s.mp3 with a warning."""
    if preferred.exists():
        return video_utils.ensure_music(preferred)
    print(
        f"WARNING: Preferred audio {preferred} not found; falling back to {fallback}.",
        file=sys.stderr,
        flush=True,
    )
    return video_utils.ensure_music(fallback)


def validate_input_data(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise ValueError("Input JSON root must be an object")
    market_date = str(data.get("market_date") or "").strip()
    if not market_date:
        raise ValueError("Input JSON is missing market_date")
    date.fromisoformat(market_date)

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
        trending = item.get("trending")
        if trending is None or float(trending) <= 0:
            raise ValueError(f"Anime #{idx} has invalid trending score: {trending!r}")


def prepare_cover_data_uri(url: str, *, timeout: float = 20.0) -> str:
    """Resolve a cover image URL into a verified inline data URI for reliable offline rendering."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Cover image URL is empty")
    lower = cleaned.lower()
    if lower.startswith("data:image/"):
        return cleaned
    if not lower.startswith(("https://", "http://")):
        raise ValueError(f"Unsupported cover image URL scheme: {cleaned!r}")

    response = http_utils.get(cleaned, timeout=timeout)
    raw_bytes = response.content
    if not raw_bytes:
        raise RuntimeError(f"Empty cover image payload from {cleaned}")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgb = img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92)
    except Exception as exc:
        raise RuntimeError(f"Invalid cover image from {cleaned}: {exc}") from exc

    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def view_model(
    data: dict[str, Any],
    *,
    prefetch_covers: bool = True,
) -> dict[str, Any]:
    """Build the presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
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
        key=lambda a: (a["average_score"] if a.get("average_score") is not None else -1, -int(a.get("rank") or 99)),
    )

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(anime_items, start=1):
        cover_url = str(item["cover_image_url"]).strip()
        cover_src = prepare_cover_data_uri(cover_url) if prefetch_covers else cover_url
        title_str = str(item["title"]).strip()
        short_title = str(item.get("short_title") or title_str).strip()
        normalized.append(
            {
                "id": item.get("id"),
                "rank": int(item.get("rank") or idx),
                "title": title_str,
                "short_title": short_title,
                "average_score": item.get("average_score"),
                "score_label": str(item["score_label"]),
                "trending": int(item["trending"]),
                "trending_label": str(item.get("trending_label") or f"{int(item['trending']):,}"),
                "popularity_label": str(item.get("popularity_label") or "—"),
                "episode_label": str(item["episode_label"]),
                "genre_label": str(item.get("genre_label") or "Anime"),
                "delta_label": str(item["delta_label"]),
                "delta_direction": str(item["delta_direction"]),
                "accent_color": str(item.get("accent_color") or "#8b5cf6"),
                "cover_src": cover_src,
            }
        )

    def _pick_norm(raw_item: dict[str, Any]) -> dict[str, Any]:
        for idx, orig in enumerate(anime_items):
            if orig is raw_item or orig.get("id") == raw_item.get("id"):
                return normalized[idx]
        return normalized[0]

    return {
        "durations": list(SCENE_SECONDS),
        "channel_name": str(data.get("channel_name") or "Anime Lore Atlas Studio"),
        "brand_short": "ANIME LORE ATLAS",
        "board_title": str(data.get("board_title") or "Today's Top 5 Trending Anime"),
        "source_disclaimer": str(
            data.get("source_disclaimer") or "Source: AniList Live Trending · Daily 24h Snapshot"
        ),
        "date_label": date_label(str(data["market_date"])),
        "lead": _pick_norm(lead_raw),
        "biggest_mover": _pick_norm(mover_raw),
        "highest_rated": _pick_norm(rated_raw),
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


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    """Build all-English YouTube Shorts title (<=100 chars) and description."""
    validate_input_data(data)
    anime_items = list(data["anime"])[:5]
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)
    day_full = date_label(market_date)
    lead = anime_items[0]

    prefix = "Today's Top 5 Trending Anime: "
    suffix = f" #1 ({day_short}) #Shorts"
    lead_name = str(lead.get("short_title") or lead["title"]).strip()
    max_lead_len = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)

    if max_lead_len < 4:
        title = f"Today's Top 5 Trending Anime ({day_short}) #Shorts"[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(lead_name) > max_lead_len:
        trimmed = lead_name[: max_lead_len - 1].rstrip(" :;,-—/|") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{lead_name}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )

    lines = [
        f"Today's Top 5 Trending Anime | {day_full}",
        "Live currently-airing anime rankings tracked daily from AniList (with 24h rank movement):",
        "",
    ]
    for item in anime_items:
        lines.append(
            f"#{item['rank']} {item['title']} — Score {item['score_label']} | "
            f"{item['episode_label']} | 24h: {item['delta_label']}"
        )

    lines.extend(
        [
            "",
            "Which airing anime is your #1 right now? Drop your pick in the comments!",
            "Subscribe to Anime Lore Atlas Studio for daily trending anime charts.",
            str(data.get("source_disclaimer") or "Source: AniList Live Trending · Daily 24h Snapshot"),
            "",
            "#Shorts #Anime #TrendingAnime #Top5Anime #AnimeRanking #AniList #SeasonalAnime #AnimeLoreAtlas",
        ]
    )
    description = "\n".join(lines) + "\n"
    content = f"TITLE\n{title}\n\nDESCRIPTION\n{description}"
    return title, description, content


def chrome_path() -> str | None:
    """Prefer installed Chrome (GitHub runners ship one); None falls back to Playwright Chromium."""
    configured = os.environ.get("CHROME_PATH", "").strip()
    return configured or shutil.which("google-chrome") or shutil.which("chromium")


async def _open(browser, model: dict[str, Any]) -> Page:
    page = await browser.new_page(viewport={"width": W, "height": H})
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
    model = view_model(data, prefetch_covers=True)
    cards = [output_dir / name for name in CARD_NAMES]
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
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    validate_input_data(data)

    market_date = str(data["market_date"])
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="anime-atlas-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")

    print(
        json.dumps(
            {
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
