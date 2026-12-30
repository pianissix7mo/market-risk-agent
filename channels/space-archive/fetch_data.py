"""Fetch, validate, and normalize daily cosmic telemetry for space-archive ("宇宙档案").

Single source of truth for the Chinese ``space-archive`` channel
("宇宙档案 · 今日宇宙态势雷达"), aggregating three official keyless public APIs:
1. NOAA SWPC (keyless):
   - Planetary Kp index: ``https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json``
   - Real-time solar wind plasma speed:
     ``https://services.swpc.noaa.gov/products/solar-wind/plasma-1-day.json``
     (backtracks past trailing null/invalid rows; falls back cleanly to NOAA's
     real-time solar wind endpoints or degrades gracefully if unavailable).
   - Maps Kp to NOAA geomagnetic storm scale (G0 平静 .. G5 极强) and Chinese
     aurora activity commentary.
2. Launch Library 2 v2.3.0 (keyless, polite custom User-Agent):
   - ``https://ll.thespacedevs.com/2.3.0/launches/upcoming/?limit=5&mode=list``
   - Extracts the nearest 1-2 upcoming orbital launches (name, agency, countdown).
3. NASA/JPL SBDB Close Approach Data API (completely keyless, zero API key required):
   - ``https://ssd-api.jpl.nasa.gov/cad.api?date-min=now&date-max=+7&dist-max=0.05&sort=dist&limit=5``
   - Converts nominal approach distance from AU to Lunar Distances (1 AU ≈ 389.17 LD)
     and extracts closest asteroid designation, distance (LD), and relative velocity (km/s).

Fail-closed quality gate:
- At least 2 of the 3 modules must succeed, AND NOAA Kp is strictly mandatory.
- Missing optional modules (launches / asteroid) or optional solar wind degrade
  gracefully while recording structured diagnostics in ``errors``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Callable
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import http_utils

CHANNEL_SLUG = "space-archive"
CHANNEL_NAME = "宇宙档案"
BOARD_TITLE = "今日宇宙态势雷达"
SOURCE_DISCLAIMER = "数据来源：NOAA SWPC · Launch Library 2.3 · NASA/JPL SBDB"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

SPACE_ARCHIVE_USER_AGENT = (
    "SpaceArchiveRadar/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "daily-space-telemetry-short)"
)

NOAA_KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
NOAA_SOLAR_WIND_URL = "https://services.swpc.noaa.gov/products/solar-wind/plasma-1-day.json"
NOAA_SOLAR_WIND_FALLBACK_URLS: tuple[str, ...] = (
    "https://services.swpc.noaa.gov/json/rtsw/rtsw_wind_1m.json",
    "https://services.swpc.noaa.gov/products/summary/solar-wind-speed.json",
)

LAUNCH_LIBRARY_URL = "https://ll.thespacedevs.com/2.3.0/launches/upcoming/"
LAUNCH_LIBRARY_PARAMS: dict[str, Any] = {
    "limit": 5,
    "mode": "list",
}

JPL_CAD_URL = "https://ssd-api.jpl.nasa.gov/cad.api"
JPL_CAD_PARAMS: dict[str, Any] = {
    "date-min": "now",
    "date-max": "+7",
    "dist-max": "0.05",
    "sort": "dist",
    "limit": 5,
}

AU_TO_LD = 389.17
AU_TO_KM = 149_597_870.7
MIN_VALID_MODULES = 2
MAX_UPCOMING_LAUNCHES = 2
MAX_ASTEROID_APPROACHES = 3

_SKIPPED_LAUNCH_STATUS_ABBREVS: frozenset[str] = frozenset(
    {"success", "failure", "partial failure", "partial"}
)

_LAUNCH_STATUS_ZH: dict[str, str] = {
    "go": "确认发射",
    "tbc": "窗口待定",
    "tbd": "时间待定",
    "in flight": "飞行中",
    "hold": "发射暂停",
}

# Ordered longest/most-specific patterns first for clean vehicle -> launch agency inference
# when Launch Library 2.3.0 mode=list omits launch_service_provider.
_VEHICLE_AGENCY_RULES: tuple[tuple[str, str], ...] = (
    ("falcon 9", "SpaceX"),
    ("falcon heavy", "SpaceX"),
    ("starship", "SpaceX"),
    ("long march", "CASC 中国航天"),
    ("cz-", "CASC 中国航天"),
    ("zhuque", "蓝箭航天"),
    ("ceres-", "星河动力"),
    ("pallas-", "星河动力"),
    ("gravity-", "东方空间"),
    ("lijian", "中科宇航"),
    ("kinetica", "中科宇航"),
    ("kuaizhou", "航天科工"),
    ("smart dragon", "中国长征火箭"),
    ("tianlong", "天兵科技"),
    ("nebula-", "深蓝航天"),
    ("electron", "Rocket Lab"),
    ("neutron", "Rocket Lab"),
    ("ariane", "Arianespace"),
    ("vega", "Arianespace"),
    ("vulcan", "ULA"),
    ("atlas v", "ULA"),
    ("delta iv", "ULA"),
    ("new glenn", "Blue Origin"),
    ("new shepard", "Blue Origin"),
    ("h3", "JAXA / MHI"),
    ("h-iia", "JAXA / MHI"),
    ("epsilon", "JAXA"),
    ("kairos", "Space One"),
    ("soyuz", "Roscosmos"),
    ("proton", "Roscosmos"),
    ("angara", "Roscosmos"),
    ("pslv", "ISRO"),
    ("gslv", "ISRO"),
    ("lvm3", "ISRO"),
    ("sslv", "ISRO"),
    ("sls", "NASA"),
    ("antares", "Northrop Grumman"),
    ("minotaur", "Northrop Grumman"),
    ("alpha", "Firefly Aerospace"),
    ("spectrum", "Isar Aerospace"),
    ("eris", "Gilmour Space"),
    ("nuri", "KARI 韩国航天"),
    ("hanbit", "Innospace"),
)

_GENERIC_CREDITS: frozenset[str] = frozenset(
    {"", "unknown", "none", "null", "n/a", "tbd", "various"}
)


# ---------------------------------------------------------------------------
# Low-level numeric, timestamp & formatting helpers
# ---------------------------------------------------------------------------

def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"\s+", " ", raw).strip()


def _parse_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text.lower() in {"null", "none", "nan", "n/a", "-"}:
            return None
        raw = text
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = _clean_text(raw)
    if not text:
        return None
    normalized = text.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_tabular_rows(payload: Any) -> list[dict[str, Any]]:
    """Normalize NOAA payloads in either list-of-dicts, single-dict, or header-row list-of-lists form."""
    if isinstance(payload, dict):
        return [payload]
    if not isinstance(payload, list) or not payload:
        raise ValueError(f"Expected non-empty NOAA list/object payload, got {type(payload).__name__}")

    first = payload[0]
    if isinstance(first, dict):
        return [row for row in payload if isinstance(row, dict)]

    if isinstance(first, list):
        headers = [str(col).strip() for col in first]
        if not headers:
            raise ValueError("NOAA header row is empty")
        rows: list[dict[str, Any]] = []
        for raw_row in payload[1:]:
            if not isinstance(raw_row, list):
                continue
            row_dict = {
                headers[idx]: (raw_row[idx] if idx < len(raw_row) else None)
                for idx in range(len(headers))
            }
            rows.append(row_dict)
        return rows

    raise ValueError(f"Unsupported NOAA row type: {type(first).__name__}")


def _lookup_ci(row: dict[str, Any], candidates: tuple[str, ...]) -> Any:
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for key in candidates:
        if key in lowered:
            return lowered[key]
    return None


def _sort_rows_chronologically(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ensure rows run oldest -> newest when timestamps are present (handles descending feeds)."""
    if len(rows) < 2:
        return list(rows)
    dated: list[tuple[int, datetime | None, dict[str, Any]]] = []
    parsed_count = 0
    for idx, row in enumerate(rows):
        ts = _parse_iso_utc(_lookup_ci(row, ("time_tag", "timestamp", "time")))
        if ts is not None:
            parsed_count += 1
        dated.append((idx, ts, row))
    if parsed_count < 2:
        return list(rows)
    # Keep original order on ties; rows without timestamps stay at the beginning.
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    dated.sort(key=lambda item: (item[1] or epoch_min, item[0]))
    return [item[2] for item in dated]


def _format_kp_value(kp: float) -> str:
    rounded = round(float(kp), 2)
    if abs(rounded - round(rounded, 1)) < 1e-6:
        return f"{rounded:.1f}"
    return f"{rounded:.2f}"


# ---------------------------------------------------------------------------
# Module 1: NOAA SWPC Geomagnetic Storm (Kp) & Real-Time Solar Wind
# ---------------------------------------------------------------------------

def classify_geomagnetic_storm(kp: float) -> dict[str, Any]:
    """Map planetary Kp index (0-9) to NOAA G-scale (G0..G5) and Chinese aurora commentary."""
    val = _parse_finite_float(kp)
    if val is None or val < 0.0:
        raise ValueError(f"Invalid Kp index: {kp!r}")

    if val >= 9.0:
        return {
            "storm_level": "G5",
            "storm_level_zh": "极强",
            "storm_label": "G5 极强",
            "severity": 5,
            "aurora_status": "全球级极光",
            "aurora_commentary": "极强超级地磁暴爆发，全球多地或现罕见红紫极光奇观",
        }
    if val >= 8.0:
        return {
            "storm_level": "G4",
            "storm_level_zh": "严重",
            "storm_label": "G4 严重",
            "severity": 4,
            "aurora_status": "中低纬极光",
            "aurora_commentary": "严重地磁暴预警，极光带大幅南移至中低纬夜空",
        }
    if val >= 7.0:
        return {
            "storm_level": "G3",
            "storm_level_zh": "强",
            "storm_label": "G3 强",
            "severity": 3,
            "aurora_status": "极光大爆发",
            "aurora_commentary": "强地磁暴来袭，中高纬夜空极光爆发概率显著飙升",
        }
    if val >= 6.0:
        return {
            "storm_level": "G2",
            "storm_level_zh": "中",
            "storm_label": "G2 中",
            "severity": 2,
            "aurora_status": "中高纬活跃",
            "aurora_commentary": "中等地磁暴活跃，中高纬地区夜间有望观测明亮极光",
        }
    if val >= 5.0:
        return {
            "storm_level": "G1",
            "storm_level_zh": "弱",
            "storm_label": "G1 弱",
            "severity": 1,
            "aurora_status": "极光增强",
            "aurora_commentary": "弱地磁暴触发，高纬地区极光明显增强且边界南扩",
        }

    # G0 平静 (< 5.0) with nuanced aurora activity commentary by sub-threshold Kp.
    if val >= 4.0:
        aurora_status = "临近磁暴"
        commentary = "地磁活跃临近磁暴阈值，高纬极圈附近极光视野良好"
    elif val >= 3.0:
        aurora_status = "高纬微亮"
        commentary = "地磁略有扰动，北极圈附近晴夜可捕捉微弱绿光极光"
    else:
        aurora_status = "极光沉寂"
        commentary = "近地磁场整体平静，极光仅在极圈高纬边缘微弱显现"

    return {
        "storm_level": "G0",
        "storm_level_zh": "平静",
        "storm_label": "G0 平静",
        "severity": 0,
        "aurora_status": aurora_status,
        "aurora_commentary": commentary,
    }


def _classify_solar_wind_speed(speed_km_s: float) -> str:
    if speed_km_s >= 700.0:
        return "极速太阳风"
    if speed_km_s >= 550.0:
        return "高速太阳风"
    if speed_km_s >= 400.0:
        return "中速太阳风"
    return "平静缓流"


def parse_noaa_kp(payload: Any) -> dict[str, Any]:
    """Parse NOAA planetary K-index JSON (dict list or header-row matrix), backtracking past nulls."""
    rows = _sort_rows_chronologically(_normalize_tabular_rows(payload))
    if not rows:
        raise ValueError("NOAA Kp payload contains no data rows")

    valid_entries: list[dict[str, Any]] = []
    latest_entry: dict[str, Any] | None = None
    backtracked_rows = 0

    for row in reversed(rows):
        kp_val = _parse_finite_float(_lookup_ci(row, ("kp", "kp_index")))
        if kp_val is None or not (0.0 <= kp_val <= 9.0):
            if latest_entry is None:
                backtracked_rows += 1
            continue
        time_tag = _clean_text(_lookup_ci(row, ("time_tag", "timestamp", "time")))
        a_running = _parse_finite_float(_lookup_ci(row, ("a_running",)))
        storm = classify_geomagnetic_storm(kp_val)
        entry = {
            "time_tag": time_tag,
            "kp": round(kp_val, 2),
            "kp_label": _format_kp_value(kp_val),
            "a_running": int(round(a_running)) if a_running is not None else None,
            "storm_level": storm["storm_level"],
            "severity": storm["severity"],
        }
        if latest_entry is None:
            latest_entry = entry
        valid_entries.append(entry)

    if latest_entry is None:
        raise ValueError("NOAA Kp payload contains no valid numeric Kp readings")

    recent_history = list(reversed(valid_entries[:8]))
    storm_info = classify_geomagnetic_storm(latest_entry["kp"])
    peak_24h_kp = max(item["kp"] for item in recent_history)

    return {
        "kp": latest_entry["kp"],
        "kp_label": latest_entry["kp_label"],
        "peak_24h_kp": round(peak_24h_kp, 2),
        "peak_24h_kp_label": _format_kp_value(peak_24h_kp),
        "time_tag": latest_entry["time_tag"],
        "a_running": latest_entry["a_running"],
        "backtracked_rows": backtracked_rows,
        **storm_info,
        "recent_kp": recent_history,
    }


def parse_solar_wind_plasma(payload: Any, *, source_url: str = NOAA_SOLAR_WIND_URL) -> dict[str, Any]:
    """Parse NOAA solar wind plasma JSON, backtracking past null/invalid trailing rows."""
    rows = _sort_rows_chronologically(_normalize_tabular_rows(payload))
    if not rows:
        raise ValueError("NOAA solar wind payload contains no data rows")

    backtracked_rows = 0
    for row in reversed(rows):
        speed = _parse_finite_float(
            _lookup_ci(row, ("speed", "proton_speed", "windspeed", "wind_speed"))
        )
        if speed is None or not (0.0 < speed < 5000.0):
            backtracked_rows += 1
            continue

        density = _parse_finite_float(_lookup_ci(row, ("density", "proton_density")))
        if density is not None and density < 0.0:
            density = None
        temperature = _parse_finite_float(_lookup_ci(row, ("temperature", "proton_temperature")))
        if temperature is not None and temperature < 0.0:
            temperature = None
        time_tag = _clean_text(_lookup_ci(row, ("time_tag", "timestamp", "time")))
        speed_rounded = round(speed, 1)
        return {
            "speed_km_s": speed_rounded,
            "speed_label": f"{int(round(speed_rounded))} km/s",
            "speed_level": _classify_solar_wind_speed(speed_rounded),
            "density_p_cm3": round(density, 2) if density is not None else None,
            "density_label": f"{density:.1f} p/cm³" if density is not None else None,
            "temperature_k": int(round(temperature)) if temperature is not None else None,
            "time_tag": time_tag,
            "backtracked_rows": backtracked_rows,
            "source_url": source_url,
        }

    raise ValueError("NOAA solar wind payload contains no valid positive speed readings")


def fetch_noaa_kp(*, timeout: float = 20.0, fetcher: Callable[..., Any] = http_utils.get_json) -> dict[str, Any]:
    raw = fetcher(
        NOAA_KP_URL,
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    return parse_noaa_kp(raw)


def fetch_solar_wind(
    *,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    allow_fallback_urls: bool = True,
) -> dict[str, Any]:
    """Fetch real-time solar wind from NOAA SWPC, with optional fallback endpoints if primary 404s."""
    urls = (NOAA_SOLAR_WIND_URL, *NOAA_SOLAR_WIND_FALLBACK_URLS) if allow_fallback_urls else (NOAA_SOLAR_WIND_URL,)
    last_exc: Exception | None = None
    for url in urls:
        try:
            raw = fetcher(
                url,
                timeout=timeout,
                user_agent=SPACE_ARCHIVE_USER_AGENT,
            )
            return parse_solar_wind_plasma(raw, source_url=url)
        except Exception as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Module 2: Launch Library 2 v2.3.0 Upcoming Rocket Launches
# ---------------------------------------------------------------------------

def infer_launch_agency(item: dict[str, Any], vehicle: str, full_name: str) -> str:
    """Resolve launch agency from explicit provider fields, vehicle prefix mapping, or image credit."""
    lsp = item.get("launch_service_provider")
    if isinstance(lsp, dict):
        name = _clean_text(lsp.get("name")) or _clean_text(lsp.get("abbrev"))
        if name:
            return name
    elif isinstance(lsp, str) and lsp.strip():
        return _clean_text(lsp)

    lsp_name = _clean_text(item.get("lsp_name"))
    if lsp_name:
        return lsp_name

    probe = f"{vehicle} {full_name}".lower()
    for pattern, agency in _VEHICLE_AGENCY_RULES:
        if pattern in probe:
            return agency

    image = item.get("image")
    if isinstance(image, dict):
        credit = _clean_text(image.get("credit"))
        if credit and credit.lower() not in _GENERIC_CREDITS and len(credit) <= 32:
            return credit

    return "国际航天"


def format_launch_countdown(net_dt: datetime, now_utc: datetime) -> tuple[str, int]:
    """Format upcoming launch countdown like ``T-14h 20m``, ``T-3d 14h``, or ``01月16日``."""
    delta_seconds = int(round((net_dt - now_utc).total_seconds()))
    if delta_seconds <= 0:
        return "即将点火", delta_seconds
    if delta_seconds < 3600:
        minutes = max(1, delta_seconds // 60)
        return f"T-{minutes}m", delta_seconds
    if delta_seconds < 48 * 3600:
        hours = delta_seconds // 3600
        minutes = (delta_seconds % 3600) // 60
        return f"T-{hours}h {minutes:02d}m", delta_seconds
    if delta_seconds < 14 * 86400:
        days = delta_seconds // 86400
        hours = (delta_seconds % 86400) // 3600
        return f"T-{days}d {hours:02d}h", delta_seconds
    return f"{net_dt.month:02d}月{net_dt.day:02d}日", delta_seconds


def shorten_label(text: str, max_chars: int = 34) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1].rstrip(" :;,-—/|")
    if " " in cut and len(cut) > max_chars // 2:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" :;,-—/|")
        if len(word_cut) >= max_chars // 2:
            cut = word_cut
    return f"{cut}…"


def parse_launch_library(
    payload: Any,
    *,
    now: datetime | None = None,
    max_items: int = MAX_UPCOMING_LAUNCHES,
) -> dict[str, Any]:
    """Parse Launch Library 2 v2.3.0 upcoming launches and pick the nearest 1-2 orbital missions."""
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from Launch Library 2.3.0, got {type(payload).__name__}")
    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("Launch Library 2.3.0 response missing 'results' list")

    now_utc = _utc_now(now)
    parsed_launches: list[dict[str, Any]] = []

    for item in results:
        if not isinstance(item, dict):
            continue
        full_name = _clean_text(item.get("name"))
        if not full_name:
            continue

        status_obj = item.get("status") if isinstance(item.get("status"), dict) else {}
        status_abbrev = _clean_text(status_obj.get("abbrev")) or _clean_text(status_obj.get("name")) or "TBC"
        status_name = _clean_text(status_obj.get("name")) or status_abbrev
        if status_abbrev.lower() in _SKIPPED_LAUNCH_STATUS_ABBREVS or status_name.lower() in _SKIPPED_LAUNCH_STATUS_ABBREVS:
            continue

        net_raw = _clean_text(item.get("net"))
        net_dt = _parse_iso_utc(net_raw)
        if net_dt is None:
            continue

        countdown_label, delta_seconds = format_launch_countdown(net_dt, now_utc)
        # Skip stale historical launches more than 1 hour in the past.
        if delta_seconds < -3600:
            continue

        if "|" in full_name:
            vehicle_part, mission_part = [p.strip() for p in full_name.split("|", 1)]
        else:
            vehicle_part, mission_part = "", full_name

        agency = infer_launch_agency(item, vehicle_part, full_name)
        status_zh = _LAUNCH_STATUS_ZH.get(status_abbrev.lower(), _LAUNCH_STATUS_ZH.get(status_name.lower(), "计划发射"))
        net_short_label = f"{net_dt.month:02d}-{net_dt.day:02d} {net_dt.hour:02d}:{net_dt.minute:02d} UTC"
        date_only_label = f"{net_dt.month:02d}月{net_dt.day:02d}日"

        parsed_launches.append(
            {
                "id": _clean_text(item.get("id")) or _clean_text(item.get("slug")) or full_name,
                "name": full_name,
                "short_name": shorten_label(full_name, max_chars=44),
                "vehicle": vehicle_part or "轨道火箭",
                "mission": mission_part or full_name,
                "short_mission": shorten_label(mission_part or full_name, max_chars=32),
                "agency": agency,
                "net_utc": net_dt.isoformat().replace("+00:00", "Z"),
                "net_short_label": net_short_label,
                "date_label": date_only_label,
                "countdown_label": countdown_label,
                "seconds_to_launch": delta_seconds,
                "status_abbrev": status_abbrev,
                "status_zh": status_zh,
            }
        )

    parsed_launches.sort(key=lambda entry: entry["seconds_to_launch"])
    selected = parsed_launches[: max(1, int(max_items))]
    if not selected:
        raise ValueError("Launch Library 2.3.0 returned no valid upcoming launches")

    return {
        "available": True,
        "count": len(selected),
        "primary": selected[0],
        "missions": selected,
    }


def fetch_upcoming_launches(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
) -> dict[str, Any]:
    raw = fetcher(
        LAUNCH_LIBRARY_URL,
        params=dict(LAUNCH_LIBRARY_PARAMS),
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    return parse_launch_library(raw, now=now)


# ---------------------------------------------------------------------------
# Module 3: NASA/JPL SBDB Close Approach Near-Earth Asteroids
# ---------------------------------------------------------------------------

def au_to_ld(distance_au: float) -> float:
    """Convert astronomical units (AU) to Lunar Distances (1 AU ≈ 389.17 LD)."""
    val = _parse_finite_float(distance_au)
    if val is None or val <= 0.0:
        raise ValueError(f"Invalid distance in AU: {distance_au!r}")
    return val * AU_TO_LD


def _classify_asteroid_proximity(distance_ld: float) -> tuple[str, str]:
    if distance_ld < 1.0:
        return "critical", "地月轨道内掠过"
    if distance_ld < 3.0:
        return "close", "超近距飞掠"
    if distance_ld < 10.0:
        return "near", "近地安全飞掠"
    return "safe", "远距安全飞掠"


def _format_jpl_approach_time(raw_cd: str) -> str:
    text = _clean_text(raw_cd)
    if not text:
        return "近期窗口"
    for fmt in ("%Y-%b-%d %H:%M", "%Y-%b-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            return f"{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d} UTC"
        except ValueError:
            continue
    return text


def _format_distance_km(distance_km: int) -> str:
    if distance_km >= 10_000:
        return f"{distance_km / 10_000:.1f}万 km"
    return f"{distance_km:,} km"


def parse_jpl_cad(payload: Any, *, max_items: int = MAX_ASTEROID_APPROACHES) -> dict[str, Any]:
    """Parse NASA/JPL SBDB Close Approach API payload and convert distances from AU to LD."""
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from NASA/JPL SBDB CAD API, got {type(payload).__name__}")
    fields = payload.get("fields")
    rows = payload.get("data")
    if not isinstance(fields, list) or not fields:
        raise ValueError("NASA/JPL SBDB CAD response missing 'fields' list")
    if not isinstance(rows, list) or not rows:
        raise ValueError("NASA/JPL SBDB CAD response contains no close-approach rows")

    field_names = [str(f).strip().lower() for f in fields]
    approaches: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, list):
            continue
        rec = {
            field_names[idx]: (row[idx] if idx < len(row) else None)
            for idx in range(len(field_names))
        }
        designation = _clean_text(rec.get("des"))
        dist_au = _parse_finite_float(rec.get("dist"))
        v_rel = _parse_finite_float(rec.get("v_rel"))
        if not designation or dist_au is None or dist_au <= 0.0 or v_rel is None or v_rel <= 0.0:
            continue

        dist_ld = round(au_to_ld(dist_au), 2)
        dist_km = int(round(dist_au * AU_TO_KM))
        v_rel_rounded = round(v_rel, 2)
        proximity_level, proximity_tag = _classify_asteroid_proximity(dist_ld)
        raw_cd = _clean_text(rec.get("cd"))
        abs_mag = _parse_finite_float(rec.get("h"))

        approaches.append(
            {
                "designation": designation,
                "approach_time_raw": raw_cd,
                "approach_time_label": _format_jpl_approach_time(raw_cd),
                "distance_au": round(dist_au, 6),
                "distance_ld": dist_ld,
                "distance_ld_label": f"{dist_ld:.2f} LD",
                "distance_km": dist_km,
                "distance_km_label": _format_distance_km(dist_km),
                "velocity_km_s": v_rel_rounded,
                "velocity_label": f"{v_rel_rounded:.2f} km/s",
                "abs_magnitude_h": round(abs_mag, 2) if abs_mag is not None else None,
                "proximity_level": proximity_level,
                "proximity_tag": proximity_tag,
            }
        )

    approaches.sort(key=lambda item: item["distance_au"])
    selected = approaches[: max(1, int(max_items))]
    if not selected:
        raise ValueError("NASA/JPL SBDB CAD payload contains no valid close-approach records")

    return {
        "available": True,
        "count": len(selected),
        "closest": selected[0],
        "approaches": selected,
    }


def fetch_closest_asteroid(
    *,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
) -> dict[str, Any]:
    raw = fetcher(
        JPL_CAD_URL,
        params=dict(JPL_CAD_PARAMS),
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    return parse_jpl_cad(raw)


# ---------------------------------------------------------------------------
# Fail-Closed Quality Gate & Full Daily Payload Assembly
# ---------------------------------------------------------------------------

def validate_quality_gate(
    *,
    solar_weather: dict[str, Any],
    launches: dict[str, Any],
    asteroid: dict[str, Any],
    errors: list[str] | None = None,
    min_valid_modules: int = MIN_VALID_MODULES,
) -> dict[str, Any]:
    """Enforce fail-closed quality gate: NOAA Kp mandatory AND >= 2/3 modules valid."""
    noaa_kp_ok = bool(
        isinstance(solar_weather, dict)
        and solar_weather.get("available") is True
        and _parse_finite_float(solar_weather.get("kp")) is not None
        and _clean_text(solar_weather.get("storm_label"))
    )
    solar_wind_ok = bool(
        isinstance(solar_weather, dict)
        and isinstance(solar_weather.get("solar_wind"), dict)
        and _parse_finite_float((solar_weather.get("solar_wind") or {}).get("speed_km_s")) is not None
    )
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
        and _parse_finite_float((asteroid.get("closest") or {}).get("distance_ld")) is not None
    )

    err_list = list(errors or [])
    if not noaa_kp_ok:
        detail = f"; errors={err_list[:3]}" if err_list else ""
        raise RuntimeError(
            f"Quality gate failed: mandatory NOAA Kp module unavailable{detail}"
        )

    valid_modules = int(noaa_kp_ok) + int(launches_ok) + int(asteroid_ok)
    if valid_modules < min_valid_modules:
        detail = f"; errors={err_list[:4]}" if err_list else ""
        raise RuntimeError(
            f"Quality gate failed: only {valid_modules}/3 modules valid "
            f"(minimum required: {min_valid_modules}){detail}"
        )

    degraded_modules: list[str] = []
    if not solar_wind_ok:
        degraded_modules.append("noaa_solar_wind")
    if not launches_ok:
        degraded_modules.append("launches")
    if not asteroid_ok:
        degraded_modules.append("asteroid")

    return {
        "status": "pass",
        "valid_modules": valid_modules,
        "total_modules": 3,
        "minimum_required_modules": min_valid_modules,
        "noaa_kp_ok": noaa_kp_ok,
        "solar_wind_ok": solar_wind_ok,
        "launches_ok": launches_ok,
        "asteroid_ok": asteroid_ok,
        "degraded_modules": degraded_modules,
    }


def _build_daily_headline(
    solar_weather: dict[str, Any],
    launches: dict[str, Any],
    asteroid: dict[str, Any],
) -> str:
    parts = [f"地磁 {solar_weather['storm_label']} (Kp {solar_weather['kp_label']})"]
    if launches.get("available") and launches.get("primary"):
        primary = launches["primary"]
        parts.append(f"发射 {primary['countdown_label']}")
    if asteroid.get("available") and asteroid.get("closest"):
        closest = asteroid["closest"]
        parts.append(f"最近飞掠 {closest['distance_ld_label']}")
    return " · ".join(parts)


def build_daily_payload(
    *,
    noaa_kp_raw: Any = None,
    solar_wind_raw: Any = None,
    launches_raw: Any = None,
    jpl_cad_raw: Any = None,
    noaa_kp_error: str | None = None,
    solar_wind_error: str | None = None,
    launches_error: str | None = None,
    asteroid_error: str | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
    solar_wind_source_url: str = NOAA_SOLAR_WIND_URL,
) -> dict[str, Any]:
    """Assemble and quality-gate the daily space-archive payload from raw API outputs."""
    now_utc = _utc_now(now)
    market_date = now_utc.astimezone(CHANNEL_TZ).date().isoformat()
    errors: list[str] = []

    # 1. NOAA SWPC Kp (mandatory) + Solar Wind (optional graceful degradation)
    solar_weather: dict[str, Any]
    if noaa_kp_error:
        errors.append(f"noaa_kp: {noaa_kp_error}")
        solar_weather = {"available": False, "kp": None, "solar_wind": None}
    else:
        try:
            kp_data = parse_noaa_kp(noaa_kp_raw)
            solar_weather = {"available": True, **kp_data, "solar_wind": None}
        except Exception as exc:
            errors.append(f"noaa_kp: {exc}")
            solar_weather = {"available": False, "kp": None, "solar_wind": None}

    if solar_wind_error:
        errors.append(f"noaa_solar_wind: {solar_wind_error}")
    elif solar_wind_raw is not None:
        try:
            solar_weather["solar_wind"] = parse_solar_wind_plasma(
                solar_wind_raw, source_url=solar_wind_source_url
            )
        except Exception as exc:
            errors.append(f"noaa_solar_wind: {exc}")
            solar_weather["solar_wind"] = None
    else:
        errors.append("noaa_solar_wind: missing payload")

    # 2. Launch Library 2.3.0 (optional graceful degradation if >= 2/3 modules still valid)
    if launches_error:
        errors.append(f"launches: {launches_error}")
        launches: dict[str, Any] = {
            "available": False,
            "count": 0,
            "primary": None,
            "missions": [],
            "degraded_reason": launches_error,
        }
    else:
        try:
            launches = parse_launch_library(launches_raw, now=now_utc)
        except Exception as exc:
            errors.append(f"launches: {exc}")
            launches = {
                "available": False,
                "count": 0,
                "primary": None,
                "missions": [],
                "degraded_reason": str(exc),
            }

    # 3. NASA/JPL SBDB Close Approach (optional graceful degradation if >= 2/3 modules still valid)
    if asteroid_error:
        errors.append(f"asteroid: {asteroid_error}")
        asteroid: dict[str, Any] = {
            "available": False,
            "count": 0,
            "closest": None,
            "approaches": [],
            "degraded_reason": asteroid_error,
        }
    else:
        try:
            asteroid = parse_jpl_cad(jpl_cad_raw)
        except Exception as exc:
            errors.append(f"asteroid: {exc}")
            asteroid = {
                "available": False,
                "count": 0,
                "closest": None,
                "approaches": [],
                "degraded_reason": str(exc),
            }

    quality_gate = validate_quality_gate(
        solar_weather=solar_weather,
        launches=launches,
        asteroid=asteroid,
        errors=errors,
    )

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "board_title": BOARD_TITLE,
        "market_date": market_date,
        "generated_at": now_utc.isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "summary": {
            "headline": _build_daily_headline(solar_weather, launches, asteroid),
            "storm_level": solar_weather["storm_level"],
            "storm_label": solar_weather["storm_label"],
            "kp": solar_weather["kp"],
            "solar_wind_km_s": (solar_weather.get("solar_wind") or {}).get("speed_km_s"),
            "next_launch_countdown": (launches.get("primary") or {}).get("countdown_label"),
            "next_launch_agency": (launches.get("primary") or {}).get("agency"),
            "closest_asteroid_des": (asteroid.get("closest") or {}).get("designation"),
            "closest_asteroid_ld": (asteroid.get("closest") or {}).get("distance_ld"),
            "valid_modules": quality_gate["valid_modules"],
        },
        "solar_weather": solar_weather,
        "launches": launches,
        "asteroid": asteroid,
        "quality_gate": quality_gate,
        "errors": errors,
    }


def collect_live_payload(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    allow_solar_wind_fallback: bool = True,
) -> dict[str, Any]:
    """Fetch all three official keyless sources live and assemble the quality-gated payload."""
    now_utc = _utc_now(now)

    noaa_kp_raw: Any = None
    noaa_kp_error: str | None = None
    try:
        noaa_kp_raw = fetcher(
            NOAA_KP_URL,
            timeout=timeout,
            user_agent=SPACE_ARCHIVE_USER_AGENT,
        )
    except Exception as exc:
        noaa_kp_error = str(exc)

    solar_wind_raw: Any = None
    solar_wind_error: str | None = None
    solar_wind_url = NOAA_SOLAR_WIND_URL
    sw_urls = (
        (NOAA_SOLAR_WIND_URL, *NOAA_SOLAR_WIND_FALLBACK_URLS)
        if allow_solar_wind_fallback
        else (NOAA_SOLAR_WIND_URL,)
    )
    sw_errors: list[str] = []
    for candidate_url in sw_urls:
        try:
            candidate_raw = fetcher(
                candidate_url,
                timeout=timeout,
                user_agent=SPACE_ARCHIVE_USER_AGENT,
            )
            # Verify parseable before accepting so empty/all-null feeds can fall back cleanly.
            parse_solar_wind_plasma(candidate_raw, source_url=candidate_url)
            solar_wind_raw = candidate_raw
            solar_wind_url = candidate_url
            sw_errors.clear()
            break
        except Exception as exc:
            sw_errors.append(f"{candidate_url}: {exc}")
    if solar_wind_raw is None:
        solar_wind_error = "; ".join(sw_errors) or "solar wind unavailable"

    launches_raw: Any = None
    launches_error: str | None = None
    try:
        launches_raw = fetcher(
            LAUNCH_LIBRARY_URL,
            params=dict(LAUNCH_LIBRARY_PARAMS),
            timeout=timeout,
            user_agent=SPACE_ARCHIVE_USER_AGENT,
        )
    except Exception as exc:
        launches_error = str(exc)

    jpl_cad_raw: Any = None
    asteroid_error: str | None = None
    try:
        jpl_cad_raw = fetcher(
            JPL_CAD_URL,
            params=dict(JPL_CAD_PARAMS),
            timeout=timeout,
            user_agent=SPACE_ARCHIVE_USER_AGENT,
        )
    except Exception as exc:
        asteroid_error = str(exc)

    return build_daily_payload(
        noaa_kp_raw=noaa_kp_raw,
        solar_wind_raw=solar_wind_raw,
        launches_raw=launches_raw,
        jpl_cad_raw=jpl_cad_raw,
        noaa_kp_error=noaa_kp_error,
        solar_wind_error=solar_wind_error,
        launches_error=launches_error,
        asteroid_error=asteroid_error,
        now=now_utc,
        source_mode="live",
        solar_wind_source_url=solar_wind_url,
    )


# ---------------------------------------------------------------------------
# Deterministic offline synthetic demo fixtures
# ---------------------------------------------------------------------------

def demo_raw_sources(now: datetime | None = None) -> dict[str, Any]:
    """Build realistic offline fixtures matching live NOAA, LL2 v2.3.0, and JPL SBDB schemas."""
    now_utc = _utc_now(now)
    launch_1_dt = now_utc + timedelta(hours=14, minutes=20)
    launch_2_dt = now_utc + timedelta(days=2, hours=9, minutes=45)

    noaa_kp_raw = [
        {"time_tag": (now_utc - timedelta(hours=21)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 2.67, "a_running": 12, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=18)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 3.00, "a_running": 15, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=15)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 3.67, "a_running": 22, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=12)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 4.33, "a_running": 32, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=9)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 4.67, "a_running": 39, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=6)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 5.33, "a_running": 56, "station_count": 8},
        {"time_tag": (now_utc - timedelta(hours=3)).strftime("%Y-%m-%dT%H:00:00"), "Kp": 6.00, "a_running": 80, "station_count": 8},
        {"time_tag": now_utc.strftime("%Y-%m-%dT%H:00:00"), "Kp": 5.67, "a_running": 67, "station_count": 8},
    ]

    # Classic NOAA plasma-1-day matrix format with trailing null rows to exercise backtracking.
    solar_wind_raw = [
        ["time_tag", "density", "speed", "temperature"],
        [(now_utc - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:00.000"), "6.4", "576.2", "188000"],
        [(now_utc - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:00.000"), "7.1", "592.4", "205400"],
        [(now_utc - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:00.000"), None, None, None],
        [now_utc.strftime("%Y-%m-%d %H:%M:00.000"), None, None, None],
    ]

    launches_raw = {
        "count": 2,
        "results": [
            {
                "id": "demo-launch-001",
                "name": "Falcon 9 Block 5 | Starlink Group 15-19",
                "response_mode": "list",
                "slug": "falcon-9-block-5-starlink-group-15-19",
                "status": {"id": 1, "name": "Go for Launch", "abbrev": "Go"},
                "net": launch_1_dt.isoformat().replace("+00:00", "Z"),
                "image": {"credit": "SpaceX"},
            },
            {
                "id": "demo-launch-002",
                "name": "Long March 12 | SatNet LEO Group 08",
                "response_mode": "list",
                "slug": "long-march-12-satnet-leo-group-08",
                "status": {"id": 8, "name": "To Be Confirmed", "abbrev": "TBC"},
                "net": launch_2_dt.isoformat().replace("+00:00", "Z"),
                "image": {"credit": "Unknown"},
            },
        ],
    }

    jpl_cad_raw = {
        "signature": {"source": "NASA/JPL SBDB Close Approach Data API", "version": "1.5"},
        "count": 3,
        "fields": ["des", "orbit_id", "jd", "cd", "dist", "dist_min", "dist_max", "v_rel", "v_inf", "t_sigma_f", "h"],
        "data": [
            [
                "2026 YA3",
                "1",
                "2461404.796",
                (now_utc + timedelta(hours=5)).strftime("%Y-%b-%d %H:%M"),
                "0.004532",
                "0.004519",
                "0.004544",
                "9.65",
                "9.59",
                "< 00:01",
                "27.39",
            ],
            [
                "2026 XP5",
                "2",
                "2461409.152",
                (now_utc + timedelta(days=2)).strftime("%Y-%b-%d %H:%M"),
                "0.009792",
                "0.009791",
                "0.009793",
                "20.74",
                "20.73",
                "< 00:01",
                "23.80",
            ],
            [
                "2026 XO9",
                "4",
                "2461404.735",
                (now_utc + timedelta(days=3)).strftime("%Y-%b-%d %H:%M"),
                "0.019273",
                "0.019062",
                "0.019485",
                "10.45",
                "10.44",
                "< 00:01",
                "24.67",
            ],
        ],
    }

    return {
        "noaa_kp_raw": noaa_kp_raw,
        "solar_wind_raw": solar_wind_raw,
        "launches_raw": launches_raw,
        "jpl_cad_raw": jpl_cad_raw,
    }


def write_payload(payload: dict[str, Any], output_path: Path = DEFAULT_OUTPUT_PATH) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch daily cosmic telemetry for space-archive (宇宙档案)."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use deterministic offline fixtures instead of calling external APIs.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Output path for latest_data.json.",
    )
    args = parser.parse_args(argv)

    now_utc = _utc_now()
    if args.demo:
        fixtures = demo_raw_sources(now=now_utc)
        payload = build_daily_payload(
            **fixtures,
            now=now_utc,
            source_mode="demo",
        )
    else:
        payload = collect_live_payload(now=now_utc)

    output_path = write_payload(payload, Path(args.output))
    print(
        json.dumps(
            {
                "output": str(output_path),
                "channel": payload["channel"],
                "market_date": payload["market_date"],
                "source_mode": payload["source_mode"],
                "headline": payload["summary"]["headline"],
                "quality_gate": payload["quality_gate"],
                "errors": payload["errors"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
