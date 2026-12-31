"""Rank local calendar-day forecasts and current air quality across seven Toronto editions."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, http_utils

CHANNEL_SLUG = "global-cities"
CHANNEL_NAME = "全球城市档案"
BOARD_TITLE = "今日全球城市极温 & 空气质量红黑榜"
DATA_ATTRIBUTION = "Data: Open-Meteo (CC BY 4.0)"
SOURCE_DISCLAIMER = DATA_ATTRIBUTION

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_CITIES_PATH = CHANNEL_DIR / "cities.json"
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

GLOBAL_CITIES_USER_AGENT = (
    "GlobalCitiesAtlas/2.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "daily-160-city-extremes-short)"
)

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
DAILY_FIELDS = ("temperature_2m_max", "temperature_2m_min", "wind_speed_10m_max",
                "precipitation_sum", "weather_code")
DEFAULT_BATCH_SIZE = 80
DEFAULT_BATCH_SLEEP_SECONDS = 0.0
DEFAULT_REQUEST_TIMEOUT = 35.0
OPEN_METEO_PER_MINUTE_QUOTA = 600

MIN_VALID_COVERAGE_RATIO = 0.80
TOP_LIMIT = 3
MAX_TOP_CITIES_PER_COUNTRY = 1
MIN_TEMP_C = -95.0
MAX_TEMP_C = 65.0
MIN_AQI = 0.0
MAX_AQI = 1000.0
MIN_PM25 = 0.0
MAX_PM25 = 2000.0

WMO_WEATHER_CODES: dict[int, tuple[str, str]] = {
    0: ("晴朗", "clear"),
    1: ("大部晴朗", "clear"),
    2: ("局部多云", "partly_cloudy"),
    3: ("阴天", "cloudy"),
    45: ("轻雾", "fog"),
    48: ("冻雾", "fog"),
    51: ("小毛毛雨", "rain"),
    53: ("毛毛雨", "rain"),
    55: ("浓毛毛雨", "rain"),
    56: ("轻冻毛雨", "snow"),
    57: ("浓冻毛雨", "snow"),
    61: ("小雨", "rain"),
    63: ("中雨", "rain"),
    65: ("大雨", "rain"),
    66: ("小冻雨", "snow"),
    67: ("大冻雨", "snow"),
    71: ("小雪", "snow"),
    73: ("中雪", "snow"),
    75: ("大雪", "snow"),
    77: ("雪粒", "snow"),
    80: ("小阵雨", "rain"),
    81: ("中阵雨", "rain"),
    82: ("强阵雨", "rain"),
    85: ("小阵雪", "snow"),
    86: ("强阵雪", "snow"),
    95: ("雷暴", "storm"),
    96: ("雷暴伴雹", "storm"),
    99: ("强雷暴雹", "storm"),
}


# ---------------------------------------------------------------------------
# Low-level numeric, coordinate & classification helpers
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


def _parse_int_code(raw: Any) -> int | None:
    val = _parse_finite_float(raw)
    if val is None:
        return None
    rounded = int(round(val))
    if abs(val - rounded) > 1e-6:
        return None
    return rounded


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def format_coords(lat: float, lon: float) -> str:
    """Format geographic latitude/longitude cleanly as e.g. '43.65°N, 79.38°W'."""
    lat_val = _parse_finite_float(lat)
    lon_val = _parse_finite_float(lon)
    if lat_val is None or lon_val is None:
        raise ValueError(f"Invalid coordinates: lat={lat!r}, lon={lon!r}")
    if not (-90.0 <= lat_val <= 90.0) or not (-180.0 <= lon_val <= 180.0):
        raise ValueError(f"Out-of-range coordinates: lat={lat_val}, lon={lon_val}")
    lat_hemi = "N" if lat_val >= 0 else "S"
    lon_hemi = "E" if lon_val >= 0 else "W"
    return f"{abs(lat_val):.2f}°{lat_hemi}, {abs(lon_val):.2f}°{lon_hemi}"


def format_temp_c(temp_c: float) -> str:
    """Format temperature cleanly with sign preservation (avoiding '-0.0°C')."""
    rounded = round(float(temp_c), 1)
    if rounded == 0.0:
        rounded = 0.0
    sign = "+" if rounded > 0 else ""
    return f"{sign}{rounded:.1f}°C"


def describe_wmo_code(code: int | None) -> dict[str, Any]:
    """Map an Open-Meteo WMO weather interpretation code to a Chinese label & icon key."""
    if code is None:
        return {"code": None, "label_zh": "实测", "icon": "unknown"}
    label_zh, icon = WMO_WEATHER_CODES.get(code, (f"WMO {code}", "unknown"))
    return {"code": code, "label_zh": label_zh, "icon": icon}


def classify_us_aqi(aqi: int | float) -> dict[str, Any]:
    """Classify US AQI into official EPA 6-tier Chinese labels and visual severity codes."""
    val = _parse_finite_float(aqi)
    if val is None or val < 0:
        raise ValueError(f"Invalid US AQI value: {aqi!r}")
    score = int(round(val))
    if score <= 50:
        return {"aqi_level": "优", "aqi_code": "good", "aqi_tier": 1}
    if score <= 100:
        return {"aqi_level": "良", "aqi_code": "moderate", "aqi_tier": 2}
    if score <= 150:
        return {"aqi_level": "轻度污染", "aqi_code": "usg", "aqi_tier": 3}
    if score <= 200:
        return {"aqi_level": "中度污染", "aqi_code": "unhealthy", "aqi_tier": 4}
    if score <= 300:
        return {"aqi_level": "重度污染", "aqi_code": "very_unhealthy", "aqi_tier": 5}
    return {"aqi_level": "严重污染", "aqi_code": "hazardous", "aqi_tier": 6}


# ---------------------------------------------------------------------------
# Static City Pool & Chunked GET Builders
# ---------------------------------------------------------------------------

def load_cities(cities_path: Path = DEFAULT_CITIES_PATH) -> list[dict[str, Any]]:
    """Load and strictly validate the static global city pool from ``cities.json``."""
    raw = json.loads(Path(cities_path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("cities")
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"Invalid cities.json root type: {type(raw).__name__}")

    if not isinstance(items, list) or not items:
        raise ValueError("cities.json must contain a non-empty 'cities' list")

    cities: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"City #{idx + 1} must be a JSON object")
        city_id = _clean_text(entry.get("id"))
        name_zh = _clean_text(entry.get("name_zh"))
        country_zh = _clean_text(entry.get("country_zh"))
        country_code = _clean_text(entry.get("country_code")).upper()
        continent = _clean_text(entry.get("continent"))
        region = _clean_text(entry.get("region")) or continent
        lat = _parse_finite_float(entry.get("latitude"))
        lon = _parse_finite_float(entry.get("longitude"))

        if not city_id or not name_zh or not country_zh or not continent:
            raise ValueError(f"City #{idx + 1} missing required metadata fields: {entry!r}")
        if city_id in seen_ids:
            raise ValueError(f"Duplicate city id in cities.json: {city_id!r}")
        if lat is None or lon is None or not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            raise ValueError(f"City {city_id!r} has invalid coordinates: lat={lat!r}, lon={lon!r}")

        seen_ids.add(city_id)
        geoname_id = _parse_int_code(entry.get("geoname_id"))
        population = _parse_int_code(entry.get("population"))
        cities.append(
            {
                "id": city_id,
                "geoname_id": geoname_id,
                "name_zh": name_zh,
                "name_en": _clean_text(entry.get("name_en")) or city_id,
                "country_code": country_code or country_zh,
                "country_zh": country_zh,
                "country_en": _clean_text(entry.get("country_en")) or country_zh,
                "continent": continent,
                "region": region,
                "latitude": round(lat, 4),
                "longitude": round(lon, 4),
                "population": population,
                "coords_label": format_coords(lat, lon),
            }
        )

    return cities


def chunk_cities(
    cities: list[dict[str, Any]],
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[list[dict[str, Any]]]:
    """Partition ``cities`` into deterministic batches of at most ``batch_size`` items."""
    size = int(batch_size)
    if not 1 <= size <= DEFAULT_BATCH_SIZE:
        raise ValueError(f"batch_size must be 1–80, got {batch_size!r}")
    if not cities:
        raise ValueError("City pool cannot be empty when chunking batches")
    return [cities[i : i + size] for i in range(0, len(cities), size)]


def batch_params(cities, *, weather):
    coords = {key: ",".join(str(c[key]) for c in cities) for key in ("latitude", "longitude")}
    if weather:
        return dict(coords, daily=",".join(DAILY_FIELDS), past_days=1, forecast_days=1, timezone="auto")
    return dict(coords, current="us_aqi,pm2_5", timezone="UTC")


def _index_batch_response(
    payload: Any,
    expected_count: int,
    *,
    source_name: str,
) -> dict[int, dict[str, Any]]:
    """Map an Open-Meteo batch JSON response onto city indices ``0..expected_count-1``."""
    if isinstance(payload, dict):
        if payload.get("error") is True:
            reason = _clean_text(payload.get("reason")) or "unknown Open-Meteo API error"
            raise ValueError(f"{source_name} returned API error: {reason}")
        if expected_count == 1:
            items: list[Any] = [payload]
        else:
            raise ValueError(
                f"{source_name} batch response must be a JSON list for {expected_count} cities, "
                "got dict"
            )
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError(
            f"{source_name} batch response must be a JSON list, got {type(payload).__name__}"
        )

    if len(items) > expected_count:
        raise ValueError(
            f"{source_name} returned {len(items)} entries, exceeding city batch size {expected_count}"
        )

    indexed: dict[int, dict[str, Any]] = {}
    for pos, entry in enumerate(items):
        if not isinstance(entry, dict):
            continue
        if entry.get("error") is True:
            continue
        raw_loc_id = entry.get("location_id")
        loc_idx = _parse_int_code(raw_loc_id) if raw_loc_id is not None else pos
        if loc_idx is None or not (0 <= loc_idx < expected_count):
            continue
        indexed[loc_idx] = entry
    return indexed


def parse_weather_batch(
    payload: Any,
    cities: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Only accept yesterday and today in the API location's time zone."""
    observed = _utc_now(now)
    indexed = _index_batch_response(payload, len(cities), source_name="Open-Meteo forecast")
    results: dict[str, dict[str, Any]] = {}

    for idx, city in enumerate(cities):
        entry = indexed.get(idx)
        if not isinstance(entry, dict):
            continue
        daily = entry.get("daily")
        if not isinstance(daily, dict):
            continue
        if any(not isinstance(daily.get(k), list) or len(daily[k]) != 2
               for k in ("time", *DAILY_FIELDS)):
            continue
        try:
            yesterday, today = map(date.fromisoformat, daily["time"])
            if entry.get("timezone"):
                expected = observed.astimezone(ZoneInfo(entry["timezone"])).date()
            else:
                offset = entry.get("utc_offset_seconds")
                if type(offset) is not int or not -12 * 3600 <= offset <= 14 * 3600:
                    continue
                expected = (observed + timedelta(seconds=offset)).date()
        except (ValueError, TypeError, ZoneInfoNotFoundError):
            continue
        if today != expected or today - yesterday != timedelta(days=1):
            continue
        prev = _parse_finite_float(daily["temperature_2m_max"][0])
        high, low, wind, rain, code = (_parse_finite_float(daily[k][1]) for k in DAILY_FIELDS)
        if (None in (prev, high, low, wind, rain, code)
                or not MIN_TEMP_C <= low <= high <= MAX_TEMP_C
                or not MIN_TEMP_C <= prev <= MAX_TEMP_C or min(wind, rain) < 0
                or not code.is_integer() or not 0 <= code <= 99):
            continue
        wmo = describe_wmo_code(int(code))
        results[city["id"]] = {
            "local_date": today.isoformat(), "temperature_c": high,
            "temperature_label": format_temp_c(high),
            "high_c": high, "low_c": low, "yesterday_high_c": prev,
            "delta_c": round(high - prev, 1), "range_c": round(high - low, 1),
            "wind_kmh": wind, "rain_mm": rain,
            "weather_code": wmo["code"], "weather_label_zh": wmo["label_zh"],
            "weather_icon": wmo["icon"],
        }
    return results


def parse_air_quality_batch(
    payload: Any,
    cities: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Extract per-city US AQI and PM2.5 (µg/m³) from a batch air-quality response."""
    indexed = _index_batch_response(payload, len(cities), source_name="Open-Meteo air-quality")
    results: dict[str, dict[str, Any]] = {}

    for idx, city in enumerate(cities):
        entry = indexed.get(idx)
        if not isinstance(entry, dict):
            continue
        current = entry.get("current")
        if not isinstance(current, dict):
            continue

        raw_aqi = _parse_finite_float(current.get("us_aqi"))
        if raw_aqi is None or not (MIN_AQI <= raw_aqi <= MAX_AQI):
            continue
        aqi_int = int(round(raw_aqi))

        raw_pm25 = _parse_finite_float(current.get("pm2_5"))
        pm25_val: float | None = None
        if raw_pm25 is not None and MIN_PM25 <= raw_pm25 <= MAX_PM25:
            pm25_val = round(raw_pm25, 1)

        grade = classify_us_aqi(aqi_int)
        obs_time = _clean_text(current.get("time"))

        results[city["id"]] = {
            "us_aqi": aqi_int,
            "aqi_label": f"AQI {aqi_int}",
            "pm2_5": pm25_val,
            "pm2_5_label": f"{pm25_val:.1f} μg/m³" if pm25_val is not None else "—",
            **grade,
            "observed_time_utc": obs_time,
        }
    return results


# ---------------------------------------------------------------------------
# Anti-Domination Selection & Fail-Closed Quality Gate
# ---------------------------------------------------------------------------

def city_country_key(city: dict[str, Any]) -> str:
    """Return canonical country key for Top-3 per-country anti-domination deduplication."""
    raw = _clean_text(city.get("country_code")) or _clean_text(city.get("country_zh"))
    return raw.upper()


def select_diverse_top_k(
    sorted_cities: list[dict[str, Any]],
    *,
    limit: int = TOP_LIMIT,
    max_per_country: int = MAX_TOP_CITIES_PER_COUNTRY,
) -> list[dict[str, Any]]:
    """Select Top-K cities from an already-ranked list with at most ``max_per_country`` per country.

    Guarantees distinct countries across Top 3 whenever the input pool spans at
    least ``limit`` countries; backfills from skipped entries only if the entire
    pool has fewer than ``limit`` distinct countries (e.g., tiny synthetic tests).
    """
    if limit <= 0:
        return []
    if max_per_country <= 0:
        raise ValueError(f"max_per_country must be positive, got {max_per_country!r}")

    chosen: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    country_counts: dict[str, int] = {}

    for city in sorted_cities:
        key = city_country_key(city)
        if country_counts.get(key, 0) < max_per_country:
            chosen.append(city)
            country_counts[key] = country_counts.get(key, 0) + 1
            if len(chosen) >= limit:
                return chosen
        else:
            skipped.append(city)

    # Graceful backfill only when total distinct countries in pool < limit
    for city in skipped:
        chosen.append(city)
        if len(chosen) >= limit:
            break
    return chosen


def validate_quality_gate(
    *,
    total_cities: int,
    valid_weather_count: int,
    valid_aqi_count: int,
    valid_both_count: int,
    errors: list[str],
    min_coverage_ratio: float = MIN_VALID_COVERAGE_RATIO,
) -> dict[str, Any]:
    """Fail-closed quality gate requiring >= 80% cities with both valid temperature and US AQI."""
    min_coverage_ratio = max(MIN_VALID_COVERAGE_RATIO, min_coverage_ratio)
    if total_cities < TOP_LIMIT:
        raise RuntimeError(
            f"Quality gate failed: city pool too small ({total_cities} < {TOP_LIMIT})"
        )

    weather_coverage = valid_weather_count / total_cities
    aqi_coverage = valid_aqi_count / total_cities
    both_coverage = valid_both_count / total_cities
    min_required_cities = math.ceil(total_cities * min_coverage_ratio - 1e-12)
    detail = f"; errors={errors}" if errors else ""

    if weather_coverage < min_coverage_ratio or valid_weather_count < TOP_LIMIT:
        raise RuntimeError(
            f"Quality gate failed: valid weather temperature coverage "
            f"{valid_weather_count}/{total_cities} ({weather_coverage:.1%}) "
            f"is below required {min_coverage_ratio:.0%} ({min_required_cities} cities){detail}"
        )
    if aqi_coverage < min_coverage_ratio or valid_aqi_count < TOP_LIMIT:
        raise RuntimeError(
            f"Quality gate failed: valid US AQI coverage "
            f"{valid_aqi_count}/{total_cities} ({aqi_coverage:.1%}) "
            f"is below required {min_coverage_ratio:.0%} ({min_required_cities} cities){detail}"
        )
    if both_coverage < min_coverage_ratio:
        raise RuntimeError(
            f"Quality gate failed: cities with BOTH valid temperature & US AQI "
            f"{valid_both_count}/{total_cities} ({both_coverage:.1%}) "
            f"is below required {min_coverage_ratio:.0%} ({min_required_cities} cities){detail}"
        )

    return {
        "status": "pass",
        "total_cities": total_cities,
        "valid_weather_count": valid_weather_count,
        "valid_aqi_count": valid_aqi_count,
        "valid_both_count": valid_both_count,
        "weather_coverage": round(weather_coverage, 4),
        "aqi_coverage": round(aqi_coverage, 4),
        "both_coverage": round(both_coverage, 4),
        "min_required_coverage": min_coverage_ratio,
        "min_required_cities": min_required_cities,
    }


def _city_temp_entry(
    city: dict[str, Any],
    weather: dict[str, Any],
    aqi: dict[str, Any] | None,
    *,
    rank: int,
) -> dict[str, Any]:
    return {
        "rank": rank,
        "id": city["id"],
        "geoname_id": city.get("geoname_id"),
        "name_zh": city["name_zh"],
        "name_en": city["name_en"],
        "country_code": city.get("country_code") or city["country_zh"],
        "country_zh": city["country_zh"],
        "continent": city["continent"],
        "region": city["region"],
        "latitude": city["latitude"],
        "longitude": city["longitude"],
        "coords_label": city["coords_label"],
        "temperature_c": weather["temperature_c"],
        "temperature_label": weather["temperature_label"],
        "weather_code": weather["weather_code"],
        "weather_label_zh": weather["weather_label_zh"],
        "weather_icon": weather["weather_icon"],
        "us_aqi": aqi["us_aqi"] if aqi else None,
        "aqi_level": aqi["aqi_level"] if aqi else None,
    }


def _city_aqi_entry(
    city: dict[str, Any],
    aqi: dict[str, Any],
    weather: dict[str, Any] | None,
    *,
    rank: int,
) -> dict[str, Any]:
    return {
        "rank": rank,
        "id": city["id"],
        "geoname_id": city.get("geoname_id"),
        "name_zh": city["name_zh"],
        "name_en": city["name_en"],
        "country_code": city.get("country_code") or city["country_zh"],
        "country_zh": city["country_zh"],
        "continent": city["continent"],
        "region": city["region"],
        "latitude": city["latitude"],
        "longitude": city["longitude"],
        "coords_label": city["coords_label"],
        "us_aqi": aqi["us_aqi"],
        "aqi_label": aqi["aqi_label"],
        "pm2_5": aqi["pm2_5"],
        "pm2_5_label": aqi["pm2_5_label"],
        "aqi_level": aqi["aqi_level"],
        "aqi_code": aqi["aqi_code"],
        "aqi_tier": aqi["aqi_tier"],
        "temperature_c": weather["temperature_c"] if weather else None,
        "temperature_label": weather["temperature_label"] if weather else "—",
    }


def _build_daily_headline(
    hottest_top1: dict[str, Any],
    coldest_top1: dict[str, Any],
    cleanest_top1: dict[str, Any],
    polluted_top1: dict[str, Any],
    spread_c: float,
) -> str:
    return (
        f"最热 {hottest_top1['name_zh']} {hottest_top1['temperature_label']} · "
        f"最冷 {coldest_top1['name_zh']} {coldest_top1['temperature_label']} (温差 {spread_c:.1f}°C) · "
        f"最净 {cleanest_top1['name_zh']} AQI {cleanest_top1['us_aqi']} · "
        f"最差 {polluted_top1['name_zh']} AQI {polluted_top1['us_aqi']}"
    )


TITLES = {
    "mon": "全球极温与呼吸红黑榜", "tue": "24 小时气温跳水与暴涨",
    "wed": "亚洲与大洋洲 · 极温与空气", "thu": "全球昼夜温差之王",
    "fri": "欧洲与美洲 · 极温与空气", "sat": "全球大风与强降水雷达",
    "sun": "本周全球宜居舒适城市",
}
REGIONS = {"wed": {"亚洲", "中东", "大洋洲"}, "fri": {"欧洲", "北美", "南美"}}
ORDER = {
    "hot": lambda r: (-r["high_c"], r["id"]),
    "cold": lambda r: (r["low_c"], r["id"]),
    "clean": lambda r: (r["us_aqi"], r["pm2_5"] if r["pm2_5"] is not None else math.inf, r["id"]),
    "bad": lambda r: (-r["us_aqi"], -r["pm2_5"] if r["pm2_5"] is not None else math.inf, r["id"]),
}


def daily_snapshot(rows, day, entries):
    # Always compare global leaders, including on regional editions.
    previous = entries.get((day - timedelta(days=1)).isoformat(), {}).get("meta", {})
    result = {}
    for key, order in ORDER.items():
        leader = min(rows, key=order)["id"]
        old = previous.get(key, {})
        days = old["days"] + 1 if old.get("id") == leader else 1
        result[key] = {"id": leader, "days": days}
    return result


def special_boards(slot, rows, day, entries):
    def top(field, direction=-1, limit=3, condition=lambda r: True):
        eligible = (r for r in rows if condition(r))
        ranked = sorted(eligible, key=lambda r: (direction * r[field], r["id"]))
        return select_diverse_top_k(ranked, limit=limit)

    if slot == "tue":
        return {"cooling": top("delta_c", 1, condition=lambda r: r["delta_c"] < 0),
                "warming": top("delta_c", condition=lambda r: r["delta_c"] > 0)}
    if slot == "thu":
        return {"range": top("range_c", limit=5)}
    if slot == "sat":
        return {"wind": top("wind_kmh"), "rain": top("rain_mm")}
    if slot == "sun":
        recent = {city for age in range(1, 15)
                  for city in entries.get((day - timedelta(days=age)).isoformat(), {})
                  .get("meta", {}).get("comfort", [])}
        eligible = [r for r in rows if 18 <= r["high_c"] <= 26 and r["us_aqi"] <= 35
                    and r["id"] not in recent]
        if not eligible:
            eligible = [r for r in rows if 16 <= r["high_c"] <= 28 and r["us_aqi"] <= 50
                        and r["id"] not in recent]
        eligible.sort(key=lambda r: (abs(r["high_c"] - 22), r["us_aqi"], r["id"]))
        return {"comfort": eligible[:5]}
    return {}


CONTINENT_ORDER: tuple[str, ...] = ("亚洲", "欧洲", "非洲", "北美洲", "南美洲", "大洋洲")


def _extract_previous_city_temps(
    snapshots: dict[str, Any] | None,
    *,
    market_date: str,
    max_age_days: int = 2,
) -> tuple[str | None, dict[str, float]]:
    """Return ``(prev_date, {city_id: temp_c})`` from the closest recent snapshot in ``snapshots/global-cities.json``."""
    if not isinstance(snapshots, dict) or not snapshots:
        return None, {}
    try:
        today = date.fromisoformat(str(market_date)[:10])
    except ValueError:
        return None, {}
    best: tuple[int, str, dict[str, float]] | None = None
    for raw_day, entry in snapshots.items():
        d_str = str(raw_day).strip()[:10]
        try:
            age = (today - date.fromisoformat(d_str)).days
        except ValueError:
            continue
        if not (1 <= age <= max_age_days):
            continue
        snap_data = entry.get("data") if isinstance(entry, dict) and isinstance(entry.get("data"), dict) else entry
        if not isinstance(snap_data, dict):
            continue
        raw_temps = snap_data.get("city_temps")
        if not isinstance(raw_temps, dict) or not raw_temps:
            continue
        cleaned: dict[str, float] = {}
        for cid, val in raw_temps.items():
            try:
                fval = float(val)
                if math.isfinite(fval):
                    cleaned[str(cid)] = fval
            except (TypeError, ValueError):
                continue
        if len(cleaned) >= 6 and (best is None or age < best[0]):
            best = (age, d_str, cleaned)
    if best is None:
        return None, {}
    return best[1], best[2]


def build_perspectives(
    all_rows: list[dict[str, Any]],
    *,
    market_date: str,
    snapshots: dict[str, Any] | None = None,
    max_per_country: int = MAX_TOP_CITIES_PER_COUNTRY,
) -> dict[str, Any]:
    """Build 3 daily weather perspectives: diurnal range Top 5, 24h snapshot shift, and 6-continent extremes fallback."""
    # 1) Diurnal temperature range Top 5 (temp_max - temp_min)
    range_ranked = sorted(all_rows, key=lambda r: (-float(r["range_c"]), r["id"]))
    range_picks = select_diverse_top_k(range_ranked, limit=5, max_per_country=max_per_country)
    diurnal_range_top5 = [
        {
            "rank": idx,
            "id": r["id"],
            "name_zh": r["name_zh"],
            "country_zh": r["country_zh"],
            "continent": r["continent"],
            "coords_label": r["coords_label"],
            "high_c": round(float(r["high_c"]), 1),
            "low_c": round(float(r["low_c"]), 1),
            "range_c": round(float(r["range_c"]), 1),
        }
        for idx, r in enumerate(range_picks, start=1)
    ]

    # 2) 24h sudden cooling / warming vs yesterday's snapshot in snapshots/global-cities.json
    prev_date, prev_temps = _extract_previous_city_temps(snapshots, market_date=market_date)
    shift_rows: list[dict[str, Any]] = []
    if prev_temps:
        for r in all_rows:
            prev_t = prev_temps.get(str(r["id"]))
            if prev_t is None:
                continue
            cur_t = round(float(r["high_c"]), 1)
            delta = round(cur_t - prev_t, 1)
            shift_rows.append(
                {
                    **r,
                    "yesterday_snap_c": round(prev_t, 1),
                    "snap_delta_c": delta,
                }
            )
    has_snapshot_shift = len(shift_rows) >= 6
    cooling_top3: list[dict[str, Any]] = []
    warming_top3: list[dict[str, Any]] = []
    if has_snapshot_shift:
        cool_cand = sorted([r for r in shift_rows if r["snap_delta_c"] < 0], key=lambda r: (r["snap_delta_c"], r["id"]))
        warm_cand = sorted([r for r in shift_rows if r["snap_delta_c"] > 0], key=lambda r: (-r["snap_delta_c"], r["id"]))
        if not cool_cand:
            cool_cand = sorted(shift_rows, key=lambda r: (r["snap_delta_c"], r["id"]))
        if not warm_cand:
            warm_cand = sorted(shift_rows, key=lambda r: (-r["snap_delta_c"], r["id"]))
        for target, cand in ((cooling_top3, cool_cand), (warming_top3, warm_cand)):
            for idx, r in enumerate(select_diverse_top_k(cand, limit=3, max_per_country=max_per_country), start=1):
                target.append(
                    {
                        "rank": idx,
                        "id": r["id"],
                        "name_zh": r["name_zh"],
                        "country_zh": r["country_zh"],
                        "continent": r["continent"],
                        "coords_label": r["coords_label"],
                        "yesterday_high_c": r["yesterday_snap_c"],
                        "high_c": round(float(r["high_c"]), 1),
                        "delta_c": r["snap_delta_c"],
                    }
                )

    # 3) 6-Continent representative extremes board (graceful fallback when no snapshot yet)
    continent_extremes: list[dict[str, Any]] = []
    for cont in CONTINENT_ORDER:
        cont_rows = [r for r in all_rows if r.get("continent") == cont]
        if not cont_rows:
            continue
        hot_city = max(cont_rows, key=lambda r: (float(r["high_c"]), r["id"]))
        cold_city = min(cont_rows, key=lambda r: (float(r["low_c"]), r["id"]))
        # Pick whichever pole is more thermally dramatic relative to 18°C comfortable baseline
        hot_dev = abs(float(hot_city["high_c"]) - 18.0)
        cold_dev = abs(float(cold_city["low_c"]) - 18.0)
        if cold_dev > hot_dev:
            pick = cold_city
            val_c = round(float(pick["low_c"]), 1)
            extreme_tag = "极寒代表"
        else:
            pick = hot_city
            val_c = round(float(pick["high_c"]), 1)
            extreme_tag = "极热代表"
        continent_extremes.append(
            {
                "continent": cont,
                "id": pick["id"],
                "name_zh": pick["name_zh"],
                "country_zh": pick["country_zh"],
                "coords_label": pick["coords_label"],
                "extreme_tag": extreme_tag,
                "temperature_c": val_c,
                "temperature_label": format_temp_c(val_c),
                "range_c": round(float(pick["range_c"]), 1),
                "us_aqi": int(round(float(pick["us_aqi"]))),
            }
        )

    return {
        "diurnal_range_top5": diurnal_range_top5,
        "shift_24h": {
            "has_snapshot": has_snapshot_shift,
            "previous_date": prev_date,
            "cooling_top3": cooling_top3,
            "warming_top3": warming_top3,
        },
        "continent_extremes": continent_extremes,
    }


def build_compact_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/global-cities.json``."""
    summary = data.get("summary") or {}
    return {
        "market_date": str(data.get("market_date") or ""),
        "slot": data.get("slot"),
        "leaders": dict(data.get("snapshot") or {}),
        "hottest_city": summary.get("hottest_city"),
        "hottest_temp_c": summary.get("hottest_temp_c"),
        "coldest_city": summary.get("coldest_city"),
        "coldest_temp_c": summary.get("coldest_temp_c"),
        "temperature_spread_c": summary.get("temperature_spread_c"),
        "mean_temperature_c": summary.get("mean_temperature_c"),
        "cleanest_city": summary.get("cleanest_city"),
        "cleanest_aqi": summary.get("cleanest_aqi"),
        "polluted_city": summary.get("polluted_city"),
        "polluted_aqi": summary.get("polluted_aqi"),
        "mean_us_aqi": summary.get("mean_us_aqi"),
        "city_temps": dict(data.get("city_temps") or {}),
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    market_date = str(payload["market_date"])
    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel=CHANNEL_SLUG,
        item_ids=[market_date],
        meta=dict(payload.get("snapshot") or {}),
        ttl_days=35,
        market_date=market_date,
        message=f"Record global-cities leader & comfort history for {market_date}",
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel=CHANNEL_SLUG,
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record global-cities snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def record_confirmed(store, data, receipt):
    receipt = history_store.validate_upload_receipt(
        receipt, expected_channel=CHANNEL_SLUG, expected_date=data["market_date"])
    receipt_channel = receipt["channel"]
    receipt_date = receipt.get("market_date") or receipt.get("date_toronto")
    if (data["source_mode"] != "live" or data["quality_gate"]["status"] != "pass"
            or receipt.get("status") != "confirmed" or not receipt.get("video_id")
            or receipt_channel != CHANNEL_SLUG
            or receipt_date != data["market_date"]):
        raise ValueError("Missing matching confirmed upload")
    key = data["market_date"]
    if not store.contains(key):
        store.record(key, meta=data["snapshot"], date_toronto=key)


def build_daily_payload(
    *,
    cities: list[dict[str, Any]] | None = None,
    weather_raw: Any = None,
    air_quality_raw: Any = None,
    weather_by_id: dict[str, dict[str, Any]] | None = None,
    aqi_by_id: dict[str, dict[str, Any]] | None = None,
    weather_error: str | None = None,
    air_quality_error: str | None = None,
    extra_errors: list[str] | None = None,
    batch_meta: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
    slot: str | None = None,
    history: dict | None = None,
    snapshots: dict[str, Any] | None = None,
    min_coverage_ratio: float = MIN_VALID_COVERAGE_RATIO,
    max_per_country: int = MAX_TOP_CITIES_PER_COUNTRY,
) -> dict[str, Any]:
    """Aggregate, anti-domination rank, and quality-gate daily boards from batch API payloads."""
    city_pool = cities if cities is not None else load_cities()
    now_utc = _utc_now(now)
    market_date = now_utc.astimezone(CHANNEL_TZ).date().isoformat()
    errors: list[str] = list(extra_errors or [])

    if weather_by_id is not None:
        resolved_weather = dict(weather_by_id)
    else:
        resolved_weather = {}
        if weather_error:
            errors.append(f"weather: {weather_error}")
        else:
            try:
                resolved_weather = parse_weather_batch(weather_raw, city_pool, now=now_utc)
            except Exception as exc:
                errors.append(f"weather: {exc}")

    if aqi_by_id is not None:
        resolved_aqi = dict(aqi_by_id)
    else:
        resolved_aqi = {}
        if air_quality_error:
            errors.append(f"air_quality: {air_quality_error}")
        else:
            try:
                resolved_aqi = parse_air_quality_batch(air_quality_raw, city_pool)
            except Exception as exc:
                errors.append(f"air_quality: {exc}")

    missing_weather_ids = [c["id"] for c in city_pool if c["id"] not in resolved_weather]
    missing_aqi_ids = [c["id"] for c in city_pool if c["id"] not in resolved_aqi]
    valid_both_ids = [
        c["id"] for c in city_pool if c["id"] in resolved_weather and c["id"] in resolved_aqi
    ]

    if missing_weather_ids and not weather_error:
        errors.append(
            f"weather_partial_missing: {len(missing_weather_ids)}/{len(city_pool)} cities "
            f"({', '.join(missing_weather_ids[:6])}{'...' if len(missing_weather_ids) > 6 else ''})"
        )
    if missing_aqi_ids and not air_quality_error:
        errors.append(
            f"air_quality_partial_missing: {len(missing_aqi_ids)}/{len(city_pool)} cities "
            f"({', '.join(missing_aqi_ids[:6])}{'...' if len(missing_aqi_ids) > 6 else ''})"
        )

    quality_gate = validate_quality_gate(
        total_cities=len(city_pool),
        valid_weather_count=len(resolved_weather),
        valid_aqi_count=len(resolved_aqi),
        valid_both_count=len(valid_both_ids),
        errors=errors,
        min_coverage_ratio=min_coverage_ratio,
    )

    day = date.fromisoformat(market_date)
    slot = slot or tuple(TITLES)[day.weekday()]
    entries = (history or {}).get("entries", {})
    rows = [{**c, **resolved_weather[c["id"]], **resolved_aqi[c["id"]]}
            for c in city_pool if c["id"] in valid_both_ids]
    city_temps = {r["id"]: round(float(r["high_c"]), 1) for r in rows}
    perspectives = build_perspectives(
        rows,
        market_date=market_date,
        snapshots=snapshots,
        max_per_country=max_per_country,
    )
    snapshot = daily_snapshot(rows, day, entries)
    if slot in REGIONS:
        city_pool = [c for c in city_pool if c["region"] in REGIONS[slot]]
        rows = [r for r in rows if r["region"] in REGIONS[slot]]
        validate_quality_gate(total_cities=len(city_pool), valid_weather_count=len(rows),
                              valid_aqi_count=len(rows), valid_both_count=len(rows), errors=errors)
    def board(key):
        picks = select_diverse_top_k(sorted(rows, key=ORDER[key]), max_per_country=max_per_country)
        result = []
        for rank, row in enumerate(picks, 1):
            if key in ("hot", "cold"):
                value = row["high_c" if key == "hot" else "low_c"]
                item = _city_temp_entry(row, dict(row, temperature_c=value,
                                        temperature_label=format_temp_c(value)), row, rank=rank)
                item["local_date"] = row["local_date"]
            else:
                item = _city_aqi_entry(row, row, row, rank=rank)
            if slot == "mon" and rank == 1 and snapshot[key]["days"] > 1:
                item["badge"] = f"连霸 {snapshot[key]['days']} 天"
            result.append(item)
        return result

    hottest_top3, coldest_top3, cleanest_top3, polluted_top3 = map(board, ORDER)
    features = special_boards(slot, rows, day, entries)
    snapshot["comfort"] = [c["id"] for c in features.get("comfort", [])]
    comfort_rule = None
    if slot == "sun":
        comfort = features["comfort"]
        relaxed = not comfort or any(not (18 <= c["high_c"] <= 26 and c["us_aqi"] <= 35) for c in comfort)
        comfort_rule = {"relaxed": relaxed, "min_c": 16 if relaxed else 18,
                        "max_c": 28 if relaxed else 26, "max_aqi": 50 if relaxed else 35}

    weather_cities = aqi_cities = rows
    all_temps = [resolved_weather[c["id"]]["temperature_c"] for c in weather_cities]
    all_aqis = [resolved_aqi[c["id"]]["us_aqi"] for c in aqi_cities]
    spread_c = round(hottest_top3[0]["temperature_c"] - coldest_top3[0]["temperature_c"], 1)
    mean_temp_c = round(sum(all_temps) / len(all_temps), 1)
    mean_aqi = round(sum(all_aqis) / len(all_aqis), 1)
    good_aqi_count = sum(1 for v in all_aqis if v <= 50)
    unhealthy_aqi_count = sum(1 for v in all_aqis if v > 150)

    continents_represented = sorted({c["continent"] for c in city_pool})
    regions_represented = sorted({c["region"] for c in city_pool})
    distinct_countries = len({city_country_key(c) for c in city_pool})

    default_chunks = math.ceil(quality_gate["total_cities"] / DEFAULT_BATCH_SIZE)
    pool_meta: dict[str, Any] = {
        "total_cities": len(city_pool),
        "distinct_countries": distinct_countries,
        "continents": continents_represented,
        "regions": regions_represented,
        "request_method": "GET",
        "batch_size": DEFAULT_BATCH_SIZE,
        "weather_batches": default_chunks,
        "air_quality_batches": default_chunks,
        "batch_requests": default_chunks * 2,
        "batch_sleep_seconds": DEFAULT_BATCH_SLEEP_SECONDS,
        "max_cities_per_country": max_per_country,
    }
    if batch_meta:
        pool_meta.update(batch_meta)

    headline = _build_daily_headline(
        hottest_top3[0],
        coldest_top3[0],
        cleanest_top3[0],
        polluted_top3[0],
        spread_c,
    )

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "board_title": TITLES[slot],
        "slot": slot, "features": features, "snapshot": snapshot,
        "comfort_rule": comfort_rule,
        "city_temps": city_temps,
        "perspectives": perspectives,
        "market_date": market_date,
        "generated_at": now_utc.isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "data_attribution": DATA_ATTRIBUTION,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "city_pool": pool_meta,
        "summary": {
            "headline": headline,
            "hottest_city": hottest_top3[0]["name_zh"],
            "hottest_temp_c": hottest_top3[0]["temperature_c"],
            "hottest_temp_label": hottest_top3[0]["temperature_label"],
            "coldest_city": coldest_top3[0]["name_zh"],
            "coldest_temp_c": coldest_top3[0]["temperature_c"],
            "coldest_temp_label": coldest_top3[0]["temperature_label"],
            "temperature_spread_c": spread_c,
            "mean_temperature_c": mean_temp_c,
            "cleanest_city": cleanest_top3[0]["name_zh"],
            "cleanest_aqi": cleanest_top3[0]["us_aqi"],
            "polluted_city": polluted_top3[0]["name_zh"],
            "polluted_aqi": polluted_top3[0]["us_aqi"],
            "polluted_pm2_5": polluted_top3[0]["pm2_5"],
            "mean_us_aqi": mean_aqi,
            "good_aqi_count": good_aqi_count,
            "unhealthy_aqi_count": unhealthy_aqi_count,
            "max_cities_per_country": max_per_country,
        },
        "temperature_extremes": {
            "hottest_top3": hottest_top3,
            "coldest_top3": coldest_top3,
            "spread_c": spread_c,
            "spread_label": f"{spread_c:.1f}°C",
            "mean_c": mean_temp_c,
            "mean_label": format_temp_c(mean_temp_c),
            "valid_cities": len(rows),
        },
        "air_quality_board": {
            "cleanest_top3": cleanest_top3,
            "polluted_top3": polluted_top3,
            "mean_us_aqi": mean_aqi,
            "good_count": good_aqi_count,
            "unhealthy_count": unhealthy_aqi_count,
            "valid_cities": len(rows),
        },
        "quality_gate": quality_gate,
        "errors": errors,
    }


def collect_live_payload(
    *,
    cities_path: Path = DEFAULT_CITIES_PATH,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    batch_sleep_seconds: float = DEFAULT_BATCH_SLEEP_SECONDS,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    getter: Callable[..., Any] = http_utils.get_json,
    slot: str | None = None,
    history: dict | None = None,
    snapshots: dict[str, Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch up to two coordinate batches per endpoint."""
    cities = load_cities(cities_path)
    batches = chunk_cities(cities, batch_size=batch_size)
    if len(batches) > 2:
        raise ValueError("Four-request budget exceeded")
    now_utc = _utc_now(now)

    weather_by_id: dict[str, dict[str, Any]] = {}
    aqi_by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    request_count = 0

    def _pace_before_request() -> None:
        nonlocal request_count
        if request_count > 0 and batch_sleep_seconds > 0:
            sleep_fn(batch_sleep_seconds)
        request_count += 1

    # Pass 1: Chunked GET weather batches
    for idx, batch in enumerate(batches, start=1):
        _pace_before_request()
        try:
            raw = getter(
                OPEN_METEO_FORECAST_URL,
                params=batch_params(batch, weather=True), max_attempts=3,
                timeout=timeout,
                user_agent=GLOBAL_CITIES_USER_AGENT,
            )
            weather_by_id.update(parse_weather_batch(raw, batch, now=now_utc))
        except Exception as exc:
            errors.append(f"weather_batch_{idx}: {exc}")

    # Pass 2: Chunked GET air-quality batches
    for idx, batch in enumerate(batches, start=1):
        _pace_before_request()
        try:
            raw = getter(
                OPEN_METEO_AIR_QUALITY_URL,
                params=batch_params(batch, weather=False), max_attempts=3,
                timeout=timeout,
                user_agent=GLOBAL_CITIES_USER_AGENT,
            )
            aqi_by_id.update(parse_air_quality_batch(raw, batch))
        except Exception as exc:
            errors.append(f"air_quality_batch_{idx}: {exc}")

    return build_daily_payload(
        cities=cities,
        weather_by_id=weather_by_id,
        aqi_by_id=aqi_by_id,
        extra_errors=errors, slot=slot, history=history, snapshots=snapshots,
        batch_meta={
            "request_method": "GET",
            "batch_size": int(batch_size),
            "weather_batches": len(batches),
            "air_quality_batches": len(batches),
            "batch_requests": request_count,
            "batch_sleep_seconds": float(batch_sleep_seconds),
        },
        now=now_utc,
        source_mode="live",
    )


# ---------------------------------------------------------------------------
# Deterministic offline synthetic demo fixtures (all cities in batch schema)
# ---------------------------------------------------------------------------

_DEMO_OVERRIDES_BY_GEONAME: dict[int, tuple[float, int, int, float]] = {
    # (temperature_2m °C, weather_code, us_aqi, pm2_5 µg/m³)
    # Include multiple extreme cities in AU/RU/IN to actively demonstrate 1-city-per-country anti-domination!
    # Hottest extreme candidates (Southern Hemisphere summer & equatorial tropics)
    2073124: (37.4, 1, 22, 5.2),      # Darwin (AU) -> AU hottest #1
    2077895: (36.9, 0, 18, 4.1),      # Alice Springs (AU) -> same country AU, filtered by anti-domination!
    3451190: (35.8, 0, 48, 11.6),     # Rio de Janeiro (BR) -> #2
    379252: (35.2, 0, 118, 42.3),     # Khartoum (SD) -> #3
    2147714: (32.6, 0, 19, 4.3),      # Sydney (AU)
    1880252: (32.4, 80, 42, 10.1),    # Singapore (SG)
    2332459: (31.9, 2, 128, 46.5),    # Lagos (NG)
    292223: (26.4, 0, 88, 29.7),      # Dubai (AE)
    290030: (24.8, 0, 95, 33.1),      # Doha (QA)
    108410: (22.3, 0, 104, 36.8),     # Riyadh (SA)
    285787: (21.6, 1, 112, 39.5),     # Kuwait City (KW)
    3369157: (27.1, 0, 21, 4.8),      # Cape Town (ZA)
    # Coldest extreme candidates (Northern Hemisphere subarctic winter)
    2013159: (-42.8, 71, 46, 11.2),   # Yakutsk (RU) -> RU coldest #1
    1497337: (-38.4, 73, 52, 13.1),   # Norilsk (RU) -> same country RU, filtered by anti-domination!
    6185377: (-31.6, 1, 14, 3.1),     # Yellowknife (CA) -> #2
    5861897: (-27.4, 71, 21, 4.9),    # Fairbanks (US) -> #3
    2028462: (-25.1, 2, 174, 99.6),   # Ulaanbaatar (MN)
    2037013: (-20.4, 0, 86, 28.9),    # Harbin (CN)
    5879400: (-14.6, 73, 17, 3.9),    # Anchorage (US)
    6167865: (-6.4, 2, 24, 5.7),      # Toronto (CA)
    3413829: (-2.8, 2, 6, 1.4),       # Reykjavik (IS) -> Cleanest #1
    1816670: (-3.6, 0, 68, 20.4),     # Beijing (CN)
    5128581: (1.4, 2, 33, 7.9),       # New York (US)
    2657896: (0.8, 3, 11, 2.5),       # Zurich (CH) -> Cleanest #3
    1850147: (7.8, 0, 29, 6.9),       # Tokyo (JP)
    1796236: (6.9, 2, 72, 22.0),      # Shanghai (CN)
    # Cleanest & worst AQI benchmarks
    3833367: (9.4, 2, 8, 1.8),        # Ushuaia (AR) -> Cleanest #2
    2193733: (22.6, 1, 12, 2.7),      # Auckland (NZ)
    1261481: (14.2, 45, 292, 241.6),  # New Delhi (IN) -> Polluted #1
    1172451: (13.6, 45, 254, 204.2),  # Lahore (PK) -> Polluted #2
    1185241: (20.4, 45, 218, 168.0),  # Dhaka (BD) -> Polluted #3
    360630: (18.9, 1, 152, 58.2),     # Cairo (EG)
    1280737: (-1.2, 0, 25, 6.0),      # Lhasa (CN)
}


def demo_raw_sources(
    cities: list[dict[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build realistic offline batch responses matching Open-Meteo's JSON schema for all cities."""
    city_pool = cities if cities is not None else load_cities()
    now_utc = _utc_now(now)
    obs_iso = now_utc.strftime("%Y-%m-%dT%H:00")

    weather_raw: list[dict[str, Any]] = []
    air_quality_raw: list[dict[str, Any]] = []

    for idx, city in enumerate(city_pool):
        gid = city.get("geoname_id")
        override = _DEMO_OVERRIDES_BY_GEONAME.get(gid) if gid is not None else None
        if override is not None:
            temp_c, wmo_code, us_aqi, pm25 = override
        else:
            # Deterministic latitude-based seasonal baseline for late December, bounded away from anchor poles
            lat = city["latitude"]
            base_temp = 24.5 - 0.56 * max(0.0, lat) + 0.12 * min(0.0, lat)
            temp_c = round(max(-19.5, min(33.2, base_temp + ((idx % 9) - 4) * 0.8)), 1)
            wmo_code = (0, 1, 2, 3, 61)[idx % 5]
            us_aqi = 22 + ((idx * 19) % 118)
            pm25 = round(max(4.5, us_aqi * 0.30), 1)

        if idx % 8 == 2 and not override:
            temp_c, us_aqi, pm25 = 19 + idx % 7, 14 + idx % 20, 4.0
        w_entry = {
            "timezone": "UTC",
            "daily": {
                "time": [(now_utc.date() - timedelta(days=1)).isoformat(), obs_iso[:10]],
                "temperature_2m_max": [round(temp_c + (idx * 13 % 41 - 20) * .5, 1), temp_c],
                "temperature_2m_min": [None, round(temp_c - 5 - idx * 11 % 16, 1)],
                "wind_speed_10m_max": [None, 10 + idx * 17 % 72],
                "precipitation_sum": [None, idx * 7 % 82 if wmo_code >= 51 else 0],
                "weather_code": [None, wmo_code],
            }
        }
        aq_entry: dict[str, Any] = {
            "latitude": city["latitude"],
            "longitude": city["longitude"],
            "timezone": "GMT",
            "timezone_abbreviation": "GMT",
            "current_units": {
                "time": "iso8601",
                "interval": "seconds",
                "us_aqi": "USAQI",
                "pm2_5": "μg/m³",
            },
            "current": {
                "time": obs_iso,
                "interval": 3600,
                "us_aqi": us_aqi,
                "pm2_5": pm25,
            },
        }
        if idx > 0:
            w_entry["location_id"] = idx
            aq_entry["location_id"] = idx

        weather_raw.append(w_entry)
        air_quality_raw.append(aq_entry)

    return {
        "cities": city_pool,
        "weather_raw": weather_raw,
        "air_quality_raw": air_quality_raw,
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
        description="Fetch global city temperature & AQI extremes for global-cities (全球城市档案)."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use deterministic offline batch fixtures instead of calling Open-Meteo.",
    )
    parser.add_argument(
        "--cities",
        default=str(DEFAULT_CITIES_PATH),
        help="Path to static cities.json city pool.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Cities per Open-Meteo GET batch (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--batch-sleep",
        type=float,
        default=DEFAULT_BATCH_SLEEP_SECONDS,
        help=f"Sleep seconds between consecutive batches to stay under 600/min quota (default: {DEFAULT_BATCH_SLEEP_SECONDS}).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Output path for latest_data.json.",
    )
    parser.add_argument("--slot", choices=TITLES)
    parser.add_argument("--record-receipt", type=Path)
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading remote HistoryStore and staging pending files (dry run).",
    )
    args = parser.parse_args(argv)
    output_target = Path(args.output)
    store = history_store.HistoryStore(CHANNEL_SLUG, ttl_days=35)
    if args.record_receipt:
        pending_hist = output_target.parent / "pending_history.json"
        pending_snap = output_target.parent / "pending_snapshot.json"
        history_store.commit_after_upload(
            CHANNEL_SLUG, receipt_path=args.record_receipt,
            pending_history_path=pending_hist, pending_snapshot_path=pending_snap,
            dry_run=args.no_history or args.demo,
        )
        return 0

    now_utc = _utc_now()
    cities_path = Path(args.cities)
    if args.demo:
        cities = load_cities(cities_path)
        fixtures = demo_raw_sources(cities, now=now_utc)
        payload = build_daily_payload(
            **fixtures,
            now=now_utc,
            source_mode="demo", slot=args.slot,
        )
    else:
        hist = None if args.no_history else store.load()
        snaps = None if args.no_history else history_store.load_recent_snapshots_safe(CHANNEL_SLUG)
        payload = collect_live_payload(
            cities_path=cities_path,
            now=now_utc,
            batch_size=args.batch_size, slot=args.slot, history=hist, snapshots=snaps,
            batch_sleep_seconds=args.batch_sleep,
        )

    output_path = write_payload(payload, output_target)
    if not args.demo and not args.no_history:
        stage_pending_records(payload, output_path.parent)
    print(
        json.dumps(
            {
                "output": str(output_path),
                "channel": payload["channel"],
                "market_date": payload["market_date"],
                "source_mode": payload["source_mode"],
                "data_attribution": payload["data_attribution"],
                "city_pool": payload["city_pool"],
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
