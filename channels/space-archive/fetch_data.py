"""Fetch, validate, and normalize daily cosmic telemetry for space-archive ("宇宙档案").

Single source of truth for the Chinese ``space-archive`` channel
("宇宙档案 · 今日宇宙态势雷达"), aggregating three official public APIs:
1. NOAA SWPC (keyless):
   - Planetary Kp index: ``https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json``
   - Real-time solar wind plasma speed:
     ``https://services.swpc.noaa.gov/products/solar-wind/plasma-1-day.json``
     (backtracks past trailing null/invalid rows; falls back cleanly to NOAA's
     real-time solar wind endpoints or degrades gracefully if unavailable).
   - Optional 24h X-ray solar flare class:
     ``https://services.swpc.noaa.gov/json/goes/primary/xray-flares-7-day.json``
     (with fallback to ``xray-flares-latest.json``; degrades gracefully if absent).
   - Compares current Kp & solar wind speed against yesterday's snapshot stored in
     ``history/space-archive.json`` to compute 24h trends (e.g. ``+65 km/s``).
   - Maps Kp to NOAA geomagnetic storm scale (G0 平静 .. G5 极强) and Chinese
     aurora activity commentary.
2. Launch Library 2 v2.3.0 (polite custom User-Agent + optional ``LL2_API_TOKEN``):
   - ``https://ll.thespacedevs.com/2.3.0/launches/upcoming/`` via ``params`` dict
   - Supports optional ``LL2_API_TOKEN`` env var (``Authorization: Token <token>``)
     and up to 2 bounded retries on HTTP 429 / 5xx respecting ``Retry-After``
     (capped at 15s) before degrading gracefully.
   - Extracts the nearest 1-2 upcoming orbital launches (name, agency, countdown).
3. NASA/JPL SBDB Close Approach Data API (completely keyless, zero API key required):
   - ``https://ssd-api.jpl.nasa.gov/cad.api`` with query parameters always passed via
     a ``params`` dict (never unencoded ``+`` in a raw URL) so ``+`` encodes as ``%2B``.
   - Uses a 48h-first (``date-max=+2``) -> 7d fallback (``date-max=+7``) window plus
     cross-day headline deduplication in ``history/space-archive.json``: prioritizes
     closest today (<=24h) flyby, then closest asteroid not headlined yesterday
     (reusing only when a single candidate remains), while keeping the 7-day total
     close-approach count for HUD display.

Fail-closed quality gate:
- At least 2 of the 3 modules must succeed, AND NOAA Kp is strictly mandatory.
- Missing optional modules (launches / asteroid) or optional solar wind / X-ray
  flares degrade gracefully while recording structured diagnostics in ``errors``.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, http_utils, state_sync

CHANNEL_SLUG = "space-archive"
CHANNEL_NAME = "宇宙档案"
BOARD_TITLE = "今日宇宙态势雷达"
SOURCE_DISCLAIMER = "数据来源：NOAA SWPC · Launch Library 2.3 · NASA/JPL SBDB"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

HISTORY_TTL_DAYS = 14
DAILY_SNAPSHOT_PREFIX = "daily:"
ASTEROID_HISTORY_PREFIX = "asteroid:"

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
NOAA_XRAY_FLARE_URL = "https://services.swpc.noaa.gov/json/goes/primary/xray-flares-7-day.json"
NOAA_XRAY_FLARE_FALLBACK_URLS: tuple[str, ...] = (
    "https://services.swpc.noaa.gov/json/goes/primary/xray-flares-latest.json",
)

LAUNCH_LIBRARY_URL = "https://ll.thespacedevs.com/2.3.0/launches/upcoming/"
LAUNCH_LIBRARY_PARAMS: dict[str, Any] = {
    "limit": 5,
    "mode": "list",
}
LL2_API_TOKEN_ENV = "LL2_API_TOKEN"
LL2_MAX_RETRIES = 2
LL2_BACKOFF_BASE_SECONDS = 2.0
LL2_MAX_RETRY_DELAY_SECONDS = 15.0

JPL_CAD_URL = "https://ssd-api.jpl.nasa.gov/cad.api"
JPL_CAD_PRIMARY_DAYS = 2
JPL_CAD_FALLBACK_DAYS = 7
JPL_CAD_LIMIT = 50
JPL_CAD_PRIMARY_PARAMS: dict[str, Any] = {
    "date-min": "now",
    "date-max": f"+{JPL_CAD_PRIMARY_DAYS}",
    "dist-max": "0.05",
    "sort": "dist",
    "limit": JPL_CAD_LIMIT,
}
JPL_CAD_FALLBACK_PARAMS: dict[str, Any] = {
    "date-min": "now",
    "date-max": f"+{JPL_CAD_FALLBACK_DAYS}",
    "dist-max": "0.05",
    "sort": "dist",
    "limit": JPL_CAD_LIMIT,
}
JPL_CAD_PARAMS: dict[str, Any] = dict(JPL_CAD_PRIMARY_PARAMS)

AU_TO_LD = 389.17
AU_TO_KM = 149_597_870.7
MIN_VALID_MODULES = 2
MAX_UPCOMING_LAUNCHES = 2
MAX_ASTEROID_APPROACHES = 3

_XRAY_CLASS_RE = re.compile(r"^([ABCMX])\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)
_XRAY_CLASS_ORDER: dict[str, int] = {"A": 1, "B": 2, "C": 3, "M": 4, "X": 5}
_XRAY_CLASS_ZH: dict[str, str] = {
    "A": "A级极低本底",
    "B": "B级微弱活动",
    "C": "C级小耀斑",
    "M": "M级中强耀斑",
    "X": "X级强耀斑",
}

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


def parse_noaa_kp(payload: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Parse NOAA Kp observations, requiring fresh data and a true 24h window."""
    now_utc = _utc_now(now)
    rows = _sort_rows_chronologically(_normalize_tabular_rows(payload))
    if not rows:
        raise ValueError("NOAA Kp payload contains no data rows")

    valid_entries: list[dict[str, Any]] = []
    latest_entry: dict[str, Any] | None = None
    backtracked_rows = 0

    for row in reversed(rows):
        time_tag = _clean_text(_lookup_ci(row, ("time_tag", "timestamp", "time")))
        observed_at = _parse_iso_utc(time_tag)
        if observed_at is None or observed_at > now_utc:
            continue
        if observed_at < now_utc - timedelta(hours=24):
            continue
        kp_val = _parse_finite_float(_lookup_ci(row, ("kp", "kp_index")))
        if kp_val is None or not (0.0 <= kp_val <= 9.0):
            if latest_entry is None:
                backtracked_rows += 1
            continue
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
        raise ValueError("NOAA Kp payload is stale or contains no valid timestamped readings")
    # Kp tags the START of a three-hour interval. Permit up to 9h from
    # that start for the completed interval plus reporting/backtracking delays.
    if now_utc - _parse_iso_utc(latest_entry["time_tag"]) > timedelta(hours=9):
        raise ValueError("NOAA Kp latest observation is stale (>9h)")

    recent_history = list(reversed(valid_entries))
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


def parse_solar_wind_plasma(
    payload: Any, *, now: datetime | None = None,
    source_url: str = NOAA_SOLAR_WIND_URL,
) -> dict[str, Any]:
    """Parse solar wind plasma with a fresh timestamp, backtracking invalid rows."""
    now_utc = _utc_now(now)
    rows = _sort_rows_chronologically(_normalize_tabular_rows(payload))
    if not rows:
        raise ValueError("NOAA solar wind payload contains no data rows")

    backtracked_rows = 0
    for row in reversed(rows):
        time_tag = _clean_text(_lookup_ci(row, ("time_tag", "timestamp", "time")))
        observed_at = _parse_iso_utc(time_tag)
        if (observed_at is None or not
                now_utc - timedelta(hours=6) <= observed_at <= now_utc + timedelta(minutes=15)):
            backtracked_rows += 1
            continue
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

    raise ValueError("NOAA solar wind payload contains no valid positive speed readings with a fresh timestamp")


def fetch_noaa_kp(*, timeout: float = 20.0, fetcher: Callable[..., Any] = http_utils.get_json) -> dict[str, Any]:
    raw = fetcher(
        NOAA_KP_URL,
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    return parse_noaa_kp(raw)


def fetch_solar_wind(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    allow_fallback_urls: bool = True,
) -> dict[str, Any]:
    """Fetch fresh NOAA solar wind, trying fallback endpoints after invalid or stale data."""
    now_utc = _utc_now(now)
    urls = (NOAA_SOLAR_WIND_URL, *NOAA_SOLAR_WIND_FALLBACK_URLS) if allow_fallback_urls else (NOAA_SOLAR_WIND_URL,)
    last_exc: Exception | None = None
    for url in urls:
        try:
            raw = fetcher(
                url,
                timeout=timeout,
                user_agent=SPACE_ARCHIVE_USER_AGENT,
            )
            return parse_solar_wind_plasma(raw, now=now_utc, source_url=url)
        except Exception as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def _parse_xray_class(raw: Any) -> tuple[str, float, str] | None:
    text = _clean_text(raw)
    if not text:
        return None
    match = _XRAY_CLASS_RE.fullmatch(text)
    if not match:
        return None
    letter = match.group(1).upper()
    magnitude = _parse_finite_float(match.group(2))
    if magnitude is None or magnitude < 0.0:
        return None
    formatted = f"{letter}{magnitude:.1f}"
    return letter, round(magnitude, 2), formatted


def parse_noaa_xray_flares(
    payload: Any,
    *,
    now: datetime | None = None,
    window_hours: float = 24.0,
    source_url: str = NOAA_XRAY_FLARE_URL,
) -> dict[str, Any]:
    """Parse NOAA SWPC GOES X-ray flare JSON and summarize the peak flare class over the past 24h."""
    if isinstance(payload, dict):
        rows = [payload]
    elif isinstance(payload, list):
        rows = [row for row in payload if isinstance(row, dict)]
    else:
        raise ValueError(f"Expected list or object from NOAA X-ray flare feed, got {type(payload).__name__}")

    now_utc = _utc_now(now)
    cutoff_utc = now_utc - timedelta(hours=float(window_hours))
    upper_utc = now_utc + timedelta(hours=1.0)

    recent_24h: list[dict[str, Any]] = []
    all_valid: list[dict[str, Any]] = []
    invalid_timestamps = 0

    for row in rows:
        class_raw = (
            _lookup_ci(row, ("max_class", "current_class", "begin_class", "class", "flare_class"))
        )
        parsed_cls = _parse_xray_class(class_raw)
        if parsed_cls is None:
            continue
        letter, magnitude, formatted = parsed_cls
        time_raw = _clean_text(
            _lookup_ci(row, ("max_time", "begin_time", "time_tag", "end_time"))
        )
        event_dt = _parse_iso_utc(time_raw) if time_raw else None
        if event_dt is None:
            invalid_timestamps += 1
            continue
        flux = _parse_finite_float(_lookup_ci(row, ("max_xrlong", "current_int_xrlong", "flux")))

        entry = {
            "flare_class": formatted,
            "scale_letter": letter,
            "scale_rank": _XRAY_CLASS_ORDER[letter],
            "magnitude": magnitude,
            "flux_w_m2": flux if flux is not None and flux > 0.0 else None,
            "time_tag": time_raw,
            "event_dt": event_dt,
        }
        all_valid.append(entry)

        if cutoff_utc <= event_dt <= upper_utc:
            recent_24h.append(entry)

    # An empty feed may genuinely mean no flares; a nonempty feed of classified
    # events with unparseable timestamps cannot support a "quiet 24h" claim.
    if invalid_timestamps and not all_valid:
        raise ValueError("NOAA X-ray flare payload has no valid event timestamps")

    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    if recent_24h:
        peak = max(
            recent_24h,
            key=lambda item: (
                item["scale_rank"],
                item["magnitude"],
                item["flux_w_m2"] or 0.0,
                item["event_dt"] or epoch_min,
            ),
        )
        latest = max(recent_24h, key=lambda item: item["event_dt"] or epoch_min)
        activity_zh = _XRAY_CLASS_ZH[peak["scale_letter"]]
        return {
            "available": True,
            "peak_class": peak["flare_class"],
            "scale_letter": peak["scale_letter"],
            "magnitude": peak["magnitude"],
            "flare_count_24h": len(recent_24h),
            "latest_class": latest["flare_class"],
            "peak_time_tag": peak["time_tag"],
            "activity_zh": activity_zh,
            "short_label": f"耀斑 {peak['flare_class']}",
            "display_label": f"24h 峰值 {peak['flare_class']} ({activity_zh})",
            "source_url": source_url,
        }

    latest_overall = (
        max(all_valid, key=lambda item: item["event_dt"] or epoch_min)["flare_class"]
        if all_valid
        else None
    )
    return {
        "available": True,
        "peak_class": None,
        "scale_letter": None,
        "magnitude": None,
        "flare_count_24h": 0,
        "latest_class": latest_overall,
        "peak_time_tag": None,
        "activity_zh": "太阳X射线平静",
        "short_label": "X射线平静",
        "display_label": "24h 无显著耀斑",
        "source_url": source_url,
    }


def fetch_noaa_xray_flares(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    allow_fallback_urls: bool = True,
) -> dict[str, Any]:
    """Fetch optional 24h X-ray solar flare summary from NOAA SWPC (degrades gracefully)."""
    urls = (
        (NOAA_XRAY_FLARE_URL, *NOAA_XRAY_FLARE_FALLBACK_URLS)
        if allow_fallback_urls
        else (NOAA_XRAY_FLARE_URL,)
    )
    last_exc: Exception | None = None
    for url in urls:
        try:
            raw = fetcher(
                url,
                timeout=timeout,
                user_agent=SPACE_ARCHIVE_USER_AGENT,
            )
            return parse_noaa_xray_flares(raw, now=now, source_url=url)
        except Exception as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def compute_solar_wind_delta(
    current_speed_km_s: float | None,
    previous_speed_km_s: float | None,
    *,
    prev_days_gap: int | None = 1,
) -> dict[str, Any]:
    """Compute 24h solar wind speed delta and formatted Chinese trend label."""
    empty = {
        "delta_24h_km_s": None,
        "delta_24h_label": None,
        "delta_24h_badge": None,
        "trend_direction": None,
        "prev_day_speed_km_s": None,
    }
    cur = _parse_finite_float(current_speed_km_s)
    prev = _parse_finite_float(previous_speed_km_s)
    if cur is None or prev is None:
        return empty

    delta = round(cur - prev, 1)
    delta_int = int(round(delta))
    if delta_int > 0:
        label = f"+{delta_int} km/s"
    elif delta_int < 0:
        label = f"{delta_int} km/s"
    else:
        label = "0 km/s"

    if delta >= 15.0:
        direction = "up"
    elif delta <= -15.0:
        direction = "down"
    else:
        direction = "flat"

    period = "较前日" if prev_days_gap == 2 else "较昨日"
    badge = f"{period} {label}" if delta_int != 0 else f"{period} 持平"
    return {
        "delta_24h_km_s": delta,
        "delta_24h_label": label,
        "delta_24h_badge": badge,
        "trend_direction": direction,
        "prev_day_speed_km_s": round(prev, 1),
    }


def compute_kp_delta(
    current_kp: float | None,
    previous_kp: float | None,
    *,
    prev_days_gap: int | None = 1,
) -> dict[str, Any]:
    """Compute 24h planetary Kp index delta against the prior daily snapshot."""
    empty = {
        "kp_delta_24h": None,
        "kp_delta_label": None,
        "kp_delta_badge": None,
        "kp_trend_direction": None,
        "prev_day_kp": None,
    }
    cur = _parse_finite_float(current_kp)
    prev = _parse_finite_float(previous_kp)
    if cur is None or prev is None:
        return empty

    delta = round(cur - prev, 2)
    abs_label = _format_kp_value(abs(delta))
    if delta > 0.04:
        signed = f"+{abs_label}"
    elif delta < -0.04:
        signed = f"-{abs_label}"
    else:
        signed = "0.0"

    if delta >= 0.3:
        direction = "up"
    elif delta <= -0.3:
        direction = "down"
    else:
        direction = "flat"

    period = "较前日" if prev_days_gap == 2 else "较昨日"
    badge = f"{period} {signed}" if signed != "0.0" else f"{period} 持平"
    return {
        "kp_delta_24h": delta,
        "kp_delta_label": signed,
        "kp_delta_badge": badge,
        "kp_trend_direction": direction,
        "prev_day_kp": round(prev, 2),
    }


# ---------------------------------------------------------------------------
# HistoryStore Integration (history/space-archive.json)
# ---------------------------------------------------------------------------

def _normalize_designation(raw: Any) -> str:
    return _clean_text(str(raw or "")).upper()


def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load persisted asteroid dedup & solar telemetry history from local JSON or HistoryStore."""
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
    for day, row in active_store.recent_snapshots(now=now).items():
        meta = dict(row["data"])
        meta["kind"] = "daily_snapshot"
        if isinstance(meta.get("headline_asteroid"), dict):
            meta["headline_asteroid"] = meta["headline_asteroid"].get("designation")
        history["entries"][DAILY_SNAPSHOT_PREFIX + day] = {**row, "meta": meta}
    return history


def extract_history_context(
    history_data: dict[str, Any] | None,
    *,
    market_date: str,
    recent_asteroid_days: int = 7,
    max_telemetry_gap_days: int = 2,
) -> dict[str, Any]:
    """Extract yesterday's solar telemetry & recent headline asteroids strictly prior to ``market_date``.

    Ignoring entries on or after ``market_date`` makes same-day re-runs idempotent so a
    retry never compares against or deduplicates its own snapshot.
    """
    today = date.fromisoformat(market_date)
    entries = (history_data or {}).get("entries")
    if not isinstance(entries, dict):
        return {
            "prev_snapshot_date": None,
            "prev_days_gap": None,
            "prev_kp": None,
            "prev_solar_wind_km_s": None,
            "yesterday_headline_asteroid": None,
            "recent_headline_asteroids": [],
        }

    daily_snapshots: list[tuple[date, dict[str, Any]]] = []
    recent_asteroids_dated: list[tuple[date, str]] = []

    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        entry_date_raw = _clean_text(meta.get("market_date"))
        if not entry_date_raw and isinstance(key, str) and key.startswith(DAILY_SNAPSHOT_PREFIX):
            entry_date_raw = key.removeprefix(DAILY_SNAPSHOT_PREFIX).strip()
        if not entry_date_raw:
            recorded_dt = _parse_iso_utc(entry.get("recorded_at"))
            if recorded_dt is not None:
                entry_date_raw = recorded_dt.astimezone(CHANNEL_TZ).date().isoformat()
        if not entry_date_raw:
            continue
        try:
            entry_day = date.fromisoformat(entry_date_raw)
        except ValueError:
            continue
        if entry_day >= today:
            continue

        gap = (today - entry_day).days
        kind = _clean_text(meta.get("kind"))

        if kind == "daily_snapshot" or (isinstance(key, str) and key.startswith(DAILY_SNAPSHOT_PREFIX)):
            daily_snapshots.append((entry_day, meta))
            ast_des = _clean_text(meta.get("headline_asteroid"))
            if ast_des and gap <= recent_asteroid_days:
                recent_asteroids_dated.append((entry_day, ast_des))
        elif kind == "asteroid_headline" or (isinstance(key, str) and key.startswith(ASTEROID_HISTORY_PREFIX)):
            ast_des = _clean_text(meta.get("designation")) or (
                key.removeprefix(ASTEROID_HISTORY_PREFIX).strip()
                if isinstance(key, str) and key.startswith(ASTEROID_HISTORY_PREFIX)
                else ""
            )
            if ast_des and gap <= recent_asteroid_days:
                recent_asteroids_dated.append((entry_day, ast_des))

    daily_snapshots.sort(key=lambda item: item[0], reverse=True)
    recent_asteroids_dated.sort(key=lambda item: item[0], reverse=True)

    prev_snapshot_date: str | None = None
    prev_days_gap: int | None = None
    prev_kp: float | None = None
    prev_solar_wind_km_s: float | None = None
    yesterday_headline: str | None = None

    if daily_snapshots:
        latest_day, latest_meta = daily_snapshots[0]
        gap = (today - latest_day).days
        if gap <= max_telemetry_gap_days:
            prev_snapshot_date = latest_day.isoformat()
            prev_days_gap = gap
            prev_kp = _parse_finite_float(latest_meta.get("kp"))
            prev_solar_wind_km_s = _parse_finite_float(latest_meta.get("solar_wind_km_s"))
            candidate_des = _clean_text(latest_meta.get("headline_asteroid"))
            if candidate_des:
                yesterday_headline = candidate_des

    if not yesterday_headline and recent_asteroids_dated:
        latest_ast_day, latest_ast_des = recent_asteroids_dated[0]
        if (today - latest_ast_day).days <= max_telemetry_gap_days:
            yesterday_headline = latest_ast_des

    recent_unique: list[str] = []
    seen_norm: set[str] = set()
    for _day, des in recent_asteroids_dated:
        norm = _normalize_designation(des)
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            recent_unique.append(des)

    return {
        "prev_snapshot_date": prev_snapshot_date,
        "prev_days_gap": prev_days_gap,
        "prev_kp": prev_kp,
        "prev_solar_wind_km_s": prev_solar_wind_km_s,
        "yesterday_headline_asteroid": yesterday_headline,
        "recent_headline_asteroids": recent_unique,
    }


def build_history_record_spec(
    payload: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]], str]:
    """Return ``(item_ids, meta_by_id, commit_message)`` for space-archive history."""
    market_date = str(payload["market_date"])
    solar = payload.get("solar_weather") or {}
    sw = solar.get("solar_wind") if isinstance(solar.get("solar_wind"), dict) else None
    xray = solar.get("xray_flare") if isinstance(solar.get("xray_flare"), dict) else None
    asteroid = payload.get("asteroid") or {}
    closest = asteroid.get("closest") if isinstance(asteroid.get("closest"), dict) else None

    snapshot_key = f"{DAILY_SNAPSHOT_PREFIX}{market_date}"
    snapshot_meta: dict[str, Any] = {
        "kind": "daily_snapshot",
        "market_date": market_date,
        "kp": solar.get("kp"),
        "peak_24h_kp": solar.get("peak_24h_kp"),
        "storm_level": solar.get("storm_level"),
        "solar_wind_km_s": sw.get("speed_km_s") if sw else None,
        "xray_flare_class": xray.get("peak_class") if xray else None,
        "headline_asteroid": closest.get("designation") if closest else None,
        "asteroid_window_days": asteroid.get("window_days"),
    }

    item_ids: list[str] = [snapshot_key]
    meta_by_id: dict[str, dict[str, Any]] = {snapshot_key: snapshot_meta}

    if asteroid.get("available") and closest and _clean_text(closest.get("designation")):
        des = _clean_text(closest["designation"])
        ast_key = f"{ASTEROID_HISTORY_PREFIX}{des}"
        item_ids.append(ast_key)
        meta_by_id[ast_key] = {
            "kind": "asteroid_headline",
            "designation": des,
            "market_date": market_date,
            "distance_ld": closest.get("distance_ld"),
            "approach_time_raw": closest.get("approach_time_raw"),
        }

    commit_msg = f"Record space-archive telemetry & asteroid history for {market_date}"
    return item_ids, meta_by_id, commit_msg


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/space-archive.json``."""
    solar = payload.get("solar_weather") or {}
    sw = solar.get("solar_wind") if isinstance(solar.get("solar_wind"), dict) else None
    xray = solar.get("xray_flare") if isinstance(solar.get("xray_flare"), dict) else None
    launches = payload.get("launches") or {}
    primary_launch = launches.get("primary") if isinstance(launches.get("primary"), dict) else None
    asteroid = payload.get("asteroid") or {}
    closest = asteroid.get("closest") if isinstance(asteroid.get("closest"), dict) else None
    return {
        "market_date": str(payload.get("market_date") or ""),
        "kp": solar.get("kp"),
        "peak_24h_kp": solar.get("peak_24h_kp"),
        "storm_level": solar.get("storm_level"),
        "solar_wind_km_s": sw.get("speed_km_s") if sw else None,
        "xray_flare_class": xray.get("peak_class") if xray else None,
        "next_launch": {
            "name": primary_launch.get("short_name") or primary_launch.get("name"),
            "agency": primary_launch.get("agency"),
            "net_utc": primary_launch.get("net_utc"),
        } if primary_launch else None,
        "headline_asteroid": {
            "designation": closest.get("designation"),
            "distance_ld": closest.get("distance_ld"),
            "velocity_km_s": closest.get("velocity_km_s"),
        } if closest else None,
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    item_ids, meta_by_id, commit_msg = build_history_record_spec(payload)
    item_ids = [key for key in item_ids if not key.startswith(DAILY_SNAPSHOT_PREFIX)]
    meta_by_id = {key: meta_by_id[key] for key in item_ids}
    market_date = str(payload["market_date"])
    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel=CHANNEL_SLUG,
        item_ids=item_ids,
        meta_by_id=meta_by_id,
        ttl_days=HISTORY_TTL_DAYS,
        market_date=market_date,
        message=commit_msg,
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel=CHANNEL_SLUG,
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record space-archive snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def save_history_snapshot(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record daily solar telemetry (Kp, solar wind, X-ray flare) and headline asteroid to ``history/space-archive.json``."""
    item_ids, meta_by_id, commit_msg = build_history_record_spec(payload)
    ref_now = _utc_now(now)
    timestamp = ref_now.isoformat(timespec="seconds")
    day_str = history_store.toronto_date_str(ref_now)

    if history_file is not None:
        existing = load_history(history_file=history_file, now=ref_now)
        history_store.prune_entries(existing, ttl_days=HISTORY_TTL_DAYS, now=ref_now)
        for item_id in item_ids:
            existing["entries"][item_id] = {
                "recorded_at": timestamp,
                "date_toronto": day_str,
                "meta": meta_by_id[item_id],
            }
        existing["updated_at"] = timestamp
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return existing

    raise ValueError("Local history_file required. For publication use stage_pending_records and commit_after_upload.")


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


def build_launch_library_headers(api_token: str | None = None) -> dict[str, str]:
    """Build optional Launch Library 2 Authorization header from ``LL2_API_TOKEN``."""
    token = (
        os.environ.get(LL2_API_TOKEN_ENV, "")
        if api_token is None
        else str(api_token)
    ).strip()
    if not token:
        return {}
    return {"Authorization": f"Token {token}"}


def _parse_retry_after_seconds(
    retry_after: str | None,
    *,
    now: datetime | None = None,
) -> float | None:
    if not retry_after:
        return None
    text = str(retry_after).strip()
    if not text:
        return None
    numeric = _parse_finite_float(text)
    if numeric is not None:
        return max(0.0, numeric) if numeric >= 0.0 else None
    try:
        target_dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)
    else:
        target_dt = target_dt.astimezone(timezone.utc)
    return max(0.0, (target_dt - _utc_now(now)).total_seconds())


def _extract_http_status_and_retry_after(exc: Exception) -> tuple[int | None, str | None]:
    response = getattr(exc, "response", None)
    status_code: int | None = None
    headers: Any = None
    if response is not None:
        raw_status = getattr(response, "status_code", None)
        if isinstance(raw_status, int):
            status_code = raw_status
        headers = getattr(response, "headers", None)
    if status_code is None:
        raw_status = getattr(exc, "status_code", None)
        if isinstance(raw_status, int):
            status_code = raw_status
    if headers is None:
        headers = getattr(exc, "headers", None)

    retry_after: str | None = None
    if headers is not None and hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).strip().lower() == "retry-after":
                retry_after = str(value)
                break
    return status_code, retry_after


def _is_ll2_retryable_error(exc: Exception, status_code: int | None) -> bool:
    if status_code is not None:
        return status_code == 429 or 500 <= status_code < 600
    return isinstance(exc, requests.RequestException)


def _fetch_launch_library_raw(
    *,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    api_token: str | None = None,
    max_retries: int = LL2_MAX_RETRIES,
    backoff_base_seconds: float = LL2_BACKOFF_BASE_SECONDS,
    max_retry_delay_seconds: float = LL2_MAX_RETRY_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> Any:
    """Fetch Launch Library 2 JSON with optional token auth and up to 2 retries on 429/5xx."""
    headers = build_launch_library_headers(api_token)
    req_kwargs: dict[str, Any] = {
        "params": dict(LAUNCH_LIBRARY_PARAMS),
        "timeout": timeout,
        "user_agent": SPACE_ARCHIVE_USER_AGENT,
    }
    if headers:
        req_kwargs["headers"] = headers
    # Avoid nested retries inside shared.http_utils when using the default HTTP fetcher.
    if fetcher is http_utils.get_json:
        req_kwargs["max_attempts"] = 1

    retries = max(0, int(max_retries))
    total_attempts = 1 + retries
    for attempt in range(1, total_attempts + 1):
        try:
            return fetcher(LAUNCH_LIBRARY_URL, **req_kwargs)
        except Exception as exc:
            status_code, retry_after_raw = _extract_http_status_and_retry_after(exc)
            retryable = _is_ll2_retryable_error(exc, status_code)
            if retryable and attempt < total_attempts:
                retry_after = _parse_retry_after_seconds(retry_after_raw, now=now)
                if retry_after is not None:
                    delay = min(float(max_retry_delay_seconds), retry_after)
                else:
                    delay = min(
                        float(max_retry_delay_seconds),
                        float(backoff_base_seconds) * (2 ** (attempt - 1)),
                    )
                sleep_fn(delay)
                continue

            if status_code is not None and retryable and retries > 0:
                raise RuntimeError(
                    f"Launch Library 2 HTTP {status_code} after {attempt - 1} retries: {exc}"
                ) from exc
            raise

    raise RuntimeError("Launch Library 2 request exhausted retries")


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
    api_token: str | None = None,
    max_retries: int = LL2_MAX_RETRIES,
    backoff_base_seconds: float = LL2_BACKOFF_BASE_SECONDS,
    max_retry_delay_seconds: float = LL2_MAX_RETRY_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    raw = _fetch_launch_library_raw(
        timeout=timeout,
        fetcher=fetcher,
        api_token=api_token,
        max_retries=max_retries,
        backoff_base_seconds=backoff_base_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        sleep_fn=sleep_fn,
        now=now,
    )
    return parse_launch_library(raw, now=now)


# ---------------------------------------------------------------------------
# Module 3: NASA/JPL SBDB Close Approach Near-Earth Asteroids
# ---------------------------------------------------------------------------

_JPL_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_JPL_CD_RE = re.compile(
    r"^(\d{4})-([A-Za-z]{3})-(\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$"
)


def build_jpl_cad_params(
    *,
    days: int = JPL_CAD_PRIMARY_DAYS,
    dist_max: str = "0.05",
    limit: int = JPL_CAD_LIMIT,
) -> dict[str, Any]:
    """Build NASA/JPL SBDB CAD query params dict so ``+`` encodes strictly as ``%2B``."""
    window_days = int(days)
    if window_days <= 0:
        raise ValueError(f"JPL CAD days window must be positive, got {days!r}")
    return {
        "date-min": "now",
        "date-max": f"+{window_days}",
        "dist-max": str(dist_max),
        "sort": "dist",
        "limit": max(1, int(limit)),
    }


def encode_jpl_cad_url(params: Mapping[str, Any] | None = None) -> str:
    """Serialize the JPL CAD endpoint with explicit ``%2B`` encoding for ``+``."""
    if "?" in JPL_CAD_URL or "+" in JPL_CAD_URL:
        raise ValueError(f"JPL_CAD_URL must be a bare endpoint without query or '+': {JPL_CAD_URL!r}")
    resolved = dict(params) if params is not None else build_jpl_cad_params()
    return f"{JPL_CAD_URL}?{urlencode(resolved, safe='')}"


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


def _parse_jpl_approach_dt(raw_cd: str) -> datetime | None:
    text = _clean_text(raw_cd)
    if not text:
        return None
    match = _JPL_CD_RE.fullmatch(text)
    if match:
        year = int(match.group(1))
        month = _JPL_MONTH_MAP.get(match.group(2).lower())
        day = int(match.group(3))
        hour = int(match.group(4))
        minute = int(match.group(5))
        second = int(match.group(6) or 0)
        if month is not None:
            try:
                return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
            except ValueError:
                return None
    return _parse_iso_utc(text)


def _format_jpl_approach_time(raw_cd: str) -> str:
    text = _clean_text(raw_cd)
    if not text:
        return "近期窗口"
    dt = _parse_jpl_approach_dt(text)
    if dt is not None:
        return f"{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d} UTC"
    return text


def _format_distance_km(distance_km: int) -> str:
    if distance_km >= 10_000:
        return f"{distance_km / 10_000:.1f}万 km"
    return f"{distance_km:,} km"


def _parse_jpl_count(raw_count: Any) -> int:
    if raw_count is None or isinstance(raw_count, bool):
        return 0
    try:
        return max(0, int(str(raw_count).strip()))
    except (TypeError, ValueError):
        return 0


def _extract_jpl_cad_rows(
    payload: Any,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Extract normalized close-approach records and reported total count from a JPL CAD response.

    Returns ``([], 0)`` cleanly when the response reports zero matches (``count == 0`` or
    empty/omitted ``data``), allowing 48h -> 7d fallback without treating empty windows as
    malformed responses.
    """
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from NASA/JPL SBDB CAD API, got {type(payload).__name__}")

    reported_count = _parse_jpl_count(payload.get("count"))
    fields = payload.get("fields")
    rows = payload.get("data")

    if reported_count == 0 and (rows is None or rows == []):
        return [], 0
    if isinstance(rows, list) and not rows:
        return [], reported_count
    if not isinstance(fields, list) or not fields:
        raise ValueError("NASA/JPL SBDB CAD response missing 'fields' list")
    if not isinstance(rows, list):
        raise ValueError("NASA/JPL SBDB CAD response missing 'data' list")

    now_utc = _utc_now(now) if now is not None else None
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
        approach_dt = _parse_jpl_approach_dt(raw_cd)
        hours_to_approach: float | None = None
        is_within_24h = False
        if now_utc is not None and approach_dt is not None:
            hours_to_approach = round((approach_dt - now_utc).total_seconds() / 3600.0, 2)
            is_within_24h = -1.0 <= hours_to_approach <= 24.0
        abs_mag = _parse_finite_float(rec.get("h"))

        approaches.append(
            {
                "designation": designation,
                "approach_time_raw": raw_cd,
                "approach_time_utc": approach_dt.isoformat().replace("+00:00", "Z") if approach_dt else None,
                "approach_time_label": _format_jpl_approach_time(raw_cd),
                "hours_to_approach": hours_to_approach,
                "is_within_24h": is_within_24h,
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
    # Deduplicate same designation within one response, keeping its closest pass.
    deduped: list[dict[str, Any]] = []
    seen_des: set[str] = set()
    for item in approaches:
        norm = _normalize_designation(item["designation"])
        if norm in seen_des:
            continue
        seen_des.add(norm)
        deduped.append(item)

    return deduped, max(reported_count, len(deduped))


def select_headline_asteroid(
    candidates: list[dict[str, Any]],
    *,
    yesterday_headline: str | None = None,
    recent_headlines: list[str] | set[str] | tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select the daily headline asteroid using 24h-first + cross-day dedup priority.

    Priority order (candidates already sorted ascending by distance_au):
    1. Closest today (<=24h) asteroid not recently headlined (past 7d).
    2. Closest today (<=24h) asteroid not headlined yesterday.
    3. Closest candidate in pool not recently headlined (past 7d).
    4. Closest candidate in pool not headlined yesterday.
    5. Reuse yesterday's headline ONLY when no non-yesterday candidate remains
       (e.g. candidate pool has only 1 asteroid).
    """
    if not candidates:
        raise ValueError("Cannot select headline asteroid from empty candidate pool")

    ordered = sorted(candidates, key=lambda item: item["distance_au"])
    yesterday_key = _normalize_designation(yesterday_headline)
    recent_keys = {_normalize_designation(x) for x in (recent_headlines or ()) if _normalize_designation(x)}
    if yesterday_key:
        recent_keys.add(yesterday_key)

    today_pool = [item for item in ordered if item.get("is_within_24h")]
    today_not_recent = [item for item in today_pool if _normalize_designation(item["designation"]) not in recent_keys]
    today_not_yesterday = [item for item in today_pool if _normalize_designation(item["designation"]) != yesterday_key]
    pool_not_recent = [item for item in ordered if _normalize_designation(item["designation"]) not in recent_keys]
    pool_not_yesterday = [item for item in ordered if _normalize_designation(item["designation"]) != yesterday_key]

    if today_not_recent:
        chosen = today_not_recent[0]
        reason = "today_24h_closest"
        reused = False
    elif today_not_yesterday:
        chosen = today_not_yesterday[0]
        reason = "today_24h_not_yesterday"
        reused = False
    elif pool_not_recent:
        chosen = pool_not_recent[0]
        reason = "pool_unseen_recent"
        reused = False
    elif pool_not_yesterday:
        chosen = pool_not_yesterday[0]
        reason = "pool_not_yesterday"
        reused = False
    else:
        chosen = today_pool[0] if today_pool else ordered[0]
        reason = "single_candidate_reuse"
        reused = bool(yesterday_key and _normalize_designation(chosen["designation"]) == yesterday_key)

    chosen_key = _normalize_designation(chosen["designation"])
    dedup_skipped = [
        item["designation"]
        for item in ordered
        if _normalize_designation(item["designation"]) != chosen_key
        and _normalize_designation(item["designation"]) in recent_keys
        and item["distance_au"] < chosen["distance_au"]
    ]
    return chosen, {
        "selection_reason": reason,
        "dedup_reused": reused,
        "dedup_skipped": dedup_skipped,
        "candidate_pool_size": len(ordered),
    }


def _assemble_asteroid_result(
    primary_rows: list[dict[str, Any]],
    *,
    max_items: int = MAX_ASTEROID_APPROACHES,
    yesterday_headline: str | None = None,
    recent_headlines: list[str] | set[str] | tuple[str, ...] | None = None,
    window_days: int = JPL_CAD_PRIMARY_DAYS,
    fallback_to_7d: bool = False,
    weekly_approach_count: int | None = None,
    weekly_count_scope: str = "7d",
    supplemental_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not primary_rows:
        raise ValueError("NASA/JPL SBDB CAD payload contains no valid close-approach records")

    chosen, selection_meta = select_headline_asteroid(
        primary_rows,
        yesterday_headline=yesterday_headline,
        recent_headlines=recent_headlines,
    )
    chosen_key = _normalize_designation(chosen["designation"])
    selected: list[dict[str, Any]] = [chosen]
    seen_keys = {chosen_key}

    target_limit = max(1, int(max_items))
    for item in primary_rows:
        if len(selected) >= target_limit:
            break
        key = _normalize_designation(item["designation"])
        if key not in seen_keys:
            seen_keys.add(key)
            selected.append(item)

    if supplemental_rows and len(selected) < target_limit:
        for item in sorted(supplemental_rows, key=lambda rec: rec["distance_au"]):
            if len(selected) >= target_limit:
                break
            key = _normalize_designation(item["designation"])
            if key not in seen_keys:
                seen_keys.add(key)
                selected.append(item)

    resolved_weekly_count = (
        max(int(weekly_approach_count), len(primary_rows))
        if weekly_approach_count is not None
        else len(primary_rows)
    )
    weekly_count_label = (
        f"本周 {resolved_weekly_count} 颗近地飞掠"
        if weekly_count_scope == "7d"
        else f"48h {resolved_weekly_count} 颗近地飞掠"
    )
    window_label = "未来 7 天兜底" if fallback_to_7d else "未来 48 小时优先"

    return {
        "available": True,
        "count": len(selected),
        "closest": selected[0],
        "approaches": selected,
        "window_days": int(window_days),
        "window_label": window_label,
        "fallback_to_7d": bool(fallback_to_7d),
        "weekly_approach_count": resolved_weekly_count,
        "weekly_count_scope": weekly_count_scope,
        "weekly_count_label": weekly_count_label,
        **selection_meta,
    }


def parse_jpl_cad(
    payload: Any,
    *,
    max_items: int = MAX_ASTEROID_APPROACHES,
    now: datetime | None = None,
    yesterday_headline: str | None = None,
    recent_headlines: list[str] | set[str] | tuple[str, ...] | None = None,
    window_days: int = JPL_CAD_PRIMARY_DAYS,
    fallback_to_7d: bool = False,
    weekly_approach_count: int | None = None,
    weekly_count_scope: str = "7d",
    supplemental_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse NASA/JPL SBDB Close Approach API payload and select headline asteroid."""
    rows, reported_count = _extract_jpl_cad_rows(payload, now=now)
    if not rows:
        raise ValueError("NASA/JPL SBDB CAD response contains no close-approach rows")
    resolved_weekly = weekly_approach_count if weekly_approach_count is not None else reported_count
    return _assemble_asteroid_result(
        rows,
        max_items=max_items,
        yesterday_headline=yesterday_headline,
        recent_headlines=recent_headlines,
        window_days=window_days,
        fallback_to_7d=fallback_to_7d,
        weekly_approach_count=resolved_weekly,
        weekly_count_scope=weekly_count_scope,
        supplemental_rows=supplemental_rows,
    )


def fetch_closest_asteroid(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    yesterday_headline: str | None = None,
    recent_headlines: list[str] | set[str] | tuple[str, ...] | None = None,
    fetch_weekly_count: bool = True,
) -> dict[str, Any]:
    """Fetch JPL CAD close approaches with 48h-first -> 7d fallback and cross-day dedup."""
    now_utc = _utc_now(now)
    raw_48h = fetcher(
        JPL_CAD_URL,
        params=build_jpl_cad_params(days=JPL_CAD_PRIMARY_DAYS),
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    rows_48h, count_48h = _extract_jpl_cad_rows(raw_48h, now=now_utc)

    if rows_48h:
        weekly_count = count_48h
        weekly_scope = "48h"
        supplemental_rows: list[dict[str, Any]] = []
        if fetch_weekly_count:
            try:
                raw_7d = fetcher(
                    JPL_CAD_URL,
                    params=build_jpl_cad_params(days=JPL_CAD_FALLBACK_DAYS),
                    timeout=timeout,
                    user_agent=SPACE_ARCHIVE_USER_AGENT,
                )
                rows_7d, count_7d = _extract_jpl_cad_rows(raw_7d, now=now_utc)
                weekly_count = max(count_7d, len(rows_7d), len(rows_48h))
                weekly_scope = "7d"
                supplemental_rows = rows_7d
            except Exception:
                pass
        return _assemble_asteroid_result(
            rows_48h,
            yesterday_headline=yesterday_headline,
            recent_headlines=recent_headlines,
            window_days=JPL_CAD_PRIMARY_DAYS,
            fallback_to_7d=False,
            weekly_approach_count=weekly_count,
            weekly_count_scope=weekly_scope,
            supplemental_rows=supplemental_rows,
        )

    raw_7d = fetcher(
        JPL_CAD_URL,
        params=build_jpl_cad_params(days=JPL_CAD_FALLBACK_DAYS),
        timeout=timeout,
        user_agent=SPACE_ARCHIVE_USER_AGENT,
    )
    rows_7d, count_7d = _extract_jpl_cad_rows(raw_7d, now=now_utc)
    if not rows_7d:
        raise ValueError("NASA/JPL SBDB CAD returned no close approaches in 48h or 7d window")

    return _assemble_asteroid_result(
        rows_7d,
        yesterday_headline=yesterday_headline,
        recent_headlines=recent_headlines,
        window_days=JPL_CAD_FALLBACK_DAYS,
        fallback_to_7d=True,
        weekly_approach_count=max(count_7d, len(rows_7d)),
        weekly_count_scope="7d",
    )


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


def _build_solar_telemetry_brief(solar_weather: dict[str, Any]) -> str:
    parts: list[str] = []
    sw = solar_weather.get("solar_wind") if isinstance(solar_weather.get("solar_wind"), dict) else None
    if sw and sw.get("delta_24h_badge"):
        parts.append(f"风速{sw['delta_24h_badge']}")
    if solar_weather.get("kp_delta_badge"):
        parts.append(f"Kp{solar_weather['kp_delta_badge']}")
    xray = solar_weather.get("xray_flare") if isinstance(solar_weather.get("xray_flare"), dict) else None
    if xray and xray.get("available"):
        if xray.get("peak_class"):
            parts.append(f"24h耀斑 {xray['peak_class']}")
        else:
            parts.append(str(xray.get("display_label") or "24h 无显著耀斑"))
    return " · ".join(parts)


def build_daily_payload(
    *,
    noaa_kp_raw: Any = None,
    solar_wind_raw: Any = None,
    xray_flare_raw: Any = None,
    launches_raw: Any = None,
    jpl_cad_raw: Any = None,
    jpl_cad_weekly_raw: Any = None,
    noaa_kp_error: str | None = None,
    solar_wind_error: str | None = None,
    xray_flare_error: str | None = None,
    launches_error: str | None = None,
    asteroid_error: str | None = None,
    asteroid_window_days: int | None = None,
    asteroid_fallback_to_7d: bool = False,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
    solar_wind_source_url: str = NOAA_SOLAR_WIND_URL,
    xray_flare_source_url: str = NOAA_XRAY_FLARE_URL,
) -> dict[str, Any]:
    """Assemble and quality-gate the daily space-archive payload from raw API outputs."""
    now_utc = _utc_now(now)
    market_date = now_utc.astimezone(CHANNEL_TZ).date().isoformat()
    history_ctx = extract_history_context(history_data, market_date=market_date)
    errors: list[str] = []

    # 1. NOAA SWPC Kp (mandatory) + Solar Wind & X-ray flare (optional graceful degradation)
    solar_weather: dict[str, Any]
    if noaa_kp_error:
        errors.append(f"noaa_kp: {noaa_kp_error}")
        solar_weather = {"available": False, "kp": None, "solar_wind": None, "xray_flare": None}
    else:
        try:
            kp_data = parse_noaa_kp(noaa_kp_raw, now=now_utc)
            kp_delta = compute_kp_delta(
                kp_data["kp"],
                history_ctx["prev_kp"],
                prev_days_gap=history_ctx["prev_days_gap"],
            )
            solar_weather = {
                "available": True,
                **kp_data,
                **kp_delta,
                "prev_day_date": history_ctx["prev_snapshot_date"],
                "solar_wind": None,
                "xray_flare": None,
            }
        except Exception as exc:
            errors.append(f"noaa_kp: {exc}")
            solar_weather = {"available": False, "kp": None, "solar_wind": None, "xray_flare": None}

    if solar_wind_error:
        errors.append(f"noaa_solar_wind: {solar_wind_error}")
    elif solar_wind_raw is not None:
        try:
            sw_parsed = parse_solar_wind_plasma(
                solar_wind_raw, now=now_utc, source_url=solar_wind_source_url
            )
            sw_delta = compute_solar_wind_delta(
                sw_parsed["speed_km_s"],
                history_ctx["prev_solar_wind_km_s"],
                prev_days_gap=history_ctx["prev_days_gap"],
            )
            solar_weather["solar_wind"] = {**sw_parsed, **sw_delta}
        except Exception as exc:
            errors.append(f"noaa_solar_wind: {exc}")
            solar_weather["solar_wind"] = None
    else:
        errors.append("noaa_solar_wind: missing payload")

    if xray_flare_error:
        errors.append(f"noaa_xray_flare: {xray_flare_error}")
    elif xray_flare_raw is not None:
        try:
            solar_weather["xray_flare"] = parse_noaa_xray_flares(
                xray_flare_raw,
                now=now_utc,
                source_url=xray_flare_source_url,
            )
        except Exception as exc:
            errors.append(f"noaa_xray_flare: {exc}")
            solar_weather["xray_flare"] = None

    if solar_weather.get("available"):
        solar_weather["telemetry_brief"] = _build_solar_telemetry_brief(solar_weather)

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

    # 3. NASA/JPL SBDB Close Approach (48h-first -> 7d fallback + history dedup)
    if asteroid_error:
        errors.append(f"asteroid: {asteroid_error}")
        asteroid: dict[str, Any] = {
            "available": False,
            "count": 0,
            "closest": None,
            "approaches": [],
            "weekly_approach_count": 0,
            "weekly_count_label": None,
            "degraded_reason": asteroid_error,
        }
    else:
        try:
            primary_rows, primary_count = _extract_jpl_cad_rows(jpl_cad_raw, now=now_utc)
            weekly_rows: list[dict[str, Any]] = []
            weekly_reported = 0
            if jpl_cad_weekly_raw is not None:
                try:
                    weekly_rows, weekly_reported = _extract_jpl_cad_rows(jpl_cad_weekly_raw, now=now_utc)
                except Exception:
                    weekly_rows, weekly_reported = [], 0

            if primary_rows:
                win_days = asteroid_window_days or JPL_CAD_PRIMARY_DAYS
                used_fallback = bool(asteroid_fallback_to_7d)
                if jpl_cad_weekly_raw is not None and (weekly_reported > 0 or weekly_rows):
                    weekly_total = max(weekly_reported, len(weekly_rows), len(primary_rows))
                    weekly_scope = "7d"
                else:
                    weekly_total = max(primary_count, len(primary_rows))
                    weekly_scope = "7d" if win_days >= JPL_CAD_FALLBACK_DAYS else "48h"
                asteroid = _assemble_asteroid_result(
                    primary_rows,
                    yesterday_headline=history_ctx["yesterday_headline_asteroid"],
                    recent_headlines=history_ctx["recent_headline_asteroids"],
                    window_days=win_days,
                    fallback_to_7d=used_fallback,
                    weekly_approach_count=weekly_total,
                    weekly_count_scope=weekly_scope,
                    supplemental_rows=weekly_rows,
                )
            elif weekly_rows:
                asteroid = _assemble_asteroid_result(
                    weekly_rows,
                    yesterday_headline=history_ctx["yesterday_headline_asteroid"],
                    recent_headlines=history_ctx["recent_headline_asteroids"],
                    window_days=JPL_CAD_FALLBACK_DAYS,
                    fallback_to_7d=True,
                    weekly_approach_count=max(weekly_reported, len(weekly_rows)),
                    weekly_count_scope="7d",
                )
            else:
                raise ValueError("NASA/JPL SBDB CAD response contains no close-approach rows")
        except Exception as exc:
            errors.append(f"asteroid: {exc}")
            asteroid = {
                "available": False,
                "count": 0,
                "closest": None,
                "approaches": [],
                "weekly_approach_count": 0,
                "weekly_count_label": None,
                "degraded_reason": str(exc),
            }

    quality_gate = validate_quality_gate(
        solar_weather=solar_weather,
        launches=launches,
        asteroid=asteroid,
        errors=errors,
    )

    sw_dict = solar_weather.get("solar_wind") or {}
    xray_dict = solar_weather.get("xray_flare") or {}
    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "board_title": BOARD_TITLE,
        "market_date": market_date,
        "generated_at": now_utc.isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "history_context": history_ctx,
        "summary": {
            "headline": _build_daily_headline(solar_weather, launches, asteroid),
            "storm_level": solar_weather["storm_level"],
            "storm_label": solar_weather["storm_label"],
            "kp": solar_weather["kp"],
            "kp_delta_24h": solar_weather.get("kp_delta_24h"),
            "solar_wind_km_s": sw_dict.get("speed_km_s"),
            "solar_wind_delta_24h_km_s": sw_dict.get("delta_24h_km_s"),
            "solar_wind_delta_24h_label": sw_dict.get("delta_24h_label"),
            "xray_flare_class": xray_dict.get("peak_class"),
            "next_launch_countdown": (launches.get("primary") or {}).get("countdown_label"),
            "next_launch_agency": (launches.get("primary") or {}).get("agency"),
            "closest_asteroid_des": (asteroid.get("closest") or {}).get("designation"),
            "closest_asteroid_ld": (asteroid.get("closest") or {}).get("distance_ld"),
            "weekly_asteroid_count": asteroid.get("weekly_approach_count"),
            "asteroid_window_days": asteroid.get("window_days"),
            "asteroid_fallback_to_7d": asteroid.get("fallback_to_7d"),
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
    allow_xray_flare: bool = True,
    history_data: dict[str, Any] | None = None,
    ll2_api_token: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch all three official sources live and assemble the quality-gated payload."""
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
            # Validate freshness and speed before accepting; stale or all-null
            # primary feeds must fall back rather than be labeled real-time.
            parse_solar_wind_plasma(candidate_raw, now=now_utc, source_url=candidate_url)
            solar_wind_raw = candidate_raw
            solar_wind_url = candidate_url
            sw_errors.clear()
            break
        except Exception as exc:
            sw_errors.append(f"{candidate_url}: {exc}")
    if solar_wind_raw is None:
        solar_wind_error = "; ".join(sw_errors) or "solar wind unavailable"

    xray_flare_raw: Any = None
    xray_flare_error: str | None = None
    xray_flare_url = NOAA_XRAY_FLARE_URL
    if allow_xray_flare:
        xray_errors: list[str] = []
        for candidate_url in (NOAA_XRAY_FLARE_URL, *NOAA_XRAY_FLARE_FALLBACK_URLS):
            try:
                candidate_raw = fetcher(
                    candidate_url,
                    timeout=timeout,
                    user_agent=SPACE_ARCHIVE_USER_AGENT,
                )
                parse_noaa_xray_flares(candidate_raw, now=now_utc, source_url=candidate_url)
                xray_flare_raw = candidate_raw
                xray_flare_url = candidate_url
                xray_errors.clear()
                break
            except Exception as exc:
                xray_errors.append(f"{candidate_url}: {exc}")
        if xray_flare_raw is None and xray_errors:
            xray_flare_error = "; ".join(xray_errors)

    launches_raw: Any = None
    launches_error: str | None = None
    try:
        launches_raw = _fetch_launch_library_raw(
            timeout=timeout,
            fetcher=fetcher,
            api_token=ll2_api_token,
            sleep_fn=sleep_fn,
            now=now_utc,
        )
    except Exception as exc:
        launches_error = str(exc)

    jpl_cad_raw: Any = None
    jpl_cad_weekly_raw: Any = None
    asteroid_window_days: int = JPL_CAD_PRIMARY_DAYS
    asteroid_fallback_to_7d = False
    asteroid_error: str | None = None
    try:
        raw_48h = fetcher(
            JPL_CAD_URL,
            params=build_jpl_cad_params(days=JPL_CAD_PRIMARY_DAYS),
            timeout=timeout,
            user_agent=SPACE_ARCHIVE_USER_AGENT,
        )
        rows_48h, _count_48h = _extract_jpl_cad_rows(raw_48h, now=now_utc)
        if rows_48h:
            jpl_cad_raw = raw_48h
            asteroid_window_days = JPL_CAD_PRIMARY_DAYS
            asteroid_fallback_to_7d = False
            try:
                jpl_cad_weekly_raw = fetcher(
                    JPL_CAD_URL,
                    params=build_jpl_cad_params(days=JPL_CAD_FALLBACK_DAYS),
                    timeout=timeout,
                    user_agent=SPACE_ARCHIVE_USER_AGENT,
                )
            except Exception:
                jpl_cad_weekly_raw = None
        else:
            raw_7d = fetcher(
                JPL_CAD_URL,
                params=build_jpl_cad_params(days=JPL_CAD_FALLBACK_DAYS),
                timeout=timeout,
                user_agent=SPACE_ARCHIVE_USER_AGENT,
            )
            jpl_cad_raw = raw_7d
            jpl_cad_weekly_raw = raw_7d
            asteroid_window_days = JPL_CAD_FALLBACK_DAYS
            asteroid_fallback_to_7d = True
    except Exception as exc:
        asteroid_error = str(exc)

    return build_daily_payload(
        noaa_kp_raw=noaa_kp_raw,
        solar_wind_raw=solar_wind_raw,
        xray_flare_raw=xray_flare_raw,
        launches_raw=launches_raw,
        jpl_cad_raw=jpl_cad_raw,
        jpl_cad_weekly_raw=jpl_cad_weekly_raw,
        noaa_kp_error=noaa_kp_error,
        solar_wind_error=solar_wind_error,
        xray_flare_error=xray_flare_error,
        launches_error=launches_error,
        asteroid_error=asteroid_error,
        asteroid_window_days=asteroid_window_days,
        asteroid_fallback_to_7d=asteroid_fallback_to_7d,
        history_data=history_data,
        now=now_utc,
        source_mode="live",
        solar_wind_source_url=solar_wind_url,
        xray_flare_source_url=xray_flare_url,
    )


# ---------------------------------------------------------------------------
# Deterministic offline synthetic demo fixtures
# ---------------------------------------------------------------------------

def demo_raw_sources(now: datetime | None = None) -> dict[str, Any]:
    """Build realistic offline fixtures matching live NOAA, LL2 v2.3.0, and JPL SBDB schemas."""
    now_utc = _utc_now(now)
    market_day = now_utc.astimezone(CHANNEL_TZ).date()
    prev_day = (market_day - timedelta(days=1)).isoformat()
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

    xray_flare_raw = [
        {
            "begin_time": (now_utc - timedelta(hours=11)).isoformat().replace("+00:00", "Z"),
            "max_time": (now_utc - timedelta(hours=10, minutes=48)).isoformat().replace("+00:00", "Z"),
            "end_time": (now_utc - timedelta(hours=10, minutes=30)).isoformat().replace("+00:00", "Z"),
            "begin_class": "B8.2",
            "max_class": "C4.2",
            "end_class": "C1.1",
            "max_xrlong": 4.2e-6,
            "satellite": 18,
        },
        {
            "begin_time": (now_utc - timedelta(hours=4)).isoformat().replace("+00:00", "Z"),
            "max_time": (now_utc - timedelta(hours=3, minutes=50)).isoformat().replace("+00:00", "Z"),
            "end_time": (now_utc - timedelta(hours=3, minutes=35)).isoformat().replace("+00:00", "Z"),
            "begin_class": "B6.0",
            "max_class": "C2.1",
            "end_class": "B9.4",
            "max_xrlong": 2.1e-6,
            "satellite": 18,
        },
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

    cad_fields = ["des", "orbit_id", "jd", "cd", "dist", "dist_min", "dist_max", "v_rel", "v_inf", "t_sigma_f", "h"]
    row_ya3 = [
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
    ]
    row_xp5 = [
        "2026 XP5",
        "2",
        "2461409.152",
        (now_utc + timedelta(hours=30)).strftime("%Y-%b-%d %H:%M"),
        "0.009792",
        "0.009791",
        "0.009793",
        "20.74",
        "20.73",
        "< 00:01",
        "23.80",
    ]
    row_xo9 = [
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
    ]

    jpl_cad_raw = {
        "signature": {"source": "NASA/JPL SBDB Close Approach Data API", "version": "1.5"},
        "count": 2,
        "fields": cad_fields,
        "data": [row_ya3, row_xp5],
    }

    jpl_cad_weekly_raw = {
        "signature": {"source": "NASA/JPL SBDB Close Approach Data API", "version": "1.5"},
        "count": 7,
        "fields": cad_fields,
        "data": [row_ya3, row_xp5, row_xo9],
    }

    history_data = {
        "version": history_store.SCHEMA_VERSION,
        "channel": CHANNEL_SLUG,
        "updated_at": (now_utc - timedelta(days=1)).isoformat(timespec="seconds"),
        "entries": {
            f"{DAILY_SNAPSHOT_PREFIX}{prev_day}": {
                "recorded_at": (now_utc - timedelta(days=1)).isoformat(timespec="seconds"),
                "meta": {
                    "kind": "daily_snapshot",
                    "market_date": prev_day,
                    "kp": 4.33,
                    "solar_wind_km_s": 527.4,
                    "xray_flare_class": "B9.5",
                    "headline_asteroid": "2026 YD1",
                },
            }
        },
    }

    return {
        "noaa_kp_raw": noaa_kp_raw,
        "solar_wind_raw": solar_wind_raw,
        "xray_flare_raw": xray_flare_raw,
        "launches_raw": launches_raw,
        "jpl_cad_raw": jpl_cad_raw,
        "jpl_cad_weekly_raw": jpl_cad_weekly_raw,
        "history_data": history_data,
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
    parser.add_argument(
        "--history-file",
        default="",
        help="Optional local JSON path instead of upload-state history/space-archive.json.",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading/writing HistoryStore (useful for local dry runs).",
    )
    args = parser.parse_args(argv)

    now_utc = _utc_now()
    history_file = Path(args.history_file) if args.history_file.strip() else None

    if args.demo:
        fixtures = demo_raw_sources(now=now_utc)
        payload = build_daily_payload(
            **fixtures,
            now=now_utc,
            source_mode="demo",
        )
    else:
        history_data: dict[str, Any] | None = None
        if not args.no_history:
            try:
                history_data = load_history(history_file=history_file, now=now_utc)
            except state_sync.StateSyncError as exc:
                print(
                    f"WARNING: failed to load history/{CHANNEL_SLUG}.json ({exc}); continuing without history.",
                    file=sys.stderr,
                    flush=True,
                )
        payload = collect_live_payload(now=now_utc, history_data=history_data)

    output_path = write_payload(payload, Path(args.output))
    if not args.demo and not args.no_history:
        stage_pending_records(payload, output_path.parent)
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
