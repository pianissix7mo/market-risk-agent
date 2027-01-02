"""Render the 16-second 9:16 YouTube Short for daily-book ("一日一书").

Consumes standardized JSON produced by ``fetch_data.py`` in either:
- Monday–Saturday mode (``daily_book`` — 「今日飙升 1 本书」)
- Sunday mode (``weekly_top5`` — 「本周热门书单 Top 5」)

Prefetches and validates HD book covers (passing offline data URIs straight
through), renders 3 still cards and 480 JPEG frames (30 fps x 16 s) via
Playwright + ``templates/short.html`` in a warm vintage study aesthetic
(deep walnut / forest green backdrop, antique gold filigree, 3D hardcover book
shadow with slow zoom motion, and top chart data badges), verifies Shorts
safe-area/overlap/image invariants, encodes a BT.709 faststart MP4 with
``shared/video_utils.py`` (preferring ``shared/assets/audio/daily_book_16s.mp3``
and falling back to ``a_night_alone_16s.mp3``), and writes Chinese YouTube
metadata (``title_description.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import date
import io
import json
import os
import re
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

from shared import audio_pool, cover_fetch, history_store, http_utils, video_utils

CHANNEL_DIR = Path(__file__).resolve().parent
TEMPLATE = CHANNEL_DIR / "templates" / "short.html"

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS_DAILY = (5.0, 6.5, 4.5)
SCENE_SECONDS_WEEKLY = (4.0, 8.0, 4.0)
DURATION_SECONDS = 16
CARD_NAMES = (
    "01_book_cover_stage.png",
    "02_book_digest_card.png",
    "03_study_reading_cta.png",
)
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"
MIN_COVER_DIMENSION = 100
MIN_COVER_WIDTH = 360

STYLES: tuple[str, ...] = ("cream", "hardcover", "midnight", "vermilion", "botanical")
STYLE_LABELS: dict[str, str] = {
    "cream": "暖米纸张",
    "hardcover": "墨绿精装",
    "midnight": "深夜书房",
    "vermilion": "朱砂典藏",
    "botanical": "博物手稿",
}

MODE_DAILY = "daily_book"
MODE_WEEKLY_TOP5 = "weekly_top5"

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "daily_book_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Daily Book"

DAILY_BOOK_USER_AGENT = (
    "DailyBookStudio/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "daily-trending-books-short)"
)

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


def resolve_style(market_date: str, *, override: str | None = None) -> tuple[str, int]:
    """Rotate 3 book-page magazine palettes by day_of_year % 3 with STYLE_OVERRIDE support."""
    day_of_year = date.fromisoformat(market_date).timetuple().tm_yday
    default_idx = (day_of_year - 1) % len(STYLES)
    return video_utils.resolve_style(STYLES, default_idx, override=override)


def date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日 周{WEEKDAYS[day.weekday()]}"


def short_date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日"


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


def _resolve_payload_mode(data: dict[str, Any]) -> str:
    raw_mode = str(data.get("mode") or "").strip().lower()
    if raw_mode in {MODE_DAILY, MODE_WEEKLY_TOP5}:
        return raw_mode
    books = data.get("books")
    if isinstance(books, list) and len(books) >= 5:
        return MODE_WEEKLY_TOP5
    return MODE_DAILY


def validate_input_data(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise ValueError("Input JSON root must be an object")
    market_date = str(data.get("market_date") or "").strip()
    if not market_date:
        raise ValueError("Input JSON is missing market_date")
    date.fromisoformat(market_date)

    gate = data.get("quality_gate")
    if isinstance(gate, dict) and gate.get("status") not in (None, "pass"):
        raise ValueError(f"Input JSON quality gate did not pass: {gate.get('status')!r}")

    mode = _resolve_payload_mode(data)
    books = data.get("books")
    if not isinstance(books, list) or not books:
        featured = data.get("featured_book")
        if mode == MODE_DAILY and isinstance(featured, dict):
            books = [featured]
        else:
            raise ValueError("Input JSON is missing valid books list")

    min_books = 1 if mode == MODE_DAILY else 5
    if len(books) < min_books:
        raise ValueError(
            f"Input JSON mode={mode} requires at least {min_books} book(s); got {len(books)}"
        )

    check_slice = books[:min_books]
    for idx, item in enumerate(check_slice, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Book #{idx} must be an object")
        for field in (
            "title",
            "author",
            "source_label",
            "summary",
            "cover_image_url",
            "delta_label",
            "delta_direction",
        ):
            if not str(item.get(field) or "").strip():
                raise ValueError(f"Book #{idx} is missing required field: {field}")
        if item.get("delta_direction") not in {"up", "down", "flat", "new"}:
            raise ValueError(f"Book #{idx} has invalid delta_direction: {item.get('delta_direction')!r}")


def prepare_cover_data_uri(
    url: str,
    *,
    timeout: float = 20.0,
    min_width: int = MIN_COVER_WIDTH,
    min_dim: int = MIN_COVER_DIMENSION,
    allow_demo: bool = False,
) -> str:
    """Resolve approved book bitmaps; raw inline artwork is offline-demo only."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Cover image URL is empty")
    if allow_demo and cleaned.lower().startswith("data:image/"):
        if len(cleaned) > 14 * 1024 * 1024:
            raise ValueError("Oversized demo artwork")
        return cleaned
    family = cover_fetch.book_family(cleaned)
    with cover_fetch.fetch_cover_bitmap(cleaned, family, timeout=timeout, max_attempts=2) as img:
        required_width = max(int(min_width), int(min_dim))
        if img.width < required_width or img.height < min_dim:
            raise RuntimeError(f"Cover image too small ({img.width}x{img.height}, min width {required_width}px)")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _scene_durations_for_mode(mode: str) -> tuple[float, float, float]:
    return SCENE_SECONDS_WEEKLY if mode == MODE_WEEKLY_TOP5 else SCENE_SECONDS_DAILY


def _normalize_book_for_view(
    item: dict[str, Any],
    *,
    default_rank: int,
    prefetch_covers: bool,
    allow_demo: bool = False,
) -> dict[str, Any]:
    # The render-only URI is generated locally for demo Open Library books.
    # A live payload must always use the validated source cover URL.
    render_url = str((item.get("cover_image_render_uri") if allow_demo else None) or item["cover_image_url"]).strip()
    if not allow_demo:
        cover_fetch.validate_cover_url(render_url, cover_fetch.book_family(render_url))
    cover_src = prepare_cover_data_uri(render_url, allow_demo=allow_demo) if prefetch_covers else render_url
    title = str(item["title"]).strip()
    short_title = str(item.get("short_title") or title).strip()
    author = str(item["author"]).strip()
    source_label = str(item["source_label"]).strip()
    source_short = str(item.get("source_short_label") or source_label).strip()
    chart_rank = int(item.get("chart_rank") or item.get("rank") or default_rank)
    rank = int(item.get("rank") or default_rank)
    delta_label = str(item["delta_label"]).strip()
    delta_direction = str(item["delta_direction"]).strip()
    chart_badge = str(item.get("chart_badge") or "").strip()
    if not chart_badge:
        chart_badge = (
            f"{source_short} #{chart_rank} · {delta_label}"
            if delta_label != "—"
            else f"{source_short} #{chart_rank}"
        )

    avg_rating = item.get("average_rating")
    rating_label = str(item.get("rating_label") or "").strip()
    if not rating_label:
        rating_label = f"★ {float(avg_rating):.1f}" if avg_rating is not None else "热榜新晋"

    z_score = item.get("trending_z_score")
    z_label = f"飙升指数 +{float(z_score):.1f}" if z_score is not None and float(z_score) > 0 else ""

    publish_year = item.get("publish_year")
    year_label = f"{int(publish_year)} 年版" if publish_year else ""

    # Concise secondary metric for scene 2 tile
    if avg_rating is not None:
        metric_title = "读者口碑"
        metric_value = f"★ {float(avg_rating):.1f}"
        cnt = item.get("rating_count")
        metric_sub = f"{int(cnt):,} 位读者评分" if cnt else "Apple / 读者评分"
    elif z_label:
        metric_title = "全球飙升"
        metric_value = f"Z +{float(z_score):.1f}"
        metric_sub = "Open Library 热度异动"
    elif item.get("edition_count"):
        metric_title = "全球版本"
        metric_value = f"{int(item['edition_count'])} 版"
        metric_sub = year_label or "跨语种热读经典"
    else:
        metric_title = "榜单热度"
        metric_value = f"TOP {chart_rank}"
        metric_sub = year_label or source_short

    return {
        "book_id": str(item.get("book_id") or f"book-{default_rank}"),
        "rank": rank,
        "chart_rank": chart_rank,
        "title": title,
        "short_title": short_title,
        "author": author,
        "source_family": str(item.get("source_family") or "apple"),
        "source_label": source_label,
        "source_short_label": source_short,
        "chart_badge": chart_badge,
        "genre_label": str(item.get("genre_label") or "精选书目"),
        "rating_label": rating_label,
        "average_rating": avg_rating,
        "publish_year_label": year_label,
        "delta_label": delta_label,
        "delta_direction": delta_direction,
        "summary": str(item["summary"]).strip(),
        "has_synopsis": item.get("summary_source") in {"llm_zh", "upstream_zh", "verified_synopsis"},
        "metric_title": metric_title,
        "metric_value": metric_value,
        "metric_sub": metric_sub,
        "cover_src": cover_src,
    }


def view_model(
    data: dict[str, Any],
    *,
    prefetch_covers: bool = True,
) -> dict[str, Any]:
    """Build the pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    mode = _resolve_payload_mode(data)
    durations = _scene_durations_for_mode(mode)

    raw_books = list(data.get("books") or [])
    if not raw_books and isinstance(data.get("featured_book"), dict):
        raw_books = [data["featured_book"]]

    target_slice = raw_books[:1] if mode == MODE_DAILY else raw_books[:5]
    normalized_books = [
        _normalize_book_for_view(item, default_rank=idx, prefetch_covers=prefetch_covers,
                                 allow_demo=data.get("source_mode") == "demo")
        for idx, item in enumerate(target_slice, start=1)
    ]

    lead = normalized_books[0]
    summary_meta = data.get("summary") or {}
    by_id = {b["book_id"]: b for b in normalized_books}

    climbers = [b for b in normalized_books if b["delta_direction"] == "up"]
    default_mover = (
        climbers[0]
        if climbers
        else next((b for b in normalized_books if b["delta_direction"] == "new"), lead)
    )
    biggest_mover = by_id.get(str(summary_meta.get("biggest_mover_id") or "")) or default_mover
    highest_rated = by_id.get(str(summary_meta.get("highest_rated_id") or "")) or max(
        normalized_books,
        key=lambda b: (
            float(b["average_rating"]) if b.get("average_rating") is not None else -1.0,
            -int(b["rank"]),
        ),
    )
    if len(normalized_books) >= 2 and highest_rated["book_id"] == biggest_mover["book_id"]:
        others = [b for b in normalized_books if b["book_id"] != biggest_mover["book_id"]]
        highest_rated = max(
            others,
            key=lambda b: (
                float(b["average_rating"]) if b.get("average_rating") is not None else -1.0,
                -int(b["rank"]),
            ),
        )

    dedup_days = int(data.get("dedup_window_days") or 180)
    sunday_theme = data.get("sunday_theme") if isinstance(data.get("sunday_theme"), dict) else {}
    default_mode_badge = "今日飙升 1 本书" if mode == MODE_DAILY else "周日特辑 · 本周热门 TOP 5"
    default_footer_right = f"近 {dedup_days} 天不重样" if mode == MODE_DAILY else "周日热门书单 TOP 5"
    default_board_title = "今日飙升好书推荐" if mode == MODE_DAILY else "本周热门书单 TOP 5"
    default_board_subtitle = "" if mode == MODE_DAILY else "中文畅销榜 × 全球热读榜 · 排名升降一览"
    default_weekly_eyebrow = "" if mode == MODE_DAILY else "SUNDAY SPECIAL · 中文 × 全球热读榜"

    mode_badge = str(data.get("mode_badge") or sunday_theme.get("mode_badge") or default_mode_badge)
    board_title = str(data.get("board_title") or sunday_theme.get("board_title") or default_board_title)
    board_subtitle = str(
        data.get("board_subtitle") or sunday_theme.get("board_subtitle") or default_board_subtitle
    )
    weekly_eyebrow = str(
        data.get("weekly_eyebrow") or sunday_theme.get("eyebrow") or default_weekly_eyebrow
    )
    footer_right = str(data.get("footer_right") or sunday_theme.get("footer_right") or default_footer_right)

    style_key, style_index = resolve_style(str(data["market_date"]))

    return {
        "style": style_key,
        "style_index": style_index,
        "style_label": STYLE_LABELS[style_key],
        "mode": mode,
        "durations": list(durations),
        "channel_name": str(data.get("channel_name") or "一日一书"),
        "mode_badge": mode_badge,
        "board_title": board_title,
        "board_subtitle": board_subtitle,
        "weekly_eyebrow": weekly_eyebrow,
        "date_label": date_label(str(data["market_date"])),
        "source_disclaimer": str(
            data.get("source_disclaimer") or "数据来源：Apple Books 畅销榜 · Open Library 全球热读榜"
        ),
        "footer_right": footer_right,
        "dedup_window_days": dedup_days,
        "featured": lead,
        "biggest_mover": biggest_mover,
        "highest_rated": highest_rated,
        "books": normalized_books,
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
        trimmed = core[: max_core - 1].rstrip(" ·，、｜：:;-—/") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{core}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )
    return title


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    """Build Chinese YouTube Shorts title (<= 100 chars) and structured description."""
    validate_input_data(data)
    mode = _resolve_payload_mode(data)
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)
    day_full = date_label(market_date)
    books = list(data.get("books") or [data["featured_book"]])
    lead = books[0]
    disclaimer = str(
        data.get("source_disclaimer") or "数据来源：Apple Books 畅销榜 · Open Library 全球热读榜"
    )

    if mode == MODE_DAILY:
        badge = str(lead.get("chart_badge") or f"{lead.get('source_short_label', '热读榜')} #{lead.get('chart_rank', 1)}")
        prefix = "一日一书｜《"
        suffix = f"》{badge}（{day_short}）#Shorts"
        core = str(lead.get("short_title") or lead["title"]).strip()
        title = _fit_youtube_title(
            prefix,
            core,
            suffix,
            fallback=f"一日一书｜今日飙升好书推荐（{day_short}）#Shorts",
        )
        lines = [
            f"一日一书 · 今日飙升 1 本书 | {day_full}",
            f"《{lead['title']}》",
            f"作者：{lead['author']}",
            f"榜单动态：{lead['source_label']} #{lead.get('chart_rank', 1)}（24h：{lead['delta_label']}）",
            f"分类与口碑：{lead.get('genre_label', '精选书目')} ｜ {lead.get('rating_label', '热榜新晋')}",
            "",
            f"一句话看点：{lead['summary']}",
            "",
            "周一至周六每日精选 1 本近 180 天未推荐过的飙升好书，周日盘点本周热门书单 Top 5。",
            "这本书你读过吗？欢迎在评论区留下你的书单或读后感！",
            disclaimer,
            "",
            "#Shorts #一日一书 #每日好书 #书单推荐 #畅销书榜 #阅读打卡 #AppleBooks #OpenLibrary",
        ]
    else:
        sunday_theme = data.get("sunday_theme") if isinstance(data.get("sunday_theme"), dict) else {}
        board_title = str(
            data.get("board_title") or sunday_theme.get("board_title") or "本周热门书单 TOP 5"
        ).strip()
        board_subtitle = str(
            data.get("board_subtitle")
            or sunday_theme.get("board_subtitle")
            or "结合 Apple Books 中文畅销榜与 Open Library 全球热读榜，为你盘点本周最受关注的 5 本书"
        ).strip()
        prefix = f"一日一书｜{board_title}：《"
        suffix = f"》领衔（{day_short}）#Shorts"
        core = str(lead.get("short_title") or lead["title"]).strip()
        title = _fit_youtube_title(
            prefix,
            core,
            suffix,
            fallback=f"一日一书｜{board_title}（{day_short}）#Shorts",
        )
        lines = [
            f"一日一书 · 周日特辑｜{board_title} | {day_full}",
            f"{board_subtitle}：",
            "",
        ]
        for idx, book in enumerate(books[:5], start=1):
            lines.append(
                f"#{idx} 《{book['title']}》— {book['author']} ｜ "
                f"{book.get('source_short_label', book['source_label'])} #{book.get('chart_rank', idx)} "
                f"（{book['delta_label']}）｜ {book.get('rating_label', '热榜')}"
            )
        lines.extend(
            [
                "",
                "本周 Top 5 书单里，你最想翻开哪一本？欢迎在评论区告诉我！",
                "关注「一日一书」，周一至周六每天 1 本好书，周日轮换盘点 4 大主题书单 Top 5。",
                disclaimer,
                "",
                "#Shorts #一日一书 #本周书单 #热门书单 #Top5好书 #阅读推荐 #AppleBooks #OpenLibrary",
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
    # Covers are prefetched above; never let browser rendering request an
    # unexpected remote resource (including references in local demo SVGs).
    await page.route(re.compile(r"^https?://", re.I), lambda route: route.abort())
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    await page.add_init_script(f"window.DATA = {json.dumps(model, ensure_ascii=False)};")
    await page.goto(TEMPLATE.as_uri(), wait_until="load")
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '一日一书').then(f => f.length)")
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
    durations = list(model["durations"])
    cards = [output_dir / name for name in CARD_NAMES]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chrome_path())
        try:
            page = await _open(browser, model)
            end = 0.0
            for card, seconds in zip(cards, durations):
                end += seconds
                await page.evaluate("t => seek(t)", end - 0.05)
                await page.screenshot(path=card)
            if frames_dir is not None:
                pages = [page, *[await _open(browser, model) for _ in range(RENDER_PAGES - 1)]]
                total = round(sum(durations) * FPS)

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
    """Render 3 scene PNG cards and, when frames_dir is given, 480 video JPEG frames."""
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
    parser = argparse.ArgumentParser(
        description="Render 16s 9:16 Short for daily-book (一日一书)."
    )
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
    parser.add_argument("--music", type=Path, help="Override the shared music pool for this render.")
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    validate_input_data(data)

    market_date = str(data["market_date"])
    live_render = data.get("source_mode") != "demo"
    privacy = history_store.music_privacy()
    last_track = history_store.last_published_music_track("daily-book", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="daily-book-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="daily-book", market_date=market_date,
            music_track=media_info["music_track"], privacy=privacy,
        )

    print(
        json.dumps(
            {
                "title": title,
                "mode": _resolve_payload_mode(data),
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
