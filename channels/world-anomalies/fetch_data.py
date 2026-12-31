"""Fetch, validate, and normalize 24-hour global anomaly telemetry for world-anomalies ("世界异常档案").

Single source of truth for the Chinese ``world-anomalies`` channel
("世界异常档案 · 24 小时地球异常监控雷达"), aggregating two free keyless
official scientific data sources:

1. USGS Earthquake Hazards Program GeoJSON Feed (keyless, mandatory primary signal):
   - ``https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_day.geojson``
   - Counts all global M4.5+ earthquakes in the past 24 hours, extracts the Top 3
     largest-magnitude earthquakes (magnitude M, place, focal depth in km, lat/lon),
     and computes the daily seismic activity level (平稳 / 活跃 / 强震预警).

2. NASA EONET v3 Open Natural Events API (keyless):
   - ``https://eonet.gsfc.nasa.gov/api/v3/events?status=open&days=30&limit=100``
   - Counts active natural anomalies across 4 tracked categories:
     活跃火山 (Volcanoes), 特大野火 (Wildfires), 极端风暴 (Severe Storms),
     and 海冰/冰山异常 (Sea and Lake Ice), and selects 2-3 most recently updated
     typical events with titles and coordinates.

Fail-closed quality gate:
- USGS is strictly mandatory and at least 1 of the 2 sources must succeed
  (ideally both 2/2 succeed).
- If NASA EONET is unavailable or empty while USGS succeeds, EONET degrades
  gracefully with diagnostics recorded in ``errors``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, http_utils, state_sync

CHANNEL_SLUG = "world-anomalies"
CHANNEL_NAME = "世界异常档案"
BOARD_TITLE = "24 小时地球异常监控雷达"
SOURCE_DISCLAIMER = "数据来源：USGS / NASA EONET"
EONET_COOLDOWN_DAYS = 7
EONET_HISTORY_PREFIX = "eonet:"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

WORLD_ANOMALIES_USER_AGENT = (
    "WorldAnomaliesRadar/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "daily-earth-anomaly-short)"
)

USGS_ALL_DAY_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_day.geojson"

NASA_EONET_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"
NASA_EONET_PARAMS: dict[str, Any] = {
    "status": "open",
    "days": 30,
    "limit": 100,
}

M45_THRESHOLD = 4.5
TOP_EARTHQUAKES_LIMIT = 3
FEATURED_EONET_LIMIT = 3
MIN_VALID_MODULES = 1

# Canonical order of tracked NASA EONET v3 categories
EONET_CATEGORIES: tuple[dict[str, Any], ...] = (
    {
        "id": "volcanoes",
        "label_zh": "活跃火山",
        "short_zh": "火山",
        "label_en": "Volcanoes",
        "priority": 4,
        "aliases": ("volcanoes", "volcano"),
    },
    {
        "id": "wildfires",
        "label_zh": "特大野火",
        "short_zh": "野火",
        "label_en": "Wildfires",
        "priority": 2,
        "aliases": ("wildfires", "wildfire"),
    },
    {
        "id": "severeStorms",
        "label_zh": "极端风暴",
        "short_zh": "风暴",
        "label_en": "Severe Storms",
        "priority": 3,
        "aliases": ("severestorms", "severe storms", "severe_storms"),
    },
    {
        "id": "seaLakeIce",
        "label_zh": "海冰/冰山异常",
        "short_zh": "海冰",
        "label_en": "Sea and Lake Ice",
        "priority": 1,
        "aliases": ("sealakeice", "sea and lake ice", "sea_lake_ice"),
    },
)

_EONET_ALIAS_MAP: dict[str, dict[str, Any]] = {}
for _cat in EONET_CATEGORIES:
    for _alias in _cat["aliases"]:
        _EONET_ALIAS_MAP[_alias.lower()] = _cat
    _EONET_ALIAS_MAP[_cat["id"].lower()] = _cat
    _EONET_ALIAS_MAP[_cat["label_en"].lower()] = _cat

_COMPASS_ZH: dict[str, str] = {
    "N": "北",
    "S": "南",
    "E": "东",
    "W": "西",
    "NE": "东北",
    "NW": "西北",
    "SE": "东南",
    "SW": "西南",
    "NNE": "东北偏北",
    "ENE": "东北偏东",
    "ESE": "东南偏东",
    "SSE": "东南偏南",
    "SSW": "西南偏南",
    "WSW": "西南偏西",
    "WNW": "西北偏西",
    "NNW": "西北偏北",
}

# Ordered longest/most-specific patterns first for clean Chinese geographic labels
_REGION_ZH_RULES: tuple[tuple[str, str], ...] = (
    ("papua new guinea", "巴布亚新几内亚"),
    ("south sandwich islands", "南桑威奇群岛"),
    ("southern mid-atlantic ridge", "南大西洋中脊"),
    ("northern mid-atlantic ridge", "北大西洋中脊"),
    ("central mid-atlantic ridge", "中大西洋中脊"),
    ("mid-atlantic ridge", "大西洋中脊"),
    ("pacific-antarctic ridge", "太平洋-南极洋脊"),
    ("southeast indian ridge", "东南印度洋脊"),
    ("southwest indian ridge", "西南印度洋脊"),
    ("central east pacific rise", "东太平洋海隆"),
    ("east pacific rise", "东太平洋海隆"),
    ("kermadec islands", "克马德克群岛"),
    ("solomon islands", "所罗门群岛"),
    ("loyalty islands", "洛亚蒂群岛"),
    ("mariana islands", "马里亚纳群岛"),
    ("kuril islands", "千岛群岛"),
    ("aleutian islands", "阿留申群岛"),
    ("ryukyu islands", "琉球群岛"),
    ("bonin islands", "小笠原群岛"),
    ("izu islands", "伊豆群岛"),
    ("volcano islands", "火山列岛"),
    ("balleny islands", "巴勒尼群岛"),
    ("macquarie island", "麦夸里岛"),
    ("new caledonia", "新喀里多尼亚"),
    ("new zealand", "新西兰"),
    ("el salvador", "萨尔瓦多"),
    ("costa rica", "哥斯达黎加"),
    ("puerto rico", "波多黎各"),
    ("dominican republic", "多米尼加"),
    ("banda sea", "班达海"),
    ("molucca sea", "马鲁古海"),
    ("flores sea", "弗洛勒斯海"),
    ("celebes sea", "苏拉威西海"),
    ("philippine sea", "菲律宾海"),
    ("east china sea", "东海海域"),
    ("south china sea", "南海海域"),
    ("sea of okhotsk", "鄂霍次克海"),
    ("bering sea", "白令海"),
    ("scotia sea", "斯科舍海"),
    ("drake passage", "德雷克海峡"),
    ("gulf of alaska", "阿拉斯加湾"),
    ("gulf of california", "加利福尼亚湾"),
    ("kamchatka", "俄堪察加半岛"),
    ("petropavlovsk", "堪察加彼得罗巴甫洛夫斯克"),
    ("taiwan", "中国台湾"),
    ("hualien", "花莲"),
    ("xinjiang", "中国新疆"),
    ("sichuan", "中国四川"),
    ("yunnan", "中国云南"),
    ("xizang", "中国西藏"),
    ("tibet", "中国西藏"),
    ("qinghai", "中国青海"),
    ("gansu", "中国甘肃"),
    ("china", "中国"),
    ("japan", "日本"),
    ("hokkaido", "北海道"),
    ("honshu", "本州"),
    ("kyushu", "九州"),
    ("okinawa", "冲绳"),
    ("fukushima", "福岛"),
    ("aomori", "青森"),
    ("ishinomaki", "石卷"),
    ("indonesia", "印度尼西亚"),
    ("sumatra", "苏门答腊"),
    ("sulawesi", "苏拉威西"),
    ("halmahera", "哈马黑拉"),
    ("java", "爪哇"),
    ("philippines", "菲律宾"),
    ("mindanao", "棉兰老岛"),
    ("luzon", "吕宋岛"),
    ("tonga", "汤加"),
    ("fiji", "斐济"),
    ("vanuatu", "瓦努阿图"),
    ("samoa", "萨摩亚"),
    ("chile", "智利"),
    ("peru", "秘鲁"),
    ("ecuador", "厄瓜多尔"),
    ("colombia", "哥伦比亚"),
    ("argentina", "阿根廷"),
    ("bolivia", "玻利维亚"),
    ("albania", "阿尔巴尼亚"),
    ("baja california sur", "南下加利福尼亚州"),
    ("baja california", "下加利福尼亚州"),
    ("new mexico", "美国新墨西哥"),
    ("mexico", "墨西哥"),
    ("guatemala", "危地马拉"),
    ("nicaragua", "尼加拉瓜"),
    ("panama", "巴拿马"),
    ("alaska", "美国阿拉斯加"),
    ("california", "美国加州"),
    ("hawaii", "美国夏威夷"),
    ("nevada", "美国内华达"),
    ("oregon", "美国俄勒冈"),
    ("washington", "美国华盛顿州"),
    ("texas", "美国得州"),
    ("arizona", "美国亚利桑那"),
    ("colorado", "美国科罗拉多"),
    ("montana", "美国蒙大拿"),
    ("idaho", "美国爱达荷"),
    ("utah", "美国犹他"),
    ("florida", "美国佛罗里达"),
    ("oklahoma", "美国俄克拉荷马"),
    ("british columbia", "加拿大不列颠哥伦比亚"),
    ("alberta", "加拿大阿尔伯塔"),
    ("canada", "加拿大"),
    ("brazil", "巴西"),
    ("siberia", "俄西伯利亚"),
    ("iceland", "冰岛"),
    ("turkey", "土耳其"),
    ("türkiye", "土耳其"),
    ("greece", "希腊"),
    ("italy", "意大利"),
    ("iran", "伊朗"),
    ("afghanistan", "阿富汗"),
    ("pakistan", "巴基斯坦"),
    ("tajikistan", "塔吉克斯坦"),
    ("kyrgyzstan", "吉尔吉斯斯坦"),
    ("kazakhstan", "哈萨克斯坦"),
    ("india", "印度"),
    ("myanmar", "缅甸"),
    ("nepal", "尼泊尔"),
    ("russia", "俄罗斯"),
    ("australia", "澳大利亚"),
    ("antarctica", "南极海域"),
)

_USGS_OFFSET_RE = re.compile(
    r"^(?P<dist>\d+(?:\.\d+)?)\s*km\s+(?P<dir>[NSEW]{1,3})\s+of\s+(?P<loc>.+)$",
    re.IGNORECASE,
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


def _parse_epoch_ms_utc(raw: Any) -> datetime | None:
    val = _parse_finite_float(raw)
    if val is None:
        return None
    try:
        return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def format_coords(lat: float, lon: float) -> str:
    """Format geographic latitude/longitude cleanly as e.g. '38.42°N, 142.08°E'."""
    lat_val = _parse_finite_float(lat)
    lon_val = _parse_finite_float(lon)
    if lat_val is None or lon_val is None:
        raise ValueError(f"Invalid coordinates: lat={lat!r}, lon={lon!r}")
    if not (-90.0 <= lat_val <= 90.0) or not (-180.0 <= lon_val <= 180.0):
        raise ValueError(f"Out-of-range coordinates: lat={lat_val}, lon={lon_val}")
    lat_hemi = "N" if lat_val >= 0 else "S"
    lon_hemi = "E" if lon_val >= 0 else "W"
    return f"{abs(lat_val):.2f}°{lat_hemi}, {abs(lon_val):.2f}°{lon_hemi}"


def _match_region_zh(text: str) -> str | None:
    lowered = text.lower()
    for needle, zh in _REGION_ZH_RULES:
        if re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", lowered):
            return zh
    return None


def localize_seismic_place(place: str) -> str:
    """Produce a concise Chinese/bilingual location label from a USGS place string."""
    cleaned = _clean_text(place)
    if not cleaned:
        return "未知震中海域"

    match = _USGS_OFFSET_RE.match(cleaned)
    if match:
        dist_km = int(round(float(match.group("dist"))))
        dir_key = match.group("dir").upper()
        dir_zh = _COMPASS_ZH.get(dir_key, dir_key)
        loc_part = _clean_text(match.group("loc"))
        # Offset is relative to the named locality, not its country. Preserve even
        # unfamiliar long names rather than converting a precise vector into a false one.
        parts = [p.strip() for p in loc_part.split(",") if p.strip()]
        locality = parts[0] if parts else loc_part
        exact_zh = dict(_REGION_ZH_RULES).get(locality.casefold())
        prefix = exact_zh or locality
        if len(parts) > 1:
            region = _match_region_zh(parts[-1]) or parts[-1]
            if region != prefix:
                prefix = region + ("" if exact_zh else " · ") + prefix
        return f"{prefix} {dir_zh}{dist_km}km"

    region_zh = _match_region_zh(cleaned)
    if region_zh:
        if "region" in cleaned.lower() and not region_zh.endswith(("海", "海域", "脊", "隆", "海峡")):
            return f"{region_zh}附近海域"
        return region_zh

    return cleaned[:28] + ("…" if len(cleaned) > 28 else "")


def localize_eonet_title(title: str, category_id: str) -> str:
    """Create a concise, broadcast-ready title for an EONET anomaly event."""
    cleaned = _clean_text(title)
    if not cleaned:
        return "未知自然异常事件"

    # Common concise prefixes for high-readability Chinese alert cards
    if category_id == "seaLakeIce":
        ice_match = re.match(r"^Iceberg\s+([A-Za-z0-9\-]+)(.*)$", cleaned, re.IGNORECASE)
        if ice_match:
            code = ice_match.group(1).upper()
            rest = _clean_text(ice_match.group(2))
            return f"巨型冰山 {code}" + (f" · {rest[:14]}" if rest else " 漂移追踪")

    if category_id == "severeStorms":
        cyc_match = re.match(
            r"^(Tropical Cyclone|Typhoon|Hurricane|Tropical Storm|Super Typhoon|Extratropical Storm)\s+(.+)$",
            cleaned,
            re.IGNORECASE,
        )
        if cyc_match:
            kind_raw = cyc_match.group(1).lower()
            name_raw = _clean_text(cyc_match.group(2))
            kind_map = {
                "tropical cyclone": "热带气旋",
                "typhoon": "台风",
                "super typhoon": "超强台风",
                "hurricane": "飓风",
                "tropical storm": "热带风暴",
                "extratropical storm": "温带气旋",
            }
            kind_zh = kind_map.get(kind_raw, "极端风暴")
            return f"{kind_zh} {name_raw}"[:34]

    if category_id == "volcanoes":
        vol_match = re.match(r"^(.+?)\s+Volcano(?:,\s*(.+))?$", cleaned, re.IGNORECASE)
        if vol_match:
            name_part = _clean_text(vol_match.group(1))
            region_part = _clean_text(vol_match.group(2) or "")
            region_zh = _match_region_zh(region_part) if region_part else None
            if region_zh:
                return f"{region_zh} · {name_part} 火山"[:34]
            return f"{name_part} 火山喷发监测"[:34]

    if category_id == "wildfires":
        region_zh = _match_region_zh(cleaned)
        # Keep key fire name without verbose county/RX/park boilerplate
        short = re.sub(
            r"^(?:Prescribed Fire|Wildfire|Brush Fire|Forest Fire)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        short_base = short.split(",")[0].strip()
        short_base = re.sub(
            r"\s+(?:National Park|State Park|National Forest)?\s*(?:Wildfire|Fire)$",
            "",
            short_base,
            flags=re.IGNORECASE,
        ).strip()
        if len(short_base) > 18:
            short_base = short_base[:18].rsplit(" ", 1)[0].strip() or short_base[:18]
        if region_zh and short_base:
            return f"{region_zh} · {short_base} 火情"
        if region_zh:
            return f"{region_zh} 活跃火情"

    if len(cleaned) <= 34:
        return cleaned
    return cleaned[:33].rstrip(" ,-·") + "…"


def _depth_class(depth_km: float | None) -> str:
    if depth_km is None:
        return "深度未知"
    if depth_km < 70.0:
        return "浅源"
    if depth_km <= 300.0:
        return "中源"
    return "深源"


# ---------------------------------------------------------------------------
# Module 1: USGS 24-Hour Global Earthquake Monitor
# ---------------------------------------------------------------------------

def classify_seismic_activity(
    max_mag: float,
    m45_count: int,
    *,
    tsunami_count: int = 0,
) -> dict[str, Any]:
    """Compute daily global seismic activity level (平稳 / 活跃 / 强震预警).

    Rules:
    - 强震预警 (severity 2, code 'warning'):
        max_mag >= 6.5, OR m45_count >= 30, OR (max_mag >= 6.0 and tsunami_count > 0)
    - 活跃 (severity 1, code 'active'):
        max_mag >= 5.5, OR m45_count >= 12
    - 平稳 (severity 0, code 'calm'):
        otherwise
    """
    mag = _parse_finite_float(max_mag)
    if mag is None:
        raise ValueError(f"Invalid max_mag: {max_mag!r}")
    count = int(m45_count)
    if count < 0:
        raise ValueError(f"Invalid m45_count: {m45_count!r}")

    if mag >= 6.5 or count >= 30 or (mag >= 6.0 and tsunami_count > 0):
        return {
            "activity_level": "强震预警",
            "activity_code": "warning",
            "severity": 2,
            "activity_commentary": "过去 24 小时出现强震或高频能量释放，环太平洋地震带需保持高度警戒",
        }
    if mag >= 5.5 or count >= 12:
        return {
            "activity_level": "活跃",
            "activity_code": "active",
            "severity": 1,
            "activity_commentary": "全球中强地震频率偏高，板块交界带能量释放持续活跃",
        }
    return {
        "activity_level": "平稳",
        "activity_code": "calm",
        "severity": 0,
        "activity_commentary": "过去 24 小时全球地壳活动整体平稳，未出现破坏性特大强震",
    }


def parse_usgs_earthquakes(
    payload: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Parse USGS ``all_day.geojson`` FeatureCollection into standardized seismic metrics."""
    if not isinstance(payload, dict):
        raise ValueError(f"USGS GeoJSON payload must be a dict, got {type(payload).__name__}")
    features = payload.get("features")
    if not isinstance(features, list):
        raise ValueError("USGS GeoJSON payload is missing 'features' list")

    now_utc = _utc_now(now)
    if not features:
        raise ValueError("USGS GeoJSON payload contains no valid earthquake features")
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    feed_generated_dt = _parse_epoch_ms_utc(metadata.get("generated"))
    # The all-day feed updates every minute. Permit temporary upstream delays,
    # but fail closed instead of broadcasting stale data as today's events.
    if (feed_generated_dt is None or not
            now_utc - timedelta(hours=2) <= feed_generated_dt <= now_utc + timedelta(minutes=5)):
        raise ValueError("USGS feed missing valid generated timestamp or stale")
    valid_quakes: list[dict[str, Any]] = []

    for idx, feat in enumerate(features):
        if not isinstance(feat, dict):
            continue
        props = feat.get("properties")
        geom = feat.get("geometry")
        if not isinstance(props, dict) or not isinstance(geom, dict):
            continue

        # Filter out non-earthquake anthropogenic events (quarry blast, explosion, etc.)
        event_type = _clean_text(props.get("type")).lower()
        if event_type and event_type != "earthquake":
            continue

        mag_val = _parse_finite_float(props.get("mag"))
        if mag_val is None or not (-2.0 <= mag_val <= 11.0):
            continue

        coords = geom.get("coordinates")
        if not isinstance(coords, (list, tuple)) or len(coords) < 2:
            continue
        lon_val = _parse_finite_float(coords[0])
        lat_val = _parse_finite_float(coords[1])
        if (
            lon_val is None
            or lat_val is None
            or not (-180.0 <= lon_val <= 180.0)
            or not (-90.0 <= lat_val <= 90.0)
        ):
            continue

        raw_depth = _parse_finite_float(coords[2]) if len(coords) >= 3 else None
        depth_km = round(max(0.0, raw_depth), 1) if raw_depth is not None else None
        depth_cls = _depth_class(depth_km)
        depth_label = f"{depth_km:.1f} km" if depth_km is not None else "未知"

        time_ms = _parse_finite_float(props.get("time"))
        event_dt = _parse_epoch_ms_utc(time_ms)
        if event_dt is None or not now_utc - timedelta(hours=24) <= event_dt <= now_utc:
            continue
        time_utc = event_dt.isoformat(timespec="seconds")
        delta_min = max(0, int((now_utc - event_dt).total_seconds() // 60))
        if delta_min < 60:
            age_label = f"{max(1, delta_min)}m前"
        elif delta_min < 24 * 60:
            age_label = f"{delta_min // 60}h前"
        else:
            age_label = event_dt.strftime("%m/%d UTC")
        time_short = event_dt.strftime("%H:%M UTC")

        place_raw = _clean_text(props.get("place")) or "Unknown seismic zone"
        quake_id = _clean_text(feat.get("id")) or f"usgs-{idx}"
        tsunami_flag = bool(props.get("tsunami"))
        alert_raw = _clean_text(props.get("alert")).lower() or None

        mag_rounded = round(mag_val, 1)
        valid_quakes.append(
            {
                "id": quake_id,
                "mag": mag_rounded,
                "mag_label": f"M{mag_rounded:.1f}",
                "mag_type": _clean_text(props.get("magType")) or "mw",
                "place": place_raw,
                "place_zh": localize_seismic_place(place_raw),
                "depth_km": depth_km,
                "depth_label": depth_label,
                "depth_class": depth_cls,
                "latitude": round(lat_val, 4),
                "longitude": round(lon_val, 4),
                "coords_label": format_coords(lat_val, lon_val),
                "time_ms": int(time_ms) if time_ms is not None else 0,
                "time_utc": time_utc,
                "time_short_label": time_short,
                "age_label": age_label,
                "tsunami": tsunami_flag,
                "alert": alert_raw,
            }
        )

    if not valid_quakes:
        raise ValueError("USGS GeoJSON payload contains no valid earthquake features")

    def _quake_sort_key(item: dict[str, Any]) -> tuple[float, int, float, str]:
        depth_tie = item["depth_km"] if item["depth_km"] is not None else 9999.0
        return (-item["mag"], -item["time_ms"], depth_tie, item["id"])

    valid_quakes.sort(key=_quake_sort_key)
    m45_quakes = [q for q in valid_quakes if q["mag"] >= M45_THRESHOLD]
    m5_count = sum(1 for q in valid_quakes if q["mag"] >= 5.0)
    m6_count = sum(1 for q in valid_quakes if q["mag"] >= 6.0)
    tsunami_count = sum(1 for q in valid_quakes if q["tsunami"])

    # Prefer M4.5+ for Top 3; if fewer than 3 M4.5+ exist, backfill from all valid quakes
    top_pool: list[dict[str, Any]] = list(m45_quakes[:TOP_EARTHQUAKES_LIMIT])
    if len(top_pool) < TOP_EARTHQUAKES_LIMIT:
        seen_ids = {q["id"] for q in top_pool}
        for q in valid_quakes:
            if q["id"] in seen_ids:
                continue
            top_pool.append(q)
            seen_ids.add(q["id"])
            if len(top_pool) >= TOP_EARTHQUAKES_LIMIT:
                break

    top_earthquakes: list[dict[str, Any]] = []
    for rank, q in enumerate(top_pool, start=1):
        entry = {k: v for k, v in q.items() if k != "time_ms"}
        entry["rank"] = rank
        top_earthquakes.append(entry)

    strongest = top_earthquakes[0]
    activity = classify_seismic_activity(
        strongest["mag"],
        len(m45_quakes),
        tsunami_count=tsunami_count,
    )

    return {
        "available": True,
        "feed_title": _clean_text(metadata.get("title")) or "USGS All Earthquakes, Past Day",
        "feed_generated_utc": (
            feed_generated_dt.isoformat(timespec="seconds") if feed_generated_dt else ""
        ),
        "total_all_magnitudes": len(valid_quakes),
        "m45_count": len(m45_quakes),
        "m5_count": m5_count,
        "m6_count": m6_count,
        "tsunami_count": tsunami_count,
        "max_mag": strongest["mag"],
        "max_mag_label": strongest["mag_label"],
        **activity,
        "strongest": strongest,
        "top_earthquakes": top_earthquakes,
    }


def fetch_usgs_earthquakes(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
) -> dict[str, Any]:
    raw = fetcher(
        USGS_ALL_DAY_URL,
        timeout=timeout,
        user_agent=WORLD_ANOMALIES_USER_AGENT,
    )
    return parse_usgs_earthquakes(raw, now=now)


# ---------------------------------------------------------------------------
# Module 2: NASA EONET v3 Active Natural Anomaly Events
# ---------------------------------------------------------------------------

def _extract_eonet_lon_lat(geometry_obj: dict[str, Any]) -> tuple[float, float] | None:
    """Extract (lon, lat) from an EONET GeoJSON Point, Polygon, or MultiPoint geometry."""
    gtype = _clean_text(geometry_obj.get("type")).lower()
    coords = geometry_obj.get("coordinates")
    if not isinstance(coords, (list, tuple)) or not coords:
        return None

    def _valid_pair(pair: Any) -> tuple[float, float] | None:
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            return None
        lon = _parse_finite_float(pair[0])
        lat = _parse_finite_float(pair[1])
        if (
            lon is None
            or lat is None
            or not (-180.0 <= lon <= 180.0)
            or not (-90.0 <= lat <= 90.0)
        ):
            return None
        return (lon, lat)

    if gtype == "point" or (not gtype and _valid_pair(coords) is not None):
        return _valid_pair(coords)

    if gtype == "polygon":
        ring = coords[0] if isinstance(coords[0], (list, tuple)) else []
        pts = [p for p in (_valid_pair(vertex) for vertex in ring) if p is not None]
        if not pts:
            return None
        # Exclude closing duplicate vertex if present when computing centroid
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts = pts[:-1]
        avg_lon = sum(p[0] for p in pts) / len(pts)
        avg_lat = sum(p[1] for p in pts) / len(pts)
        return (avg_lon, avg_lat)

    if gtype in {"multipoint", "linestring"}:
        pts = [p for p in (_valid_pair(vertex) for vertex in coords) if p is not None]
        if not pts:
            return None
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    return None


def _resolve_eonet_category(raw_cat: Any) -> dict[str, Any] | None:
    if not isinstance(raw_cat, dict):
        return None
    for key in ("id", "title"):
        val = _clean_text(raw_cat.get(key)).lower()
        if val and val in _EONET_ALIAS_MAP:
            return _EONET_ALIAS_MAP[val]
    return None


def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load 7-day EONET cooldown history from local file or ``history/world-anomalies.json``."""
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
        history_store.prune_entries(normalized, ttl_days=EONET_COOLDOWN_DAYS, now=now)
        return normalized

    active_store = store or history_store.HistoryStore(
        CHANNEL_SLUG,
        ttl_days=EONET_COOLDOWN_DAYS,
    )
    return active_store.load(now=now, prune=True)


def extract_cooled_eonet_ids(
    history_data: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    ttl_days: int = EONET_COOLDOWN_DAYS,
) -> set[str]:
    """Return EONET event IDs still inside the 7-day Toronto calendar cooldown window."""
    if not isinstance(history_data, dict):
        return set()
    normalized = history_store._normalize_history(history_data, CHANNEL_SLUG)
    history_store.prune_entries(normalized, ttl_days=ttl_days, now=now)
    today = history_store.toronto_date_str(now)
    cooled: set[str] = set()
    for raw_key, entry in normalized["entries"].items():
        # Regenerating a published day should not hide its own featured events.
        # Compare the report date, not recorded_at (late recovery can write tomorrow).
        meta = entry.get("meta") if isinstance(entry, dict) else None
        if isinstance(meta, dict) and meta.get("market_date") == today:
            continue
        key = str(raw_key).strip()
        if not key:
            continue
        if key.startswith(EONET_HISTORY_PREFIX):
            ev_id = key.removeprefix(EONET_HISTORY_PREFIX).strip()
            if ev_id:
                cooled.add(ev_id)
            continue
        if isinstance(entry, dict):
            meta = entry.get("meta")
            if isinstance(meta, dict):
                ev_id = _clean_text(meta.get("event_id"))
                if ev_id:
                    cooled.add(ev_id)
                    continue
        cooled.add(key)
    return cooled


def _select_featured_eonet(
    candidates: list[dict[str, Any]],
    *,
    limit: int = FEATURED_EONET_LIMIT,
) -> list[dict[str, Any]]:
    by_category: dict[str, list[dict[str, Any]]] = {}
    for cand in candidates:
        by_category.setdefault(cand["category_id"], []).append(cand)

    representatives: list[dict[str, Any]] = []
    for _cat_id, items in by_category.items():
        items.sort(
            key=lambda x: (x["_sort_dt"], x["_priority"], x["id"]),
            reverse=True,
        )
        representatives.append(items[0])

    representatives.sort(
        key=lambda x: (x["_sort_dt"], x["_priority"], x["id"]),
        reverse=True,
    )

    featured: list[dict[str, Any]] = list(representatives[:limit])
    if len(featured) < limit:
        chosen_ids = {ev["id"] for ev in featured}
        remaining = [ev for ev in candidates if ev["id"] not in chosen_ids]
        remaining.sort(
            key=lambda x: (x["_sort_dt"], x["_priority"], x["id"]),
            reverse=True,
        )
        for ev in remaining:
            featured.append(ev)
            if len(featured) >= limit:
                break
    return featured


def parse_eonet_events(
    payload: Any,
    *,
    now: datetime | None = None,
    cooled_event_ids: set[str] | Iterable[str] | None = None,
) -> dict[str, Any]:
    """Parse NASA EONET v3 open events into 4 category counts and 2-3 recent typical events."""
    if not isinstance(payload, dict):
        raise ValueError(f"NASA EONET payload must be a dict, got {type(payload).__name__}")
    events = payload.get("events")
    if not isinstance(events, list):
        raise ValueError("NASA EONET payload is missing 'events' list")

    now_utc = _utc_now(now)
    cooled = {str(x).strip() for x in (cooled_event_ids or ()) if str(x).strip()}
    counts: dict[str, int] = {cat["id"]: 0 for cat in EONET_CATEGORIES}
    other_count = 0
    total_open_events = 0
    tracked_candidates: list[dict[str, Any]] = []
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        # Only count currently open events
        if ev.get("closed"):
            continue
        total_open_events += 1

        raw_cats = ev.get("categories")
        matched_cats: list[dict[str, Any]] = []
        seen_cat_ids: set[str] = set()
        if isinstance(raw_cats, list):
            for rc in raw_cats:
                resolved = _resolve_eonet_category(rc)
                if resolved and resolved["id"] not in seen_cat_ids:
                    matched_cats.append(resolved)
                    seen_cat_ids.add(resolved["id"])

        if "wildfires" in seen_cat_ids and re.search(
            r"\b(?:rx|(?:prescribed|controlled|planned|agricultural|agriculture|crop|stubble|field)"
            r"[\s-]+(?:fires?|burns?|burning))\b",
            _clean_text(ev.get("title")), re.I,
        ):
            matched_cats = [cat for cat in matched_cats if cat["id"] != "wildfires"]

        if not matched_cats:
            other_count += 1
            continue

        for cat in matched_cats:
            counts[cat["id"]] += 1

        # Select latest geometry entry by parsed UTC timestamp (fallback to last item)
        raw_geoms = ev.get("geometry")
        latest_geom: dict[str, Any] | None = None
        latest_dt: datetime | None = None
        if isinstance(raw_geoms, list):
            best_key: tuple[datetime, int] | None = None
            for g_idx, g_obj in enumerate(raw_geoms):
                if not isinstance(g_obj, dict):
                    continue
                g_dt = _parse_iso_utc(g_obj.get("date"))
                cand_key = (g_dt or epoch_min, g_idx)
                if best_key is None or cand_key > best_key:
                    best_key = cand_key
                    latest_geom = g_obj
                    latest_dt = g_dt

        # All open events contribute to the 30-day category counts above.
        # Only demonstrably recent updates can be featured as recent events.
        if latest_dt is None or not now_utc - timedelta(days=3) <= latest_dt <= now_utc + timedelta(hours=1):
            continue
        lon_lat = _extract_eonet_lon_lat(latest_geom) if latest_geom is not None else None
        if lon_lat is None:
            continue
        lon_val, lat_val = lon_lat

        primary_cat = sorted(matched_cats, key=lambda c: -int(c["priority"]))[0]
        title_raw = _clean_text(ev.get("title"))
        if not title_raw:
            continue

        mag_val = _parse_finite_float(latest_geom.get("magnitudeValue")) if latest_geom else None
        mag_unit = _clean_text(latest_geom.get("magnitudeUnit")) if latest_geom else ""
        updated_utc = latest_dt.isoformat(timespec="seconds") if latest_dt else ""
        updated_label = latest_dt.strftime("%m/%d UTC") if latest_dt else "近期活跃"

        tracked_candidates.append(
            {
                "id": _clean_text(ev.get("id")) or f"eonet-{idx}",
                "title": title_raw,
                "short_title": localize_eonet_title(title_raw, primary_cat["id"]),
                "category_id": primary_cat["id"],
                "category_zh": primary_cat["label_zh"],
                "category_short_zh": primary_cat["short_zh"],
                "category_en": primary_cat["label_en"],
                "latitude": round(lat_val, 4),
                "longitude": round(lon_val, 4),
                "coords_label": format_coords(lat_val, lon_val),
                "updated_utc": updated_utc,
                "updated_label": updated_label,
                "magnitude_value": round(mag_val, 1) if mag_val is not None else None,
                "magnitude_unit": mag_unit or None,
                "_sort_dt": latest_dt or epoch_min,
                "_priority": int(primary_cat["priority"]),
            }
        )

    total_tracked = sum(counts.values())
    if total_tracked == 0:
        raise ValueError("NASA EONET payload contains no open tracked anomaly events")

    # Apply 7-day cooldown to featured EONET picks while preserving full global category counts.
    fresh_candidates = [c for c in tracked_candidates if c["id"] not in cooled]
    cooled_candidates = [c for c in tracked_candidates if c["id"] in cooled]

    featured = _select_featured_eonet(fresh_candidates, limit=FEATURED_EONET_LIMIT)
    cooldown_skipped_count = len(cooled_candidates)

    cleaned_featured = [
        {k: v for k, v in ev.items() if not k.startswith("_")}
        for ev in featured
    ]

    categories_list = [
        {
            "id": cat["id"],
            "label_zh": cat["label_zh"],
            "short_zh": cat["short_zh"],
            "label_en": cat["label_en"],
            "count": counts[cat["id"]],
        }
        for cat in EONET_CATEGORIES
    ]

    return {
        "available": True,
        "total_open_events": total_open_events,
        "total_tracked": total_tracked,
        "other_count": other_count,
        "counts": counts,
        "categories": categories_list,
        "featured_events": cleaned_featured,
        "cooldown_skipped_count": cooldown_skipped_count,
    }


def fetch_eonet_events(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    cooled_event_ids: set[str] | Iterable[str] | None = None,
) -> dict[str, Any]:
    raw = fetcher(
        NASA_EONET_URL,
        params=dict(NASA_EONET_PARAMS),
        timeout=timeout,
        user_agent=WORLD_ANOMALIES_USER_AGENT,
    )
    return parse_eonet_events(raw, now=now, cooled_event_ids=cooled_event_ids)


# ---------------------------------------------------------------------------
# Fail-Closed Quality Gate & Unified Payload Assembly
# ---------------------------------------------------------------------------

def validate_quality_gate(
    *,
    earthquakes: dict[str, Any],
    eonet: dict[str, Any],
    errors: list[str],
    min_valid_modules: int = MIN_VALID_MODULES,
) -> dict[str, Any]:
    """Fail-closed quality gate: USGS is strictly mandatory and >= 1/2 sources must succeed."""
    usgs_ok = bool(
        isinstance(earthquakes, dict)
        and earthquakes.get("available") is True
        and isinstance(earthquakes.get("strongest"), dict)
        and earthquakes["strongest"].get("mag") is not None
    )
    eonet_ok = bool(
        isinstance(eonet, dict)
        and eonet.get("available") is True
        and int(eonet.get("total_tracked") or 0) >= 1
    )

    valid_modules = int(usgs_ok) + int(eonet_ok)
    detail = f"; errors={errors}" if errors else ""

    if not usgs_ok:
        raise RuntimeError(
            f"Quality gate failed: mandatory USGS earthquake module is unavailable{detail}"
        )
    if valid_modules < min_valid_modules:
        raise RuntimeError(
            f"Quality gate failed: only {valid_modules}/2 modules valid "
            f"(minimum required: {min_valid_modules}){detail}"
        )

    degraded_modules: list[str] = []
    if not eonet_ok:
        degraded_modules.append("eonet")

    return {
        "status": "pass",
        "valid_modules": valid_modules,
        "total_modules": 2,
        "minimum_required_modules": min_valid_modules,
        "usgs_ok": usgs_ok,
        "eonet_ok": eonet_ok,
        "degraded_modules": degraded_modules,
    }


def _build_daily_headline(
    earthquakes: dict[str, Any],
    eonet: dict[str, Any],
) -> str:
    strongest = earthquakes["strongest"]
    parts = [
        f"最强 {strongest['mag_label']} ({earthquakes['activity_level']})",
        f"24h M4.5+ 共 {earthquakes['m45_count']} 次",
    ]
    if eonet.get("available"):
        c = eonet.get("counts") or {}
        parts.append(
            f"火山{c.get('volcanoes', 0)}·风暴{c.get('severeStorms', 0)}·野火{c.get('wildfires', 0)}"
        )
    return " · ".join(parts)


def build_daily_payload(
    *,
    usgs_raw: Any = None,
    eonet_raw: Any = None,
    usgs_error: str | None = None,
    eonet_error: str | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    """Assemble and quality-gate the daily world-anomalies payload from raw API outputs."""
    now_utc = _utc_now(now)
    market_date = now_utc.astimezone(CHANNEL_TZ).date().isoformat()
    errors: list[str] = []
    cooled_eonet_ids = extract_cooled_eonet_ids(history_data, now=now_utc) if history_data else set()

    # 1. USGS 24h Earthquakes (mandatory primary signal)
    if usgs_error:
        errors.append(f"usgs: {usgs_error}")
        earthquakes: dict[str, Any] = {
            "available": False,
            "m45_count": 0,
            "strongest": None,
            "top_earthquakes": [],
            "degraded_reason": usgs_error,
        }
    else:
        try:
            earthquakes = parse_usgs_earthquakes(usgs_raw, now=now_utc)
        except Exception as exc:
            errors.append(f"usgs: {exc}")
            earthquakes = {
                "available": False,
                "m45_count": 0,
                "strongest": None,
                "top_earthquakes": [],
                "degraded_reason": str(exc),
            }

    # 2. NASA EONET v3 Active Natural Anomalies (graceful degradation if unavailable)
    empty_counts = {cat["id"]: 0 for cat in EONET_CATEGORIES}
    empty_cats = [
        {
            "id": cat["id"],
            "label_zh": cat["label_zh"],
            "short_zh": cat["short_zh"],
            "label_en": cat["label_en"],
            "count": 0,
        }
        for cat in EONET_CATEGORIES
    ]
    if eonet_error:
        errors.append(f"eonet: {eonet_error}")
        eonet: dict[str, Any] = {
            "available": False,
            "total_open_events": 0,
            "total_tracked": 0,
            "other_count": 0,
            "counts": empty_counts,
            "categories": empty_cats,
            "featured_events": [],
            "cooldown_skipped_count": 0,
            "degraded_reason": eonet_error,
        }
    else:
        try:
            eonet = parse_eonet_events(
                eonet_raw,
                now=now_utc,
                cooled_event_ids=cooled_eonet_ids,
            )
        except Exception as exc:
            errors.append(f"eonet: {exc}")
            eonet = {
                "available": False,
                "total_open_events": 0,
                "total_tracked": 0,
                "other_count": 0,
                "counts": empty_counts,
                "categories": empty_cats,
                "featured_events": [],
                "cooldown_skipped_count": 0,
                "degraded_reason": str(exc),
            }

    quality_gate = validate_quality_gate(
        earthquakes=earthquakes,
        eonet=eonet,
        errors=errors,
    )

    strongest = earthquakes["strongest"]
    eonet_counts = eonet.get("counts") or {}

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "board_title": BOARD_TITLE,
        "market_date": market_date,
        "generated_at": now_utc.isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "summary": {
            "headline": _build_daily_headline(earthquakes, eonet),
            "activity_level": earthquakes["activity_level"],
            "activity_code": earthquakes["activity_code"],
            "max_mag": strongest["mag"],
            "max_mag_label": strongest["mag_label"],
            "max_place_zh": strongest["place_zh"],
            "max_coords_label": strongest["coords_label"],
            "m45_count": earthquakes["m45_count"],
            "volcanoes_count": eonet_counts.get("volcanoes", 0) if eonet["available"] else None,
            "wildfires_count": eonet_counts.get("wildfires", 0) if eonet["available"] else None,
            "severe_storms_count": eonet_counts.get("severeStorms", 0) if eonet["available"] else None,
            "sea_lake_ice_count": eonet_counts.get("seaLakeIce", 0) if eonet["available"] else None,
            "valid_modules": quality_gate["valid_modules"],
        },
        "earthquakes": earthquakes,
        "eonet": eonet,
        "quality_gate": quality_gate,
        "errors": errors,
    }


def collect_live_payload(
    *,
    now: datetime | None = None,
    timeout: float = 20.0,
    fetcher: Callable[..., Any] = http_utils.get_json,
    history_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch both official keyless sources live and assemble the quality-gated payload."""
    now_utc = _utc_now(now)

    usgs_raw: Any = None
    usgs_error: str | None = None
    try:
        usgs_raw = fetcher(
            USGS_ALL_DAY_URL,
            timeout=timeout,
            user_agent=WORLD_ANOMALIES_USER_AGENT,
        )
    except Exception as exc:
        usgs_error = str(exc)

    eonet_raw: Any = None
    eonet_error: str | None = None
    try:
        eonet_raw = fetcher(
            NASA_EONET_URL,
            params=dict(NASA_EONET_PARAMS),
            timeout=timeout,
            user_agent=WORLD_ANOMALIES_USER_AGENT,
        )
    except Exception as exc:
        eonet_error = str(exc)

    return build_daily_payload(
        usgs_raw=usgs_raw,
        eonet_raw=eonet_raw,
        usgs_error=usgs_error,
        eonet_error=eonet_error,
        history_data=history_data,
        now=now_utc,
        source_mode="live",
    )


# ---------------------------------------------------------------------------
# Deterministic offline synthetic demo fixtures
# ---------------------------------------------------------------------------

def demo_raw_sources(now: datetime | None = None) -> dict[str, Any]:
    """Build realistic offline fixtures matching live USGS GeoJSON and NASA EONET v3 schemas."""
    now_utc = _utc_now(now)

    def _ms(hours_ago: float) -> int:
        dt = now_utc - timedelta(hours=hours_ago)
        return int(dt.timestamp() * 1000)

    usgs_features = [
        {
            "type": "Feature",
            "id": "us2026demo01",
            "properties": {
                "mag": 6.6,
                "place": "62 km E of Ishinomaki, Japan",
                "time": _ms(2.5),
                "type": "earthquake",
                "magType": "mww",
                "tsunami": 0,
                "alert": "yellow",
            },
            "geometry": {"type": "Point", "coordinates": [142.084, 38.421, 34.6]},
        },
        {
            "type": "Feature",
            "id": "us2026demo02",
            "properties": {
                "mag": 5.9,
                "place": "48 km E of ‘Ohonua, Tonga",
                "time": _ms(5.2),
                "type": "earthquake",
                "magType": "mww",
                "tsunami": 0,
                "alert": "green",
            },
            "geometry": {"type": "Point", "coordinates": [-174.494, -21.376, 10.0]},
        },
        {
            "type": "Feature",
            "id": "us2026demo03",
            "properties": {
                "mag": 5.5,
                "place": "94 km WNW of Coquimbo, Chile",
                "time": _ms(8.1),
                "type": "earthquake",
                "magType": "mww",
                "tsunami": 0,
                "alert": "green",
            },
            "geometry": {"type": "Point", "coordinates": [-72.182, -29.614, 42.8]},
        },
        # Additional M4.5+ events to produce realistic 24h global count (16 M4.5+ total)
        *[
            {
                "type": "Feature",
                "id": f"us2026demo_m45_{idx:02d}",
                "properties": {
                    "mag": round(4.5 + (idx % 8) * 0.1, 1),
                    "place": loc,
                    "time": _ms(3.0 + idx * 1.4),
                    "type": "earthquake",
                    "magType": "mb",
                    "tsunami": 0,
                    "alert": None,
                },
                "geometry": {"type": "Point", "coordinates": [lon, lat, depth]},
            }
            for idx, (loc, lon, lat, depth) in enumerate(
                [
                    ("103 km W of Lata, Solomon Islands", 164.86, -10.66, 77.2),
                    ("southern Mid-Atlantic Ridge", -13.80, -14.21, 10.0),
                    ("South Sandwich Islands region", -25.93, -60.72, 10.0),
                    ("118 km NNW of Tobelo, Indonesia", 127.61, 2.71, 86.5),
                    ("75 km SE of Davao, Philippines", 126.15, 6.58, 52.0),
                    ("Kermadec Islands region", -177.24, -30.18, 125.4),
                    ("84 km E of Hualien City, Taiwan", 122.41, 23.95, 22.1),
                    ("142 km SSW of Kokopo, Papua New Guinea", 151.92, -5.54, 44.0),
                    ("66 km SSE of Petropavlovsk, Kamchatka", 159.35, 52.49, 39.2),
                    ("95 km W of Port-Vila, Vanuatu", 167.42, -17.71, 31.8),
                    ("121 km NNE of Nadi, Fiji", 177.84, -16.76, 512.0),
                    ("54 km SSW of Adak, Alaska", -176.95, 51.41, 28.0),
                    ("88 km SW of Arequipa, Peru", -72.11, -16.95, 64.5),
                ],
                start=1,
            )
        ],
        # Sub-4.5 micro-quakes (must NOT be counted toward M4.5+)
        {
            "type": "Feature",
            "id": "ak2026demo_small_1",
            "properties": {
                "mag": 2.4,
                "place": "18 km NE of Susitna, Alaska",
                "time": _ms(1.0),
                "type": "earthquake",
                "magType": "ml",
                "tsunami": 0,
                "alert": None,
            },
            "geometry": {"type": "Point", "coordinates": [-150.43, 61.59, 49.9]},
        },
        {
            "type": "Feature",
            "id": "ci2026demo_small_2",
            "properties": {
                "mag": 3.1,
                "place": "11 km W of Ridgecrest, California",
                "time": _ms(0.6),
                "type": "earthquake",
                "magType": "ml",
                "tsunami": 0,
                "alert": None,
            },
            "geometry": {"type": "Point", "coordinates": [-117.79, 35.62, 6.2]},
        },
    ]

    usgs_raw = {
        "type": "FeatureCollection",
        "metadata": {
            "generated": int(now_utc.timestamp() * 1000),
            "url": USGS_ALL_DAY_URL,
            "title": "USGS All Earthquakes, Past Day",
            "status": 200,
            "count": len(usgs_features),
        },
        "features": usgs_features,
    }

    def _iso(days_ago: float) -> str:
        return (now_utc - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    eonet_events = [
        # Severe Storms (2) — multi-point track to exercise latest geometry extraction
        {
            "id": "EONET_DEMO_STORM_1",
            "title": "Tropical Cyclone 08P",
            "closed": None,
            "categories": [{"id": "severeStorms", "title": "Severe Storms"}],
            "geometry": [
                {"date": _iso(3.0), "type": "Point", "coordinates": [-147.0, -10.3], "magnitudeValue": 45.0, "magnitudeUnit": "kts"},
                {"date": _iso(0.4), "type": "Point", "coordinates": [-148.9, -15.3], "magnitudeValue": 75.0, "magnitudeUnit": "kts"},
            ],
        },
        {
            "id": "EONET_DEMO_STORM_2",
            "title": "Extratropical Storm North Atlantic",
            "closed": None,
            "categories": [{"id": "severeStorms", "title": "Severe Storms"}],
            "geometry": [
                {"date": _iso(2.5), "type": "Point", "coordinates": [-34.2, 51.8], "magnitudeValue": 55.0, "magnitudeUnit": "kts"},
            ],
        },
        # Volcanoes (3)
        {
            "id": "EONET_DEMO_VOL_1",
            "title": "Kilauea Volcano, Hawaii",
            "closed": None,
            "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
            "geometry": [{"date": _iso(0.8), "type": "Point", "coordinates": [-155.287, 19.421]}],
        },
        {
            "id": "EONET_DEMO_VOL_2",
            "title": "Karangetang Volcano, Indonesia",
            "closed": None,
            "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
            "geometry": [{"date": _iso(5.0), "type": "Point", "coordinates": [125.407, 2.781]}],
        },
        {
            "id": "EONET_DEMO_VOL_3",
            "title": "Yasur Volcano, Vanuatu",
            "closed": None,
            "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
            "geometry": [{"date": _iso(9.0), "type": "Point", "coordinates": [169.447, -19.532]}],
        },
        # Wildfires (12)
        {
            "id": "EONET_DEMO_FIRE_1",
            "title": "Grampians National Park Wildfire, Australia",
            "closed": None,
            "categories": [{"id": "wildfires", "title": "Wildfires"}],
            "geometry": [{"date": _iso(1.1), "type": "Point", "coordinates": [142.452, -37.214]}],
        },
        *[
            {
                "id": f"EONET_DEMO_FIRE_{idx}",
                "title": f"Prescribed Fire Unit {idx:02d}, Texas",
                "closed": None,
                "categories": [{"id": "wildfires", "title": "Wildfires"}],
                "geometry": [
                    {
                        "date": _iso(2.0 + idx * 0.5),
                        "type": "Point",
                        "coordinates": [-95.2 + idx * 0.15, 29.4 + idx * 0.08],
                    }
                ],
            }
            for idx in range(2, 13)
        ],
        # Sea and Lake Ice (9)
        {
            "id": "EONET_DEMO_ICE_1",
            "title": "Iceberg A23a",
            "closed": None,
            "categories": [{"id": "seaLakeIce", "title": "Sea and Lake Ice"}],
            "geometry": [{"date": _iso(1.8), "type": "Point", "coordinates": [-43.18, -56.42]}],
        },
        *[
            {
                "id": f"EONET_DEMO_ICE_{idx}",
                "title": f"Iceberg B2{idx}A",
                "closed": None,
                "categories": [{"id": "seaLakeIce", "title": "Sea and Lake Ice"}],
                "geometry": [
                    {
                        "date": _iso(3.0 + idx),
                        "type": "Point",
                        "coordinates": [160.0 - idx * 14.0, -67.5 + idx * 0.6],
                    }
                ],
            }
            for idx in range(2, 10)
        ],
        # Closed event — must be ignored
        {
            "id": "EONET_DEMO_CLOSED",
            "title": "Closed Historical Wildfire",
            "closed": _iso(6.0),
            "categories": [{"id": "wildfires", "title": "Wildfires"}],
            "geometry": [{"date": _iso(8.0), "type": "Point", "coordinates": [-120.0, 38.0]}],
        },
    ]

    eonet_raw = {
        "title": "EONET Events",
        "description": "Natural events from EONET.",
        "link": NASA_EONET_URL,
        "events": eonet_events,
    }

    return {
        "usgs_raw": usgs_raw,
        "eonet_raw": eonet_raw,
    }


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/world-anomalies.json``."""
    eq = payload.get("earthquakes") or {}
    strongest = eq.get("strongest") if isinstance(eq.get("strongest"), dict) else {}
    eonet = payload.get("eonet") or {}
    featured = eonet.get("featured_events") or []
    return {
        "market_date": str(payload.get("market_date") or ""),
        "earthquakes": {
            "m45_count": eq.get("m45_count"),
            "activity_level": eq.get("activity_level"),
            "max_mag": strongest.get("mag"),
            "max_place_zh": strongest.get("place_zh"),
        },
        "eonet": {
            "available": bool(eonet.get("available")),
            "total_tracked": eonet.get("total_tracked"),
            "counts": dict(eonet.get("counts") or {}),
            "featured_ids": [str(ev["id"]) for ev in featured if isinstance(ev, dict) and ev.get("id")],
        },
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 7-day EONET cooldown history and 14-day snapshot locally."""
    market_date = str(payload["market_date"])
    eonet = payload.get("eonet") or {}
    featured = eonet.get("featured_events") or []
    item_ids: list[str] = []
    meta_by_id: dict[str, dict[str, Any]] = {}
    for ev in featured:
        if not isinstance(ev, dict):
            continue
        ev_id = _clean_text(ev.get("id"))
        if not ev_id:
            continue
        key = f"{EONET_HISTORY_PREFIX}{ev_id}"
        if key not in meta_by_id:
            item_ids.append(key)
            meta_by_id[key] = {
                "event_id": ev_id,
                "title": ev.get("title"),
                "short_title": ev.get("short_title"),
                "category_id": ev.get("category_id"),
                "market_date": market_date,
            }

    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel=CHANNEL_SLUG,
        item_ids=item_ids,
        meta_by_id=meta_by_id or None,
        ttl_days=EONET_COOLDOWN_DAYS,
        market_date=market_date,
        message=f"Record {len(item_ids)} world-anomalies EONET cooldown item(s) for {market_date}",
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel=CHANNEL_SLUG,
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record world-anomalies snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def write_payload(payload: dict[str, Any], output_path: Path = DEFAULT_OUTPUT_PATH) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch 24-hour global anomaly telemetry for world-anomalies (世界异常档案)."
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
        help="Optional local JSON path instead of upload-state history/world-anomalies.json.",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading HistoryStore and staging pending files (dry run).",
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
