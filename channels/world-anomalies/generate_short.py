"""Render the 16-second 9:16 YouTube Short for world-anomalies ("世界异常档案 · 24 小时地球异常监控雷达").

Consumes standardized JSON produced by ``fetch_data.py``, builds a pure
presentation view model supporting graceful NASA EONET degradation (while
requiring USGS as mandatory primary signal), renders still cards and 480 JPEG
frames (30 fps x 16 s) via Playwright + ``templates/short.html``, verifies
YouTube Shorts safe-area/overlap invariants, encodes a BT.709 faststart MP4
with ``shared/video_utils.py`` (preferring
``shared/assets/audio/world_anomalies_16s.mp3`` and falling back to
``a_night_alone_16s.mp3``), and writes Chinese YouTube metadata
(``title_description.txt``).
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

CHANNEL_DIR = Path(__file__).resolve().parent
TEMPLATE = CHANNEL_DIR / "templates" / "short.html"

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (5.0, 6.0, 5.0)
DURATION_SECONDS = 16
CARD_NAMES = (
    "01_global_alert_radar.png",
    "02_seismic_top3_radar.png",
    "03_eonet_anomalies_cta.png",
)
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "world_anomalies_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "World Anomalies"

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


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

    eq = data.get("earthquakes")
    if not isinstance(eq, dict) or eq.get("available") is not True:
        raise ValueError("Input JSON is missing mandatory USGS earthquakes module")
    strongest = eq.get("strongest")
    if not isinstance(strongest, dict) or strongest.get("mag") is None:
        raise ValueError("Input JSON earthquakes module is missing strongest earthquake record")
    top_eq = eq.get("top_earthquakes")
    if not isinstance(top_eq, list) or len(top_eq) < 1:
        raise ValueError("Input JSON earthquakes module must include at least 1 top earthquake")


STYLES = ("contour", "volcanic", "bathymetry", "glacial", "obsidian")
STYLE_META: dict[str, dict[str, str]] = {
    "contour": {"name": "等高线橄榄绿", "badge": "FIELD SURVEY · 等高线", "en": "TOPO SURVEY"},
    "volcanic": {"name": "火山暗沙橘", "badge": "FIELD SURVEY · 火山砂", "en": "VOLCANIC ATLAS"},
    "bathymetry": {"name": "深海测绘蓝", "badge": "BATHYMETRY · 海沟测绘", "en": "TRENCH SONAR"},
    "glacial": {"name": "极地冰川银", "badge": "CRYOSPHERE · 极地冰川", "en": "POLAR SURVEY"},
    "obsidian": {"name": "地震指挥室红", "badge": "SEISMIC OPS · 指挥室", "en": "SEISMIC OPS"},
}


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    day = date.fromisoformat(str(data["market_date"]))
    return video_utils.resolve_style(STYLES, day.timetuple().tm_yday % len(STYLES), override=override)


def view_model(data: dict[str, Any], *, style_override: str | int | None = None) -> dict[str, Any]:
    """Build the pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    style, style_index = resolve_style(data, override=style_override)

    eq = data["earthquakes"]
    normalized_quakes: list[dict[str, Any]] = []
    for idx, q in enumerate(list(eq.get("top_earthquakes") or [])[:3], start=1):
        mag_f = float(q["mag"])
        normalized_quakes.append(
            {
                "rank": int(q.get("rank") or idx),
                "mag": mag_f,
                "mag_label": str(q.get("mag_label") or f"M{mag_f:.1f}"),
                "place": str(q.get("place") or ""),
                "place_zh": str(q.get("place_zh") or q.get("place") or "未知震中"),
                "depth_km": q.get("depth_km"),
                "depth_label": str(q.get("depth_label") or "未知"),
                "depth_class": str(q.get("depth_class") or "浅源"),
                "latitude": float(q.get("latitude") or 0.0),
                "longitude": float(q.get("longitude") or 0.0),
                "coords_label": str(q.get("coords_label") or "0.00°N, 0.00°E"),
                "time_short_label": str(q.get("time_short_label") or "24h内"),
                "age_label": str(q.get("age_label") or "24h内"),
            }
        )
    strongest = normalized_quakes[0]

    eonet_raw = data.get("eonet") if isinstance(data.get("eonet"), dict) else {}
    eonet_ok = bool(eonet_raw.get("available") is True and int(eonet_raw.get("total_tracked") or 0) >= 1)
    normalized_cats: list[dict[str, Any]] = []
    normalized_events: list[dict[str, Any]] = []
    if eonet_ok:
        for cat in list(eonet_raw.get("categories") or [])[:4]:
            normalized_cats.append(
                {
                    "id": str(cat.get("id") or ""),
                    "label_zh": str(cat.get("label_zh") or ""),
                    "short_zh": str(cat.get("short_zh") or cat.get("label_zh") or ""),
                    "label_en": str(cat.get("label_en") or ""),
                    "count": int(cat.get("count") or 0),
                }
            )
        for ev in list(eonet_raw.get("featured_events") or [])[:3]:
            normalized_events.append(
                {
                    "id": str(ev.get("id") or ""),
                    "title": str(ev.get("title") or ""),
                    "short_title": str(ev.get("short_title") or ev.get("title") or ""),
                    "category_id": str(ev.get("category_id") or ""),
                    "category_zh": str(ev.get("category_zh") or "自然异常"),
                    "latitude": float(ev.get("latitude") or 0.0),
                    "longitude": float(ev.get("longitude") or 0.0),
                    "coords_label": str(ev.get("coords_label") or "0.00°N, 0.00°E"),
                    "updated_label": str(ev.get("updated_label") or "近期活跃"),
                }
            )

    valid_modules = 1 + int(eonet_ok)
    module_status_label = (
        "ONLINE 2/2 · 全源同步"
        if valid_modules == 2
        else "USGS · 全球地震"
    )

    summary = data.get("summary") or {}
    headline = str(summary.get("headline") or "").strip()
    if not headline:
        parts = [
            f"最强 {strongest['mag_label']} ({eq.get('activity_level', '平稳')})",
            f"24h M4.5+ 共 {int(eq.get('m45_count') or 0)} 次",
        ]
        if eonet_ok:
            counts = eonet_raw.get("counts") or {}
            parts.append(
                f"火山{counts.get('volcanoes', 0)}·风暴{counts.get('severeStorms', 0)}·野火{counts.get('wildfires', 0)}"
            )
        headline = " · ".join(parts)

    return {
        "durations": list(SCENE_SECONDS),
        "style": style,
        "style_index": style_index,
        "style_meta": STYLE_META[style],
        "channel_name": str(data.get("channel_name") or "世界异常档案"),
        "board_title": str(data.get("board_title") or "24 小时地球异常监控雷达"),
        "source_disclaimer": str(data.get("source_disclaimer") or "数据来源：USGS / NASA EONET"),
        "date_label": date_label(str(data["market_date"])),
        "module_status_label": module_status_label,
        "headline": headline,
        "earthquakes": {
            "m45_count": int(eq.get("m45_count") or 0),
            "m5_count": int(eq.get("m5_count") or 0),
            "m6_count": int(eq.get("m6_count") or 0),
            "activity_level": str(eq.get("activity_level") or "平稳"),
            "activity_code": str(eq.get("activity_code") or "calm"),
            "activity_commentary": str(eq.get("activity_commentary") or "全球地壳活动持续监控中"),
            "strongest": strongest,
            "top_earthquakes": normalized_quakes,
            "magnitude_distribution": (
                [
                    {"label": "M < 4.5", "count": int(eq["total_all_magnitudes"]) - int(eq["m45_count"])},
                    {"label": "4.5 ≤ M < 6", "count": int(eq["m45_count"]) - int(eq["m6_count"])},
                    {"label": "M ≥ 6", "count": int(eq["m6_count"])},
                ] if all(eq.get(key) is not None for key in ("total_all_magnitudes", "m45_count", "m6_count"))
                and int(eq["total_all_magnitudes"]) >= int(eq["m45_count"]) >= int(eq["m6_count"]) >= 0
                else []
            ),
        },
        "eonet": {
            "available": eonet_ok,
            "total_tracked": int(eonet_raw.get("total_tracked") or 0) if eonet_ok else 0,
            "categories": normalized_cats,
            "featured_events": normalized_events,
        },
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
    """Build Chinese YouTube Shorts title (<= 100 chars) and structured description."""
    validate_input_data(data)
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)
    eq = data["earthquakes"]
    strongest = eq["strongest"]
    eonet = data.get("eonet") or {}

    hook_parts = [
        f"最强{strongest['mag_label']}({eq.get('activity_level', '平稳')})",
        f"M4.5+共{int(eq.get('m45_count') or 0)}次",
    ]
    if eonet.get("available"):
        c = eonet.get("counts") or {}
        hook_parts.append(
            f"火山{c.get('volcanoes', 0)}·野火{c.get('wildfires', 0)}·风暴{c.get('severeStorms', 0)}"
        )

    prefix = "24小时地球异常监控雷达｜"
    suffix = f"｜{day_short} #Shorts"
    hook = "·".join(hook_parts)
    max_hook_len = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)

    if max_hook_len < 4:
        title = f"24小时地球异常监控雷达｜{day_short} #Shorts"[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(hook) > max_hook_len:
        trimmed = hook[: max_hook_len - 1].rstrip("·，、｜： ") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{hook}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )

    lines = [
        f"世界异常档案 · 24 小时地球异常监控雷达 | {market_date}",
        "",
        f"1. 全球 24 小时地震监测（USGS）：M4.5+ 共 {int(eq.get('m45_count') or 0)} 次｜活跃等级：{eq.get('activity_level', '平稳')}",
        f"   今日最强：{strongest['mag_label']}｜{strongest['place_zh']}｜震源深度 {strongest['depth_label']}｜坐标 {strongest['coords_label']}",
    ]
    for q in list(eq.get("top_earthquakes") or [])[:3]:
        lines.append(
            f"   - [TOP {q.get('rank', '?')}] {q['mag_label']} · {q['place_zh']}｜"
            f"深度 {q['depth_label']}｜{q['coords_label']}"
        )

    if eonet.get("available"):
        c = eonet.get("counts") or {}
        lines.append(
            "2. 全球活跃自然异常（NASA EONET v3）："
            f"活跃火山 {c.get('volcanoes', 0)}｜特大野火 {c.get('wildfires', 0)}｜"
            f"极端风暴 {c.get('severeStorms', 0)}｜海冰/冰山异常 {c.get('seaLakeIce', 0)}"
        )
        for ev in list(eonet.get("featured_events") or [])[:3]:
            lines.append(
                f"   - [{ev['category_zh']}] {ev['short_title']}｜坐标 {ev['coords_label']}（更新 {ev['updated_label']}）"
            )

    lines.extend(
        [
            "",
            "你所在的城市今天有震感或异常天气吗？欢迎在评论区报坐标！",
            "关注「世界异常档案」，每日 16 秒同步全球地震与自然异常监控雷达。",
            str(data.get("source_disclaimer") or "数据来源：USGS / NASA EONET"),
            "",
            "#Shorts #世界异常档案 #地震监测 #全球地震 #火山 #极端天气 #地球异常 #USGS #NASA",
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
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '世界异常档案').then(f => f.length)")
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
    parser = argparse.ArgumentParser(
        description="Render 16s 9:16 Short for world-anomalies (世界异常档案)."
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
    try:
        validate_input_data(data)
    except ValueError as exc:
        print(f"ERROR: skipping render and upload: {exc}", file=sys.stderr)
        return 1

    market_date = str(data["market_date"])
    live_render = data.get("source_mode") != "demo"
    privacy = history_store.music_privacy()
    last_track = history_store.last_published_music_track("world-anomalies", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="world-anomalies-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="world-anomalies", market_date=market_date,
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
