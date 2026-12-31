"""Render the 16-second 9:16 YouTube Short for tech-pol-odds ("科技政经吐槽局").

Consumes standardized JSON produced by ``fetch_data.py``, renders still cards and
480 JPEG frames (30 fps x 16 s) via Playwright + ``templates/short.html``, verifies
layout safe-area/overlap invariants, encodes a BT.709 faststart MP4 with
``shared/video_utils.py``, and writes YouTube metadata (``title_description.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date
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

from shared import audio_pool, history_store, video_utils
from shared.probability_labels import format_probability_pct

CHANNEL_DIR = Path(__file__).resolve().parent
TEMPLATE = CHANNEL_DIR / "templates" / "short.html"

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (3.5, 8.5, 4.0)
DURATION_SECONDS = 16
CARD_NAMES = ("01_headline.png", "02_leaderboard.png", "03_focus.png")
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "tech_pol_odds_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Tech Pol Odds"

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


def date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日 周{WEEKDAYS[day.weekday()]}"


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
            f"Audio fallback: {preferred} not found; using {fallback} instead.",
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

    events = data.get("events")
    if not isinstance(events, list) or len(events) < 4:
        raise ValueError(
            f"Input JSON must contain at least 4 validated events; got {len(events) if isinstance(events, list) else type(events).__name__}"
        )
    for idx, item in enumerate(events, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Event #{idx} must be an object")
        for field in (
            "title_zh",
            "category",
            "probability_label",
            "delta_label",
            "delta_direction",
            "volume_label",
        ):
            if not str(item.get(field) or "").strip():
                raise ValueError(f"Event #{idx} is missing required display field: {field}")
        prob = item.get("probability")
        vol = item.get("volume_24hr")
        if prob is None or not (0.0 <= float(prob) <= 1.0):
            raise ValueError(f"Event #{idx} has invalid probability: {prob!r}")
        if vol is None or float(vol) <= 0:
            raise ValueError(f"Event #{idx} has invalid volume_24hr: {vol!r}")


STYLES = ("movers", "versus", "spotlight")
STYLE_META: dict[str, dict[str, str]] = {
    "movers": {
        "badge": "异动快报",
        "edition_en": "24H MOVERS DESK",
        "eyebrow": "财经终端 · 24H 概率暴涨/暴跌异动榜",
        "hero_title": "谁在剧烈改定价？",
        "board_title": "24H 概率异动 TOP",
        "board_sub": "按 24 小时概率变动幅度排序 · 资金重估风向",
        "focus_eyebrow": "MARKET DESK · 异动复盘",
        "focus_title": "最大单日异动与资金焦点",
    },
    "versus": {
        "badge": "胶着研报",
        "edition_en": "50-50 DUEL BRIEF",
        "eyebrow": "深度研报 · 50-50 双雄胶着悬念 PK",
        "hero_title": "悬念拉满的五五盘",
        "board_title": "双雄胶着 PK TOP",
        "board_sub": "聚焦 40%–60% 胜率拉锯盘 · YES vs NO 实时对决",
        "focus_eyebrow": "RESEARCH DESK · 胜负分水岭",
        "focus_title": "最胶着对决与筹码分布",
    },
    "spotlight": {
        "badge": "焦盘倒计时",
        "edition_en": "HOT & EXPIRING DESK",
        "eyebrow": "深度特刊 · 高热度与临期倒计时焦盘",
        "hero_title": "资金重注哪些终局？",
        "board_title": "高热临期焦盘 TOP",
        "board_sub": "优先锁定近期结算与最高 24h 成交额焦点盘",
        "focus_eyebrow": "TERMINAL DESK · 资金与节点",
        "focus_title": "最大资金池与临期焦点",
    },
}


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    """Select daily perspective (`movers` / `versus` / `spotlight`) with weekday + data triggers."""
    day = date.fromisoformat(str(data["market_date"]))
    events = list(data.get("events") or [])[:5]
    close_calls = [e for e in events if 0.40 <= float(e.get("probability", 0.0)) <= 0.60]
    has_big_mover = any(abs(float(e.get("delta_24h_pp") or 0.0)) >= 2.0 for e in events)

    wd = day.weekday()
    if wd in (0, 3):
        default_style = "movers" if has_big_mover else "spotlight"
    elif wd in (1, 4):
        default_style = "versus" if len(close_calls) >= 2 else ("movers" if has_big_mover else "spotlight")
    else:
        default_style = "spotlight"

    return video_utils.resolve_style(STYLES, default_style, override=override)


def _days_until(end_date_str: str | None, market_date_str: str) -> int | None:
    if not end_date_str:
        return None
    try:
        target = date.fromisoformat(str(end_date_str)[:10])
        base = date.fromisoformat(str(market_date_str)[:10])
        return (target - base).days
    except ValueError:
        return None


def view_model(data: dict[str, Any], *, style_override: str | int | None = None) -> dict[str, Any]:
    """Build the pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    market_date = str(data["market_date"])
    events = list(data["events"])[:5]
    by_id = {str(e.get("id")): e for e in events}
    summary = data.get("summary") or {}

    style, style_index = resolve_style(data, override=style_override)
    meta = STYLE_META[style]

    lead = by_id.get(str(summary.get("lead_event_id") or "")) or events[0]
    biggest_mover = by_id.get(str(summary.get("biggest_mover_id") or "")) or max(
        events, key=lambda e: (abs(float(e.get("delta_24h_pp") or 0.0)), float(e["volume_24hr"]))
    )
    hottest_volume = by_id.get(str(summary.get("hottest_volume_id") or "")) or max(
        events, key=lambda e: float(e["volume_24hr"])
    )

    normalized_events = []
    for idx, item in enumerate(events, start=1):
        prob_pct = float(item.get("probability_pct", float(item["probability"]) * 100.0))
        yes_pct = float(item["probability"]) * 100.0
        no_pct = 100.0 - yes_pct
        days_left = _days_until(item.get("end_date"), market_date)
        if days_left is not None and days_left >= 0:
            if days_left == 0:
                cd_label = "今日截止"
            elif days_left <= 90:
                cd_label = f"距截止 {days_left}天"
            else:
                cd_label = f"截止 {str(item.get('end_date'))[5:10]}"
        else:
            cd_label = "高热焦盘"
        normalized_events.append(
            {
                "id": str(item.get("id") or idx),
                "rank": int(item.get("rank") or idx),
                "category": str(item["category"]),
                "title_zh": str(item["title_zh"]),
                "probability_pct": prob_pct,
                "probability_label": str(item["probability_label"]),
                "yes_pct": yes_pct,
                "no_pct": no_pct,
                "no_probability_label": format_probability_pct(1.0 - float(item["probability"])),
                "is_close_call": 40.0 <= prob_pct <= 60.0,
                "delta_24h_pp": float(item.get("delta_24h_pp") or 0.0),
                "delta_label": str(item["delta_label"]),
                "delta_direction": str(item["delta_direction"]),
                "volume_24hr": float(item["volume_24hr"]),
                "volume_label": str(item["volume_label"]),
                "days_left": days_left,
                "countdown_label": cd_label,
            }
        )

    def _pick_norm(raw_item: dict[str, Any]) -> dict[str, Any]:
        for idx, e in enumerate(events):
            if e is raw_item or e.get("id") == raw_item.get("id"):
                return normalized_events[idx]
        return normalized_events[0]

    # Build perspective-specific ordering with graceful fallback to hot markets when sparse
    if style == "movers":
        has_moves = any(abs(e["delta_24h_pp"]) >= 0.5 for e in normalized_events)
        ordered = (
            sorted(normalized_events, key=lambda e: (-abs(e["delta_24h_pp"]), -e["volume_24hr"]))
            if has_moves
            else list(normalized_events)
        )
        perspective_fallback = not has_moves
    elif style == "versus":
        close = [e for e in normalized_events if e["is_close_call"]]
        rest = sorted(
            [e for e in normalized_events if not e["is_close_call"]],
            key=lambda e: (abs(e["probability_pct"] - 50.0), -e["volume_24hr"]),
        )
        close_sorted = sorted(close, key=lambda e: (abs(e["probability_pct"] - 50.0), -e["volume_24hr"]))
        ordered = close_sorted + rest
        perspective_fallback = len(close) < 2
    else:
        expiring = [e for e in normalized_events if e["days_left"] is not None and 0 <= e["days_left"] <= 90]
        others = [e for e in normalized_events if e not in expiring]
        expiring.sort(key=lambda e: (e["days_left"], -e["volume_24hr"]))
        others.sort(key=lambda e: -e["volume_24hr"])
        ordered = expiring + others
        perspective_fallback = len(expiring) == 0

    display_events = [dict(item, display_rank=i) for i, item in enumerate(ordered, start=1)]
    active_lead = display_events[0] if display_events else _pick_norm(lead)

    total_vol_label = str(summary.get("total_volume_label") or "").strip()
    if not total_vol_label:
        total_v = sum(float(e["volume_24hr"]) for e in events)
        total_vol_label = f"${total_v / 1_000_000:.1f}M" if total_v >= 1_000_000 else f"${total_v / 1_000:.0f}K"

    return {
        "durations": list(SCENE_SECONDS),
        "style": style,
        "style_index": style_index,
        "style_meta": meta,
        "perspective_fallback": perspective_fallback,
        "channel_name": str(data.get("channel_name") or "科技政经吐槽局"),
        "board_title": str(data.get("board_title") or "每日政经/科技 · 市场概率榜"),
        "source_disclaimer": str(
            data.get("source_disclaimer") or "Polymarket 实时预测市场 · 非投资建议"
        ),
        "date_label": date_label(market_date),
        "total_volume_label": total_vol_label,
        "lead": active_lead,
        "biggest_mover": _pick_norm(biggest_mover),
        "hottest_volume": _pick_norm(hottest_volume),
        "events": display_events,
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
    validate_input_data(data)
    events = list(data["events"])[:5]
    market_date = str(data["market_date"])
    day = date_label(market_date).split()[0]

    mover = max(
        events, key=lambda e: (abs(float(e.get("delta_24h_pp") or 0.0)), float(e["volume_24hr"]))
    )
    delta_bit = f"({mover['delta_label']})" if mover["delta_direction"] != "flat" else ""
    hook = f"{mover['title_zh']} {mover['probability_label']}{delta_bit}"
    suffix = f"｜每日政经科技概率榜｜{day} #Shorts"

    max_hook_len = MAX_YOUTUBE_TITLE_LENGTH - len(suffix)
    if max_hook_len < 1:
        title = suffix[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(hook) > max_hook_len:
        truncated = (
            hook[: max_hook_len - 1].rstrip("，、｜： ") + "…"
            if max_hook_len > 1
            else hook[:max_hook_len]
        )
        title = f"{truncated}{suffix}"
    else:
        title = f"{hook}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}")

    lines = [
        f"每日政经/科技 · 市场概率榜 | {market_date}",
        f"今日 Top {len(events)} 预测市场动态：",
        "",
    ]
    for item in events:
        lines.append(
            f"{item['rank']}. [{item['category']}] {item['title_zh']} — "
            f"概率 {item['probability_label']}（24h {item['delta_label']}）｜24h成交额 {item['volume_label']}"
        )
    lines.extend(
        [
            "",
            "你觉得哪项概率变化最意外？欢迎在评论区留下你的判断。",
            str(data.get("source_disclaimer") or "Polymarket 实时预测市场 · 非投资建议"),
            "",
            "#Shorts #Polymarket #科技 #政经 #AI #美联储 #预测市场",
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
    await page.goto(TEMPLATE.as_uri())
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '概率榜').then(f => f.length)")
    if errors or not fonts:
        raise RuntimeError(f"Short template failed to load: {errors or 'display font missing'}")
    problems = await page.evaluate("layout()")
    if problems:
        raise RuntimeError("Short layout check failed: " + "; ".join(problems))
    return page


async def _render_async(
    data: dict[str, Any],
    output_dir: Path,
    frames_dir: Path | None,
) -> list[Path]:
    model = view_model(data)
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
    parser = argparse.ArgumentParser(description="Render 16s 9:16 Short for tech-pol-odds.")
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
    last_track = history_store.last_published_music_track("tech-pol-odds", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="tech-pol-odds-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="tech-pol-odds", market_date=market_date,
            music_track=media_info["music_track"], privacy=privacy,
        )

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
