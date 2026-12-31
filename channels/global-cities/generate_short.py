"""Render the 16-second 9:16 YouTube Short for global-cities ("全球城市档案 · 今日全球城市极温 & 空气质量红黑榜").

Consumes standardized JSON produced by ``fetch_data.py``, builds a pure
presentation view model for the editorial geographic atlas template, renders
still cards and 480 JPEG frames (30 fps x 16 s) via Playwright +
``templates/short.html``, verifies YouTube Shorts safe-area/overlap invariants,
encodes a BT.709 faststart MP4 with ``shared/video_utils.py`` (preferring
``shared/assets/audio/global_cities_16s.mp3`` and falling back to
``a_night_alone_16s.mp3``), and writes Chinese YouTube metadata
(``title_description.txt``) with mandatory ``Data: Open-Meteo (CC BY 4.0)``
attribution.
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
SCENE_SECONDS = (5.0, 5.5, 5.5)
DURATION_SECONDS = 16
CARD_NAMES = (
    "01_atlas_dual_overview.png",
    "02_thermal_extremes_top3.png",
    "03_air_quality_board_cta.png",
)
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"

DATA_ATTRIBUTION = "Data: Open-Meteo (CC BY 4.0)"
PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "global_cities_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Global Cities"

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
    if (not isinstance(gate, dict) or gate.get("status") != "pass"
            or not 0.8 <= float(gate.get("both_coverage", 0)) <= 1):
        raise ValueError("Input JSON quality gate did not pass")
    required = {"mon": (), "tue": ("cooling", "warming"), "wed": (), "thu": ("range",),
                "fri": (), "sat": ("wind", "rain"), "sun": ("comfort",)}
    slot = data.get("slot")
    if slot not in required or set(data.get("features", {})) != set(required[slot]):
        raise ValueError("Invalid weekly edition")

    temp = data.get("temperature_extremes")
    if not isinstance(temp, dict):
        raise ValueError("Input JSON is missing temperature_extremes section")
    for key in ("hottest_top3", "coldest_top3"):
        items = temp.get(key)
        if not isinstance(items, list) or len(items) < 3:
            raise ValueError(f"Input JSON temperature_extremes.{key} must contain 3 cities")
        for idx, item in enumerate(items[:3], start=1):
            if not isinstance(item, dict) or item.get("temperature_c") is None:
                raise ValueError(f"Invalid city entry in temperature_extremes.{key}[{idx - 1}]")

    air = data.get("air_quality_board")
    if not isinstance(air, dict):
        raise ValueError("Input JSON is missing air_quality_board section")
    for key in ("cleanest_top3", "polluted_top3"):
        items = air.get(key)
        if not isinstance(items, list) or len(items) < 3:
            raise ValueError(f"Input JSON air_quality_board.{key} must contain 3 cities")
        for idx, item in enumerate(items[:3], start=1):
            if not isinstance(item, dict) or item.get("us_aqi") is None:
                raise ValueError(f"Invalid city entry in air_quality_board.{key}[{idx - 1}]")


def _normalize_temp_city(item: dict[str, Any], default_rank: int) -> dict[str, Any]:
    temp_val = float(item["temperature_c"])
    sign = "+" if temp_val > 0 else ""
    temp_label = str(item.get("temperature_label") or f"{sign}{temp_val:.1f}°C")
    return {
        "badge": item.get("badge", ""),
        "rank": int(item.get("rank") or default_rank),
        "id": str(item.get("id") or f"city-{default_rank}"),
        "name_zh": str(item.get("name_zh") or "未知城市"),
        "name_en": str(item.get("name_en") or ""),
        "country_zh": str(item.get("country_zh") or ""),
        "continent": str(item.get("continent") or ""),
        "region": str(item.get("region") or item.get("continent") or ""),
        "latitude": float(item.get("latitude") or 0.0),
        "longitude": float(item.get("longitude") or 0.0),
        "coords_label": str(item.get("coords_label") or "0.00°N, 0.00°E"),
        "temperature_c": round(temp_val, 1),
        "temperature_label": temp_label,
        "weather_label_zh": str(item.get("weather_label_zh") or "预报"),
        "weather_icon": str(item.get("weather_icon") or "unknown"),
    }


def _normalize_aqi_city(item: dict[str, Any], default_rank: int) -> dict[str, Any]:
    aqi_val = int(round(float(item["us_aqi"])))
    pm25_raw = item.get("pm2_5")
    pm25_val = round(float(pm25_raw), 1) if pm25_raw is not None else None
    pm25_label = str(
        item.get("pm2_5_label") or (f"{pm25_val:.1f} μg/m³" if pm25_val is not None else "—")
    )
    return {
        "badge": item.get("badge", ""),
        "rank": int(item.get("rank") or default_rank),
        "id": str(item.get("id") or f"city-{default_rank}"),
        "name_zh": str(item.get("name_zh") or "未知城市"),
        "name_en": str(item.get("name_en") or ""),
        "country_zh": str(item.get("country_zh") or ""),
        "continent": str(item.get("continent") or ""),
        "region": str(item.get("region") or item.get("continent") or ""),
        "latitude": float(item.get("latitude") or 0.0),
        "longitude": float(item.get("longitude") or 0.0),
        "coords_label": str(item.get("coords_label") or "0.00°N, 0.00°E"),
        "us_aqi": aqi_val,
        "aqi_label": str(item.get("aqi_label") or f"AQI {aqi_val}"),
        "pm2_5": pm25_val,
        "pm2_5_label": pm25_label,
        "aqi_level": str(item.get("aqi_level") or "良"),
        "aqi_code": str(item.get("aqi_code") or "moderate"),
        "aqi_tier": int(item.get("aqi_tier") or 2),
        "temperature_label": str(item.get("temperature_label") or "—"),
    }


def _ensure_cc_by_attribution(raw: str | None) -> str:
    text = str(raw or "").strip()
    if DATA_ATTRIBUTION in text:
        return text
    if not text:
        return DATA_ATTRIBUTION
    return f"{DATA_ATTRIBUTION} · {text}"


def feature_groups(data):
    # Label, accent, primary value, secondary comparison
    formats = {
        "cooling": ("降温最猛", "#7dd3fc", "{delta_c:+.1f}°C", "{yesterday_high_c:.1f} → {high_c:.1f}°C"),
        "warming": ("升温最猛", "#fb923c", "{delta_c:+.1f}°C", "{yesterday_high_c:.1f} → {high_c:.1f}°C"),
        "range": ("昼夜温差", "#fbbf24", "{range_c:.1f}°C", "{low_c:.1f} 至 {high_c:.1f}°C"),
        "wind": ("最大风速", "#67e8f9", "{wind_kmh:.1f} km/h", "离地 10 米"),
        "rain": ("全天降水", "#a5b4fc", "{rain_mm:.1f} mm", "当地日累计"),
        "comfort": ("宜居舒适", "#34d399", "{high_c:.1f}°C", "US AQI {us_aqi}"),
    }
    groups = []
    for key, items in data["features"].items():
        label, color, value, detail = formats[key]
        if key == "comfort" and (data.get("comfort_rule") or {}).get("relaxed"):
            label += "（放宽）"
        groups.append(dict(label=label, color=color, rows=[
            dict(city=r["name_zh"], country=r["country_zh"], value=value.format(**r),
                 detail=detail.format(**r), coords=r["coords_label"]) for r in items
        ]))
    return groups


STYLES = ("extremes", "range", "shift")
STYLE_META: dict[str, dict[str, str]] = {
    "extremes": {
        "name": "烈焰橙红",
        "badge": "极温图鉴",
        "edition_en": "EXTREMES ATLAS",
    },
    "range": {
        "name": "极寒冰蓝",
        "badge": "昼夜温差",
        "edition_en": "DIURNAL RANGE",
    },
    "shift": {
        "name": "温差紫青",
        "badge": "骤变雷达",
        "edition_en": "24H SHIFT RADAR",
    },
}


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    """Rotate 3 global-cities perspectives (`extremes` / `range` / `shift`) by weekday/slot or STYLE_OVERRIDE."""
    slot = str(data.get("slot") or "").strip().lower()
    if slot in ("thu", "sun"):
        default_style = "range"
    elif slot in ("tue", "sat"):
        default_style = "shift"
    else:
        default_style = "extremes"
    return video_utils.resolve_style(STYLES, default_style, override=override)


def _build_perspectives_vm(
    data: dict[str, Any],
    hottest_top3: list[dict[str, Any]],
    coldest_top3: list[dict[str, Any]],
) -> dict[str, Any]:
    raw_p = data.get("perspectives") if isinstance(data.get("perspectives"), dict) else {}

    # 1) Diurnal range Top 5 (fallback to slot features['range'] or thermal poles)
    raw_range = raw_p.get("diurnal_range_top5") or (data.get("features") or {}).get("range") or []
    range_rows = [
        {
            "city": str(r.get("name_zh") or "未知城市"),
            "country": str(r.get("country_zh") or ""),
            "coords": str(r.get("coords_label") or ""),
            "value": f"{float(r['range_c']):.1f}°C",
            "detail": f"{float(r['low_c']):.1f} 至 {float(r['high_c']):.1f}°C",
        }
        for r in raw_range[:5]
        if r.get("range_c") is not None
    ]
    if not range_rows:
        for c in (hottest_top3 + coldest_top3)[:5]:
            range_rows.append(
                {
                    "city": c["name_zh"],
                    "country": c["country_zh"],
                    "coords": c["coords_label"],
                    "value": c["temperature_label"],
                    "detail": f"{c['region']} · {c['weather_label_zh']}",
                }
            )
    range_group = {"label": "今日最大昼夜温差 TOP 5", "color": "#38bdf8", "rows": range_rows}

    # 2) 24h snapshot shift (cooling/warming vs yesterday snapshot)
    shift_raw = raw_p.get("shift_24h") if isinstance(raw_p.get("shift_24h"), dict) else {}
    has_snap_shift = bool(shift_raw.get("has_snapshot")) and bool(shift_raw.get("cooling_top3")) and bool(shift_raw.get("warming_top3"))
    shift_groups: list[dict[str, Any]] = []
    if has_snap_shift:
        for key, label, color in (
            ("cooling_top3", "24h 骤冷最猛", "#38bdf8"),
            ("warming_top3", "24h 骤热最猛", "#c084fc"),
        ):
            shift_groups.append(
                {
                    "label": label,
                    "color": color,
                    "rows": [
                        {
                            "city": str(r["name_zh"]),
                            "country": str(r["country_zh"]),
                            "coords": str(r.get("coords_label") or ""),
                            "value": f"{float(r['delta_c']):+.1f}°C",
                            "detail": f"昨 {float(r['yesterday_high_c']):.1f} → 今 {float(r['high_c']):.1f}°C",
                        }
                        for r in shift_raw.get(key, [])[:3]
                    ],
                }
            )

    # 3) 6-Continent representative extremes fallback
    raw_cont = raw_p.get("continent_extremes") or []
    continent_rows = [
        {
            "continent": str(r.get("continent") or ""),
            "city": str(r.get("name_zh") or ""),
            "country": str(r.get("country_zh") or ""),
            "coords": str(r.get("coords_label") or ""),
            "tag": str(r.get("extreme_tag") or "代表极值"),
            "value": str(r.get("temperature_label") or f"{float(r.get('temperature_c', 0)):+.1f}°C"),
            "detail": f"昼夜差 {float(r.get('range_c') or 0):.1f}°C · AQI {int(r.get('us_aqi') or 0)}",
        }
        for r in raw_cont[:6]
    ]
    if not continent_rows:
        seen_cont: set[str] = set()
        for c in hottest_top3 + coldest_top3:
            cont = c.get("continent") or c.get("region") or "全球"
            if cont in seen_cont:
                continue
            seen_cont.add(cont)
            continent_rows.append(
                {
                    "continent": cont,
                    "city": c["name_zh"],
                    "country": c["country_zh"],
                    "coords": c["coords_label"],
                    "tag": "极温代表",
                    "value": c["temperature_label"],
                    "detail": c["weather_label_zh"],
                }
            )

    return {
        "range_group": range_group,
        "shift_has_snapshot": has_snap_shift,
        "shift_prev_date": str(shift_raw.get("previous_date") or ""),
        "shift_groups": shift_groups,
        "continent_rows": continent_rows,
    }


def view_model(data: dict[str, Any], *, style_override: str | int | None = None) -> dict[str, Any]:
    """Build the pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)

    style, style_index = resolve_style(data, override=style_override)
    explicit_override = bool(
        (style_override is not None and str(style_override).strip())
        or os.environ.get("STYLE_OVERRIDE", "").strip()
    )

    temp = data["temperature_extremes"]
    air = data["air_quality_board"]
    gate = data.get("quality_gate") or {}
    pool = data.get("city_pool") or {}
    summary = data.get("summary") or {}

    hottest_top3 = [
        _normalize_temp_city(item, idx)
        for idx, item in enumerate(list(temp["hottest_top3"])[:3], start=1)
    ]
    coldest_top3 = [
        _normalize_temp_city(item, idx)
        for idx, item in enumerate(list(temp["coldest_top3"])[:3], start=1)
    ]
    cleanest_top3 = [
        _normalize_aqi_city(item, idx)
        for idx, item in enumerate(list(air["cleanest_top3"])[:3], start=1)
    ]
    polluted_top3 = [
        _normalize_aqi_city(item, idx)
        for idx, item in enumerate(list(air["polluted_top3"])[:3], start=1)
    ]

    spread_c = round(
        float(
            temp.get("spread_c")
            if temp.get("spread_c") is not None
            else hottest_top3[0]["temperature_c"] - coldest_top3[0]["temperature_c"]
        ),
        1,
    )
    mean_c = float(temp.get("mean_c") if temp.get("mean_c") is not None else 0.0)
    mean_sign = "+" if mean_c > 0 else ""
    mean_label = str(temp.get("mean_label") or f"{mean_sign}{mean_c:.1f}°C")

    total_cities = int(pool["total_cities"])
    distinct_countries = int(pool.get("distinct_countries") or 0)
    valid_both = int(gate.get("valid_both_count") or total_cities)
    coverage_pct = int(round(float(gate.get("both_coverage") or (valid_both / max(1, total_cities))) * 100))

    attribution = _ensure_cc_by_attribution(
        data.get("data_attribution") or data.get("source_disclaimer")
    )

    headline = str(summary.get("headline") or "").strip()
    if not headline:
        headline = (
            f"最热 {hottest_top3[0]['name_zh']} {hottest_top3[0]['temperature_label']} · "
            f"最冷 {coldest_top3[0]['name_zh']} {coldest_top3[0]['temperature_label']} · "
            f"最净 {cleanest_top3[0]['name_zh']} AQI {cleanest_top3[0]['us_aqi']} · "
            f"最差 {polluted_top3[0]['name_zh']} AQI {polluted_top3[0]['us_aqi']}"
        )

    rule_badge = (
        f"{distinct_countries} 国 · 同国限 1 城"
        if distinct_countries > 0
        else "TOP 3 同国限 1 城"
    )
    perspectives_vm = _build_perspectives_vm(data, hottest_top3, coldest_top3)

    return {
        "durations": list(SCENE_SECONDS),
        "style": style,
        "style_index": style_index,
        "style_meta": STYLE_META[style],
        "explicit_style_override": explicit_override,
        "perspectives": perspectives_vm,
        "slot": data["slot"],
        "groups": feature_groups(data),
        "comfort_note": (
            "放宽口径：最高温 16–28°C · US AQI ≤ 50 · 近14天入选者跳过"
            if (data.get("comfort_rule") or {}).get("relaxed") else
            "最高温 18–26°C · US AQI ≤ 35 · 近14天入选者跳过"
        ),
        "demo": data["source_mode"] == "demo",
        "channel_name": str(data.get("channel_name") or "全球城市档案"),
        "board_title": str(data.get("board_title") or "今日全球城市极温 & 空气质量红黑榜"),
        "data_attribution": attribution,
        "footer_left": f"{attribution} · {total_cities} 城 · 当地日预报",
        "coverage_label": f"SYNC {valid_both}/{gate['total_cities']} · {coverage_pct}%",
        "rule_badge": rule_badge,
        "date_label": date_label(str(data["market_date"])),
        "total_cities": total_cities,
        "distinct_countries": distinct_countries,
        "headline": headline,
        "temperature_extremes": {
            "hottest_top3": hottest_top3,
            "coldest_top3": coldest_top3,
            "spread_c": spread_c,
            "spread_label": str(temp.get("spread_label") or f"{spread_c:.1f}°C"),
            "mean_c": round(mean_c, 1),
            "mean_label": mean_label,
            "valid_cities": int(temp.get("valid_cities") or total_cities),
        },
        "air_quality_board": {
            "cleanest_top3": cleanest_top3,
            "polluted_top3": polluted_top3,
            "mean_us_aqi": round(float(air.get("mean_us_aqi") or 0.0), 1),
            "good_count": int(air.get("good_count") or 0),
            "unhealthy_count": int(air.get("unhealthy_count") or 0),
            "valid_cities": int(air.get("valid_cities") or total_cities),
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
    """Build Chinese YouTube Shorts title (<= 100 chars) and structured CC BY 4.0 description."""
    validate_input_data(data)
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)

    temp = data["temperature_extremes"]
    air = data["air_quality_board"]
    gate = data.get("quality_gate") or {}
    pool = data.get("city_pool") or {}
    total_cities = int(pool["total_cities"])
    distinct_countries = int(pool.get("distinct_countries") or 0)

    hot1 = temp["hottest_top3"][0]
    cold1 = temp["coldest_top3"][0]
    clean1 = air["cleanest_top3"][0]
    bad1 = air["polluted_top3"][0]
    hook = (
        f"最热{hot1['name_zh']}{hot1['temperature_label']}·"
        f"最冷{cold1['name_zh']}{cold1['temperature_label']}·"
        f"最差AQI {bad1['name_zh']}{bad1['us_aqi']}"
    )
    groups = feature_groups(data)
    if groups:
        hook = "·".join(g["label"] + g["rows"][0]["city"] + g["rows"][0]["value"]
                        for g in groups if g["rows"]) or "今日暂无符合条件的城市"
    prefix = data["board_title"] + "｜"
    suffix = f"｜{day_short} #Shorts"
    max_hook_len = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)

    if max_hook_len < 4:
        title = f"今日全球城市极温&空气红黑榜｜{day_short} #Shorts"[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(hook) > max_hook_len:
        trimmed = hook[: max_hook_len - 1].rstrip("·，、｜： ") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{hook}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )

    attribution = _ensure_cc_by_attribution(
        data.get("data_attribution") or data.get("source_disclaimer")
    )

    lines = [
        f"全球城市档案 · {data['board_title']} | {market_date}",
        f"{distinct_countries} 个国家和地区，共 {total_cities} 座代表城市。极温与空气榜同国最多上榜 1 城。",
        "气温、风速和降水采用各城市当地日预报，US AQI 与 PM2.5 采用当前值。",
    ]
    if data["slot"] == "sun":
        rule = ("严格口径无命中，放宽至最高温 16–28°C、US AQI ≤ 50"
                if (data.get("comfort_rule") or {}).get("relaxed")
                else "最高温 18–26°C、US AQI ≤ 35")
        lines.append(rule + "，排除过去 14 天已入选城市，优先接近 22°C，平局取空气更净者。")
    for g in groups:
        lines.extend(["", g["label"]])
        lines.extend(f"{i}. {r['city']} {r['value']}（{r['detail']}）"
                     for i, r in enumerate(g["rows"], 1))
        if not g["rows"]:
            lines.append("今日暂无符合条件的城市")
    for label, rows in (("日最高温", temp["hottest_top3"]), ("日最低温", temp["coldest_top3"]),
                        ("空气最净", air["cleanest_top3"]), ("空气最差", air["polluted_top3"])):
        lines.extend(["", label])
        for r in rows:
            metric = (f"US AQI {r['us_aqi']} · PM2.5 {r['pm2_5_label']}"
                      if "pm2_5_label" in r else r["temperature_label"])
            lines.append(f"{r['rank']}. {r['name_zh']}（{r['country_zh']}） {metric} {r.get('badge', '')}".strip())
    lines.extend(["", attribution, "#Shorts #全球城市档案 #空气质量 #OpenMeteo"])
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
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '全球城市档案').then(f => f.length)")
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
        description="Render 16s 9:16 Short for global-cities (全球城市档案)."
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
    last_track = history_store.last_published_music_track("global-cities", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="global-cities-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="global-cities", market_date=market_date,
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
