"""Render the 16-second 9:16 YouTube Short for space-archive ("宇宙档案 · 今日宇宙态势雷达").

Consumes standardized JSON produced by ``fetch_data.py``, builds a pure
presentation view model supporting graceful single-module degradation, renders
still cards and 480 JPEG frames (30 fps x 16 s) via Playwright +
``templates/short.html``, verifies YouTube Shorts safe-area/overlap invariants,
encodes a BT.709 faststart MP4 with ``shared/video_utils.py`` (preferring
``shared/assets/audio/space_archive_16s.mp3`` and falling back to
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
SCENE_SECONDS = (5.0, 6.5, 4.5)
DURATION_SECONDS = 16
CARD_NAMES = (
    "01_radar_overview.png",
    "02_solar_launch_telemetry.png",
    "03_asteroid_cta.png",
)
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "space_archive_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Space Archive"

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

    solar = data.get("solar_weather")
    if not isinstance(solar, dict) or solar.get("available") is not True:
        raise ValueError("Input JSON is missing mandatory NOAA solar_weather module")
    if solar.get("kp") is None or not str(solar.get("storm_label") or "").strip():
        raise ValueError("Input JSON solar_weather is missing kp or storm_label")

    launches = data.get("launches")
    asteroid = data.get("asteroid")
    launches_ok = bool(
        isinstance(launches, dict)
        and launches.get("available") is True
        and isinstance(launches.get("missions"), list)
        and len(launches["missions"]) >= 1
    )
    asteroid_ok = bool(
        isinstance(asteroid, dict)
        and asteroid.get("available") is True
        and isinstance(asteroid.get("closest"), dict)
        and (asteroid.get("closest") or {}).get("distance_ld") is not None
    )
    valid_modules = 1 + int(launches_ok) + int(asteroid_ok)
    if valid_modules < 2:
        raise ValueError(
            f"Input JSON fails minimum module requirement: only {valid_modules}/3 modules valid (need >= 2)"
        )


STYLES = ("starlight", "corona", "aurora", "nebula", "blueprint")
STYLE_META: dict[str, dict[str, str]] = {
    "starlight": {"name": "深空星夜银", "badge": "OBSERVATORY · 星夜银", "en": "OBSERVATORY"},
    "corona": {"name": "日冕暗金", "badge": "OBSERVATORY · 日冕金", "en": "SOLAR CORONA"},
    "aurora": {"name": "极光磁层青", "badge": "AURORA · 极光青", "en": "MAGNETOSPHERE"},
    "nebula": {"name": "深空星云紫", "badge": "DEEP FIELD · 星云紫", "en": "DEEP FIELD"},
    "blueprint": {"name": "轨道蓝图青", "badge": "ORBITAL SPEC · 蓝图", "en": "ORBITAL SPEC"},
}


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    day = date.fromisoformat(str(data["market_date"]))
    return video_utils.resolve_style(STYLES, day.timetuple().tm_yday % len(STYLES), override=override)


def view_model(data: dict[str, Any], *, style_override: str | int | None = None) -> dict[str, Any]:
    """Build the pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    style, style_index = resolve_style(data, override=style_override)

    solar = data["solar_weather"]
    sw_obj = solar.get("solar_wind") if isinstance(solar.get("solar_wind"), dict) else None
    if sw_obj and sw_obj.get("speed_km_s") is not None:
        wind_label = str(sw_obj.get("speed_label") or f"{int(round(float(sw_obj['speed_km_s'])))} km/s")
        wind_speed_val = float(sw_obj["speed_km_s"])
        wind_delta_label = str(sw_obj.get("delta_24h_label") or "").strip()
        wind_delta_badge = str(sw_obj.get("delta_24h_badge") or "").strip()
        wind_trend_direction = str(sw_obj.get("trend_direction") or "").strip()
        wind_parts: list[str] = []
        if wind_delta_badge:
            wind_parts.append(wind_delta_badge)
        wind_parts.append(str(sw_obj.get("speed_level") or "太阳风实时"))
        if sw_obj.get("density_label"):
            wind_parts.append(f"质子密度 {sw_obj['density_label']}")
        wind_meta = " · ".join(wind_parts)
    else:
        wind_label = "暂缺"
        wind_speed_val = None
        wind_delta_label = ""
        wind_delta_badge = ""
        wind_trend_direction = ""
        wind_meta = "地磁活动以 Kp 指数为准"

    kp_delta_label = str(solar.get("kp_delta_label") or "").strip()
    kp_delta_badge = str(solar.get("kp_delta_badge") or "").strip()
    peak_24h_kp_label = str(
        solar.get("peak_24h_kp_label") or solar.get("kp_label") or f"{float(solar['kp']):.1f}"
    )
    if kp_delta_badge:
        s2_kp_sub_label = f"峰值 Kp {peak_24h_kp_label} · {kp_delta_badge}"
    else:
        s2_kp_sub_label = f"24h 峰值 Kp {peak_24h_kp_label}"

    xray_obj = solar.get("xray_flare") if isinstance(solar.get("xray_flare"), dict) else None
    xray_available = bool(xray_obj and xray_obj.get("available") is True)
    xray_peak_class = str(xray_obj.get("peak_class") or "").strip() if xray_available else ""
    xray_short_label = str(xray_obj.get("short_label") or "").strip() if xray_available else ""
    xray_display_label = str(xray_obj.get("display_label") or "").strip() if xray_available else ""
    xray_scale_letter = str(xray_obj.get("scale_letter") or "").strip() if xray_available else ""

    storm_label = str(solar["storm_label"])
    aurora_status = str(solar.get("aurora_status") or "极光监测")
    solar_header_chip = f"NOAA · {xray_short_label}" if xray_short_label else "NOAA SWPC"
    s2_header_chip = (
        f"{storm_label} · {xray_short_label}"
        if xray_short_label
        else f"{storm_label} · {aurora_status}"
    )

    recent_kp = []
    for item in (solar.get("recent_kp") or [])[-8:]:
        if not isinstance(item, dict) or item.get("kp") is None:
            continue
        kp_f = float(item["kp"])
        recent_kp.append(
            {
                "kp": kp_f,
                "kp_label": str(item.get("kp_label") or f"{kp_f:.1f}"),
                "severity": int(item.get("severity") or 0),
                "time_tag": str(item.get("time_tag") or ""),
            }
        )
    if not recent_kp:
        recent_kp = [
            {
                "kp": float(solar["kp"]),
                "kp_label": str(solar.get("kp_label") or f"{float(solar['kp']):.1f}"),
                "severity": int(solar.get("severity") or 0),
                "time_tag": str(solar.get("time_tag") or ""),
            }
        ]

    launches_raw = data.get("launches") if isinstance(data.get("launches"), dict) else {}
    launches_ok = bool(launches_raw.get("available") is True and launches_raw.get("missions"))
    normalized_missions: list[dict[str, Any]] = []
    if launches_ok:
        for item in list(launches_raw.get("missions") or [])[:2]:
            normalized_missions.append(
                {
                    "name": str(item.get("name") or ""),
                    "short_name": str(item.get("short_name") or item.get("name") or ""),
                    "vehicle": str(item.get("vehicle") or "轨道火箭"),
                    "agency": str(item.get("agency") or "国际航天"),
                    "countdown_label": str(item.get("countdown_label") or item.get("date_label") or "待定"),
                    "date_label": str(item.get("date_label") or ""),
                    "net_short_label": str(item.get("net_short_label") or ""),
                    "status_abbrev": str(item.get("status_abbrev") or "TBC"),
                    "status_zh": str(item.get("status_zh") or "计划发射"),
                }
            )

    asteroid_raw = data.get("asteroid") if isinstance(data.get("asteroid"), dict) else {}
    asteroid_ok = bool(asteroid_raw.get("available") is True and isinstance(asteroid_raw.get("closest"), dict))
    normalized_approaches: list[dict[str, Any]] = []
    if asteroid_ok:
        raw_approaches = list(asteroid_raw.get("approaches") or [asteroid_raw["closest"]])[:3]
        for item in raw_approaches:
            dist_au = float(item.get("distance_au") or 0.0)
            dist_ld = float(item.get("distance_ld") or 0.0)
            full_time = str(item.get("approach_time_label") or "近期窗口")
            short_time = full_time.replace(" UTC", "")
            normalized_approaches.append(
                {
                    "designation": str(item.get("designation") or "NEO"),
                    "distance_au": dist_au,
                    "distance_au_label": f"{dist_au:.4f} AU" if dist_au > 0 else "--",
                    "distance_ld": dist_ld,
                    "distance_ld_label": str(item.get("distance_ld_label") or f"{dist_ld:.2f} LD"),
                    "distance_km_label": str(item.get("distance_km_label") or "--"),
                    "velocity_label": str(item.get("velocity_label") or "--"),
                    "approach_time_label": full_time,
                    "approach_short_time": short_time,
                    "proximity_level": str(item.get("proximity_level") or "near"),
                    "proximity_tag": str(item.get("proximity_tag") or "近地安全飞掠"),
                    "is_within_24h": bool(item.get("is_within_24h")),
                }
            )

    weekly_approach_count = (
        int(asteroid_raw.get("weekly_approach_count") or len(normalized_approaches))
        if normalized_approaches
        else 0
    )
    weekly_count_label = (
        str(asteroid_raw.get("weekly_count_label") or f"本周 {weekly_approach_count} 颗近地飞掠")
        if normalized_approaches
        else ""
    )
    fallback_to_7d = bool(asteroid_raw.get("fallback_to_7d"))
    window_days = int(asteroid_raw.get("window_days") or (7 if fallback_to_7d else 2))
    window_tag = "7D FALLBACK NEO" if fallback_to_7d else "48H PRIORITY NEO"
    ast_kicker_label = (
        f"{window_tag} · {weekly_count_label}" if weekly_count_label else "CLOSEST NEO TARGET"
    )
    ast_others_head_label = (
        f"{weekly_count_label} · 备选监测目标"
        if weekly_count_label
        else "UPCOMING CLOSE APPROACHES · 未来 7 日备选监测目标"
    )

    valid_modules = 1 + int(bool(normalized_missions)) + int(bool(normalized_approaches))
    module_status_label = (
        f"ONLINE {valid_modules}/3 · 全模块在线"
        if valid_modules == 3
        else "NOAA · 地磁监测"
    )

    summary = data.get("summary") or {}
    headline = str(summary.get("headline") or "").strip()
    if not headline:
        parts = [f"地磁 {storm_label} (Kp {solar.get('kp_label', solar['kp'])})"]
        if normalized_missions:
            parts.append(f"发射 {normalized_missions[0]['countdown_label']}")
        if normalized_approaches:
            parts.append(f"最近飞掠 {normalized_approaches[0]['distance_ld_label']}")
        headline = " · ".join(parts)

    return {
        "durations": list(SCENE_SECONDS),
        "style": style,
        "style_index": style_index,
        "style_meta": STYLE_META[style],
        "channel_name": str(data.get("channel_name") or "宇宙档案"),
        "board_title": str(data.get("board_title") or "今日宇宙态势雷达"),
        "source_disclaimer": str(
            data.get("source_disclaimer") or "数据来源：NOAA SWPC · Launch Library 2.3 · NASA/JPL SBDB"
        ),
        "date_label": date_label(str(data["market_date"])),
        "module_status_label": module_status_label,
        "headline": headline,
        "solar_weather": {
            "kp": float(solar["kp"]),
            "kp_label": str(solar.get("kp_label") or f"{float(solar['kp']):.1f}"),
            "peak_24h_kp_label": peak_24h_kp_label,
            "kp_delta_label": kp_delta_label,
            "kp_delta_badge": kp_delta_badge,
            "s2_kp_sub_label": s2_kp_sub_label,
            "storm_level": str(solar.get("storm_level") or "G0"),
            "storm_label": storm_label,
            "severity": int(solar.get("severity") or 0),
            "aurora_status": aurora_status,
            "aurora_commentary": str(solar.get("aurora_commentary") or "地磁环境持续监测中"),
            "header_chip": solar_header_chip,
            "s2_header_chip": s2_header_chip,
            "solar_wind_km_s": wind_speed_val,
            "solar_wind_label": wind_label,
            "solar_wind_delta_label": wind_delta_label,
            "solar_wind_delta_badge": wind_delta_badge,
            "solar_wind_trend_direction": wind_trend_direction,
            "solar_wind_meta": wind_meta,
            "xray_flare_available": xray_available,
            "xray_flare_class": xray_peak_class,
            "xray_flare_short": xray_short_label,
            "xray_flare_display": xray_display_label,
            "xray_flare_letter": xray_scale_letter,
            "recent_kp": recent_kp,
        },
        "launches": {
            "available": bool(normalized_missions),
            "primary": normalized_missions[0] if normalized_missions else None,
            "missions": normalized_missions,
        },
        "asteroid": {
            "available": bool(normalized_approaches),
            "closest": normalized_approaches[0] if normalized_approaches else None,
            "approaches": normalized_approaches,
            "window_days": window_days,
            "fallback_to_7d": fallback_to_7d,
            "weekly_approach_count": weekly_approach_count,
            "weekly_count_label": weekly_count_label,
            "kicker_label": ast_kicker_label,
            "others_head_label": ast_others_head_label,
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
    solar = data["solar_weather"]
    launches = data.get("launches") or {}
    asteroid = data.get("asteroid") or {}

    hook_parts = [f"地磁{solar['storm_label'].replace(' ', '')}(Kp {solar.get('kp_label', solar['kp'])})"]
    if launches.get("available") and launches.get("primary"):
        p = launches["primary"]
        hook_parts.append(f"{p['agency']}发射{p['countdown_label']}")
    if asteroid.get("available") and asteroid.get("closest"):
        c = asteroid["closest"]
        hook_parts.append(f"小行星{c['distance_ld_label']}飞掠")

    prefix = "今日宇宙态势雷达｜"
    suffix = f"｜{day_short} #Shorts"
    hook = "·".join(hook_parts)
    max_hook_len = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)

    if max_hook_len < 4:
        title = f"今日宇宙态势雷达｜{day_short} #Shorts"[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(hook) > max_hook_len:
        trimmed = hook[: max_hook_len - 1].rstrip("·，、｜： ") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{hook}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )

    sw_obj = solar.get("solar_wind") if isinstance(solar.get("solar_wind"), dict) else None
    wind_text = sw_obj.get("speed_label", "暂缺") if sw_obj else "暂缺"
    if sw_obj and sw_obj.get("delta_24h_badge"):
        wind_text = f"{wind_text}（{sw_obj['delta_24h_badge']}）"

    solar_line_parts = [
        f"Kp {solar.get('kp_label', solar['kp'])}",
        str(solar["storm_label"]),
        f"实时太阳风 {wind_text}",
    ]
    xray_obj = solar.get("xray_flare") if isinstance(solar.get("xray_flare"), dict) else None
    if xray_obj and xray_obj.get("available"):
        solar_line_parts.append(f"24h X射线 {xray_obj.get('peak_class') or xray_obj.get('display_label') or '平静'}")

    lines = [
        f"宇宙档案 · 今日宇宙态势雷达 | {market_date}",
        "",
        f"1. 太阳风暴 & 极光指数（NOAA SWPC）：{'｜'.join(solar_line_parts)}",
        f"   极光研判：{solar.get('aurora_commentary', '')}",
    ]

    if launches.get("available") and launches.get("missions"):
        lines.append("2. 全球火箭发射倒计时（Launch Library 2.3）：")
        for idx, m in enumerate(launches["missions"][:2], start=1):
            lines.append(
                f"   - [{idx}] {m['name']}（{m['agency']}）｜倒计时 {m['countdown_label']}｜{m['net_short_label']}"
            )

    if asteroid.get("available") and asteroid.get("closest"):
        c = asteroid["closest"]
        weekly_note = f"｜{asteroid['weekly_count_label']}" if asteroid.get("weekly_count_label") else ""
        lines.append(
            f"{3 if launches.get('missions') else 2}. 近地小行星最近飞掠（NASA/JPL SBDB）：{c['designation']}｜"
            f"距离 {c['distance_ld_label']}（约 {c['distance_km_label']}）｜"
            f"相对速度 {c['velocity_label']}｜{c['proximity_tag']}{weekly_note}"
        )

    lines.extend(
        [
            "",
            "今晚你所在的城市能看到极光吗？欢迎在评论区报坐标！",
            "关注「宇宙档案」，每日 16 秒同步深空态势雷达。",
            str(data.get("source_disclaimer") or "数据来源：NOAA SWPC · Launch Library 2.3 · NASA/JPL SBDB"),
            "",
            "#Shorts #宇宙档案 #太阳风暴 #极光 #火箭发射 #小行星 #天文 #航天",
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
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '宇宙档案').then(f => f.length)")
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
    parser = argparse.ArgumentParser(description="Render 16s 9:16 Short for space-archive (宇宙档案).")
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
    last_track = history_store.last_published_music_track("space-archive", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="space-archive-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="space-archive", market_date=market_date,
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
