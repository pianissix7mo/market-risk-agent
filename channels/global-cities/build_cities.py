#!/usr/bin/env python3
"""Reproducible builder that generates ``cities.json`` (500 global cities) from GeoNames + Wikidata.

Data sources (open data, zero AI hand-crafting):
1. GeoNames Gazetteer ``cities15000.zip`` & ``countryInfo.txt`` (CC BY 4.0):
   - https://download.geonames.org/export/dump/cities15000.zip
   - https://download.geonames.org/export/dump/countryInfo.txt
2. Wikidata SPARQL ``wdt:P1566`` / ``wdt:P297`` (CC0 1.0 Public Domain):
   - Resolves authoritative Simplified Chinese (``zh-cn`` / ``zh-hans``) city
     and country names cleanly without Japanese/Traditional/historical noise.

Selection strategy (deterministic, 500 cities):
- Excludes urban boroughs/sub-districts (``PPLX``) and enforces Haversine
  spatial separation (default >= 45 km within the same country) so megacity
  suburbs do not consume duplicate slots.
- Tier 1: Curated global benchmark & extreme-climate anchor GeoNames IDs
  (including Toronto, New York, Tokyo, Beijing, Shanghai, Singapore, Dubai,
  Reykjavik, Yakutsk, New Delhi, Sydney, Zurich, Yellowknife, Ushuaia, etc.).
- Tier 2: National capitals (``PPLC`` or largest city) across 150+ countries.
- Tier 3: Regional balance quotas across all 7 regions (亚洲/欧洲/北美/非洲/
  南美/中东/大洋洲) filled by GeoNames population descending under per-country
  caps, keeping only cities with verified Chinese names.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
import unicodedata
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import http_utils

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "cities.json"

GEONAMES_CITIES_URL = "https://download.geonames.org/export/dump/cities15000.zip"
GEONAMES_COUNTRY_INFO_URL = "https://download.geonames.org/export/dump/countryInfo.txt"
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"

BUILDER_USER_AGENT = (
    "GlobalCitiesAtlasBuilder/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "geonames-wikidata-city-pool)"
)

TARGET_CITY_COUNT = 500
MIN_SAME_COUNTRY_KM = 45.0
MIN_CROSS_BORDER_KM = 25.0
MIN_CAPITAL_COUNTRY_POP = 150_000
ALLOWED_FEATURE_CODES = frozenset({"PPLC", "PPLA", "PPLA2", "PPLA3", "PPLA4", "PPL"})

# Regional target quotas summing strictly to 500 cities
REGION_QUOTAS: dict[str, int] = {
    "亚洲": 135,
    "欧洲": 95,
    "北美": 85,
    "非洲": 70,
    "南美": 50,
    "中东": 40,
    "大洋洲": 25,
}

CONTINENT_ZH: dict[str, str] = {
    "AS": "亚洲",
    "EU": "欧洲",
    "NA": "北美洲",
    "SA": "南美洲",
    "AF": "非洲",
    "OC": "大洋洲",
}

MIDDLE_EAST_ISO2 = frozenset(
    {"AE", "BH", "CY", "IL", "IQ", "IR", "JO", "KW", "LB", "OM", "PS", "QA", "SA", "SY", "YE"}
)

# Per-country caps so no single large nation overwhelms the 500-city pool
COUNTRY_CAP_OVERRIDES: dict[str, int] = {
    "CN": 26,
    "IN": 26,
    "US": 26,
    "BR": 16,
    "RU": 16,
    "ID": 14,
    "MX": 14,
    "JP": 14,
    "PK": 12,
    "NG": 12,
    "AU": 14,
    "CA": 12,
    "DE": 10,
    "FR": 10,
    "GB": 10,
    "IT": 10,
    "ES": 10,
    "TR": 10,
    "IR": 10,
    "SA": 10,
    "AR": 10,
    "CO": 8,
    "ZA": 8,
    "EG": 8,
    "VN": 8,
    "TH": 8,
    "PH": 8,
    "NZ": 6,
}
DEFAULT_COUNTRY_CAP = 6

# Curated GeoNames IDs for iconic benchmarks & climatic extremes (always preserved in Tier 1)
ANCHOR_GEONAME_IDS: tuple[int, ...] = (
    # Core prompt benchmarks
    6167865,  # Toronto (CA)
    5128581,  # New York City (US)
    1850147,  # Tokyo (JP)
    1816670,  # Beijing (CN)
    1796236,  # Shanghai (CN)
    1880252,  # Singapore (SG)
    292223,   # Dubai (AE)
    3413829,  # Reykjavik (IS)
    2013159,  # Yakutsk (RU)
    1261481,  # New Delhi (IN)
    2147714,  # Sydney (AU)
    2657896,  # Zurich (CH)
    # Arctic / subarctic / high-altitude cold & clean-air extremes
    6185377,  # Yellowknife (CA)
    3833367,  # Ushuaia (AR)
    5879400,  # Anchorage (US)
    5861897,  # Fairbanks (US)
    3133895,  # Tromso (NO)
    1497337,  # Norilsk (RU)
    524305,   # Murmansk (RU)
    3421319,  # Nuuk (GL)
    2028462,  # Ulaanbaatar (MN)
    2037013,  # Harbin (CN)
    1280737,  # Lhasa (CN)
    2128295,  # Sapporo (JP)
    # Desert / tropical heat & AQI benchmarks
    2073124,  # Darwin (AU)
    2077895,  # Alice Springs (AU)
    2063523,  # Perth (AU)
    2193733,  # Auckland (NZ)
    285787,   # Kuwait City (KW)
    108410,   # Riyadh (SA)
    290030,   # Doha (QA)
    379252,   # Khartoum (SD)
    360630,   # Cairo (EG)
    2332459,  # Lagos (NG)
    184745,   # Nairobi (KE)
    3369157,  # Cape Town (ZA)
    993800,   # Johannesburg (ZA)
    1172451,  # Lahore (PK)
    1185241,  # Dhaka (BD)
    1819729,  # Hong Kong (HK)
    1668341,  # Taipei (TW)
    1795565,  # Shenzhen (CN)
    5308655,  # Phoenix (US)
    5856195,  # Honolulu (US)
)

# Concise everyday Chinese country names (overrides verbose diplomatic Wikidata titles)
COUNTRY_ZH_SHORT: dict[str, str] = {
    "AE": "阿联酋",
    "AF": "阿富汗",
    "AL": "阿尔巴尼亚",
    "AM": "亚美尼亚",
    "AO": "安哥拉",
    "AR": "阿根廷",
    "AT": "奥地利",
    "AU": "澳大利亚",
    "AZ": "阿塞拜疆",
    "BA": "波黑",
    "BB": "巴巴多斯",
    "BD": "孟加拉国",
    "BE": "比利时",
    "BF": "布基纳法索",
    "BG": "保加利亚",
    "BH": "巴林",
    "BI": "布隆迪",
    "BJ": "贝宁",
    "BN": "文莱",
    "BO": "玻利维亚",
    "BR": "巴西",
    "BS": "巴哈马",
    "BT": "不丹",
    "BW": "博茨瓦纳",
    "BY": "白俄罗斯",
    "BZ": "伯利兹",
    "CA": "加拿大",
    "CD": "刚果(金)",
    "CF": "中非",
    "CG": "刚果(布)",
    "CH": "瑞士",
    "CI": "科特迪瓦",
    "CL": "智利",
    "CM": "喀麦隆",
    "CN": "中国",
    "CO": "哥伦比亚",
    "CR": "哥斯达黎加",
    "CU": "古巴",
    "CV": "佛得角",
    "CY": "塞浦路斯",
    "CZ": "捷克",
    "DE": "德国",
    "DJ": "吉布提",
    "DK": "丹麦",
    "DO": "多米尼加",
    "DZ": "阿尔及利亚",
    "EC": "厄瓜多尔",
    "EE": "爱沙尼亚",
    "EG": "埃及",
    "ER": "厄立特里亚",
    "ES": "西班牙",
    "ET": "埃塞俄比亚",
    "FI": "芬兰",
    "FJ": "斐济",
    "FR": "法国",
    "GA": "加蓬",
    "GB": "英国",
    "GE": "格鲁吉亚",
    "GH": "加纳",
    "GL": "格陵兰",
    "GM": "冈比亚",
    "GN": "几内亚",
    "GQ": "赤道几内亚",
    "GR": "希腊",
    "GT": "危地马拉",
    "GU": "关岛",
    "GW": "几内亚比绍",
    "GY": "圭亚那",
    "HK": "中国香港",
    "HN": "洪都拉斯",
    "HR": "克罗地亚",
    "HT": "海地",
    "HU": "匈牙利",
    "ID": "印度尼西亚",
    "IE": "爱尔兰",
    "IL": "以色列",
    "IN": "印度",
    "IQ": "伊拉克",
    "IR": "伊朗",
    "IS": "冰岛",
    "IT": "意大利",
    "JM": "牙买加",
    "JO": "约旦",
    "JP": "日本",
    "KE": "肯尼亚",
    "KG": "吉尔吉斯斯坦",
    "KH": "柬埔寨",
    "KM": "科摩罗",
    "KP": "朝鲜",
    "KR": "韩国",
    "KW": "科威特",
    "KZ": "哈萨克斯坦",
    "LA": "老挝",
    "LB": "黎巴嫩",
    "LC": "圣卢西亚",
    "LK": "斯里兰卡",
    "LR": "利比里亚",
    "LS": "莱索托",
    "LT": "立陶宛",
    "LU": "卢森堡",
    "LV": "拉脱维亚",
    "LY": "利比亚",
    "MA": "摩洛哥",
    "MD": "摩尔多瓦",
    "ME": "黑山",
    "MG": "马达加斯加",
    "MK": "北马其顿",
    "ML": "马里",
    "MM": "缅甸",
    "MN": "蒙古",
    "MO": "中国澳门",
    "MR": "毛里塔尼亚",
    "MT": "马耳他",
    "MU": "毛里求斯",
    "MV": "马尔代夫",
    "MW": "马拉维",
    "MX": "墨西哥",
    "MY": "马来西亚",
    "MZ": "莫桑比克",
    "NA": "纳米比亚",
    "NC": "新喀里多尼亚",
    "NE": "尼日尔",
    "NG": "尼日利亚",
    "NI": "尼加拉瓜",
    "NL": "荷兰",
    "NO": "挪威",
    "NP": "尼泊尔",
    "NZ": "新西兰",
    "OM": "阿曼",
    "PA": "巴拿马",
    "PE": "秘鲁",
    "PF": "法属波利尼西亚",
    "PG": "巴布亚新几内亚",
    "PH": "菲律宾",
    "PK": "巴基斯坦",
    "PL": "波兰",
    "PR": "波多黎各",
    "PS": "巴勒斯坦",
    "PT": "葡萄牙",
    "PY": "巴拉圭",
    "QA": "卡塔尔",
    "RE": "留尼汪",
    "RO": "罗马尼亚",
    "RS": "塞尔维亚",
    "RU": "俄罗斯",
    "RW": "卢旺达",
    "SA": "沙特阿拉伯",
    "SB": "所罗门群岛",
    "SD": "苏丹",
    "SE": "瑞典",
    "SG": "新加坡",
    "SI": "斯洛文尼亚",
    "SK": "斯洛伐克",
    "SL": "塞拉利昂",
    "SN": "塞内加尔",
    "SO": "索马里",
    "SR": "苏里南",
    "SS": "南苏丹",
    "ST": "圣多美和普林西比",
    "SV": "萨尔瓦多",
    "SY": "叙利亚",
    "SZ": "斯威士兰",
    "TD": "乍得",
    "TG": "多哥",
    "TH": "泰国",
    "TJ": "塔吉克斯坦",
    "TL": "东帝汶",
    "TM": "土库曼斯坦",
    "TN": "突尼斯",
    "TR": "土耳其",
    "TT": "特立尼达和多巴哥",
    "TW": "中国台湾",
    "TZ": "坦桑尼亚",
    "UA": "乌克兰",
    "UG": "乌干达",
    "US": "美国",
    "UY": "乌拉圭",
    "UZ": "乌兹别克斯坦",
    "VE": "委内瑞拉",
    "VN": "越南",
    "VU": "瓦努阿图",
    "WS": "萨摩亚",
    "XK": "科索沃",
    "YE": "也门",
    "ZA": "南非",
    "ZM": "赞比亚",
    "ZW": "津巴布韦",
}

# Explicit Simplified Chinese overrides for iconic cities where Wikidata/GeoNames has regional variants
CITY_ZH_OVERRIDES: dict[int, str] = {
    5128581: "纽约",
    1850147: "东京",
    1816670: "北京",
    1796236: "上海",
    1814906: "重庆",
    1880252: "新加坡",
    292223: "迪拜",
    3413829: "雷克雅未克",
    2013159: "雅库茨克",
    1261481: "新德里",
    2147714: "悉尼",
    2657896: "苏黎世",
    6167865: "多伦多",
    6185377: "耶洛奈夫",
    3833367: "乌斯怀亚",
    2028462: "乌兰巴托",
    1819729: "香港",
    1668341: "台北",
    1795565: "深圳",
    1566083: "胡志明市",
    3530597: "墨西哥城",
    285787: "科威特城",
    5391959: "旧金山",
    5368361: "洛杉矶",
    5308655: "凤凰城",
    5856195: "檀香山",
    4140963: "华盛顿",
    6077243: "蒙特利尔",
    6173331: "温哥华",
    2073124: "达尔文",
    2077895: "爱丽丝泉",
    2193733: "奥克兰",
    2886242: "科隆",
    3117735: "马德里",
    2510911: "塞维利亚",
    3451190: "里约热内卢",
    3598132: "危地马拉城",
    1862415: "广岛",
    3492914: "圣地亚哥",
    3550598: "拉斯图纳斯",
    3904906: "圣克鲁斯",
}

_TRAD_TO_SIMP_TABLE = str.maketrans(
    {
        "広": "广",
        "廣": "广",
        "島": "岛",
        "馬": "马",
        "約": "约",
        "熱": "热",
        "內": "内",
        "盧": "卢",
        "國": "国",
        "灣": "湾",
        "漢": "汉",
        "慶": "庆",
        "蘇": "苏",
        "蘭": "兰",
        "羅": "罗",
        "薩": "萨",
        "爾": "尔",
        "維": "维",
        "亞": "亚",
        "倫": "伦",
        "溫": "温",
        "華": "华",
        "萊": "莱",
        "頓": "顿",
        "達": "达",
        "瑪": "玛",
        "奧": "奥",
        "愛": "爱",
        "聖": "圣",
        "圖": "图",
        "澤": "泽",
        "邁": "迈",
        "貝": "贝",
        "東": "东",
        "臺": "台",
        "龍": "龙",
        "雲": "云",
        "開": "开",
        "關": "关",
        "門": "门",
        "長": "长",
        "車": "车",
        "賓": "宾",
        "葉": "叶",
        "魯": "鲁",
        "龐": "庞",
        "營": "营",
        "烏": "乌",
        "義": "义",
        "樂": "乐",
        "喬": "乔",
        "買": "买",
        "萬": "万",
        "麗": "丽",
        "風": "风",
        "飛": "飞",
        "寶": "宝",
        "寧": "宁",
        "嶺": "岭",
        "峽": "峡",
        "莊": "庄",
        "庫": "库",
        "張": "张",
        "強": "强",
        "陽": "阳",
        "陰": "阴",
        "陸": "陆",
        "陳": "陈",
        "韓": "韩",
        "齊": "齐",
        "麥": "麦",
        "黃": "黄",
        "邊": "边",
        "遠": "远",
        "連": "连",
        "鄭": "郑",
        "鐵": "铁",
        "銀": "银",
        "鎮": "镇",
        "鐘": "钟",
        "港": "港",
    }
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_PAREN_RE = re.compile(r"\s*[（(][^）)]*[）)]\s*$")
_KEEP_SHI_NAMES = frozenset({"胡志明市", "墨西哥市", "巴拿马市", "危地马拉市", "萨尔瓦多市"})


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 coordinates."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def slugify_city(name_en: str, country_code: str, existing_ids: set[str]) -> str:
    """Create a deterministic, unique URL-safe city slug."""
    norm = unicodedata.normalize("NFKD", name_en).encode("ascii", "ignore").decode("ascii")
    base = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-") or f"city-{country_code.lower()}"
    if base not in existing_ids:
        return base
    suffixed = f"{base}-{country_code.lower()}"
    if suffixed not in existing_ids:
        return suffixed
    idx = 2
    while f"{suffixed}-{idx}" in existing_ids:
        idx += 1
    return f"{suffixed}-{idx}"


def clean_chinese_city_name(raw: str, *, country_code: str = "") -> str:
    """Normalize a Wikidata/GeoNames Chinese city name for concise Short card display."""
    text = re.sub(r"\s+", " ", (raw or "")).strip()
    if not text:
        return ""
    text = _PAREN_RE.sub("", text).strip().translate(_TRAD_TO_SIMP_TABLE)
    # Strip trailing generic administrative suffixes
    for suffix in ("特别市", "广域市", "自治区", "直辖市", "主城区"):
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[: -len(suffix)]
    if text == "东京都":
        text = "东京"
    elif text == "纽约市":
        text = "纽约"
    elif text.endswith("市") and len(text) >= 3 and text not in _KEEP_SHI_NAMES:
        if country_code in {"CN", "JP", "KR", "TW", "US", "GB", "FR", "DE", "CA", "AU"} or len(text) >= 4:
            text = text[:-1]
    return text.strip()


def is_clean_chinese_label(text: str) -> bool:
    """Return True if label is readable Chinese without Japanese kana or Latin-only strings."""
    if not text or not _CJK_RE.search(text):
        return False
    if _KANA_RE.search(text):
        return False
    # Reject labels that are mostly ASCII
    cjk_chars = len(_CJK_RE.findall(text))
    if cjk_chars < 2:
        return False
    return True


def classify_continent_and_region(
    country_code: str,
    geo_continent: str,
    longitude: float,
) -> tuple[str, str]:
    """Map GeoNames country/continent + longitude onto canonical (continent, region) Chinese labels."""
    cc = country_code.upper()
    if cc == "RU":
        if longitude >= 60.0:
            return "亚洲", "亚洲"
        return "欧洲", "欧洲"
    if cc == "TR":
        if longitude < 29.5:
            return "欧洲", "欧洲"
        return "亚洲", "中东"
    if cc in MIDDLE_EAST_ISO2:
        return "亚洲", "中东"

    cont_zh = CONTINENT_ZH.get(geo_continent.upper(), "亚洲")
    region_map = {
        "亚洲": "亚洲",
        "欧洲": "欧洲",
        "北美洲": "北美",
        "南美洲": "南美",
        "非洲": "非洲",
        "大洋洲": "大洋洲",
    }
    return cont_zh, region_map[cont_zh]


def parse_country_info(text: str) -> dict[str, dict[str, Any]]:
    """Parse GeoNames ``countryInfo.txt`` into ISO-2 country metadata."""
    countries: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 9:
            continue
        iso2 = cols[0].strip().upper()
        if not iso2:
            continue
        try:
            pop = int(cols[7].strip() or 0)
        except ValueError:
            pop = 0
        countries[iso2] = {
            "country_code": iso2,
            "country_en": cols[4].strip(),
            "capital": cols[5].strip(),
            "population": pop,
            "geo_continent": cols[8].strip().upper(),
        }
    return countries


def parse_cities15000(
    tsv_text: str,
    countries: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Parse GeoNames ``cities15000.txt`` into normalized candidate city records."""
    records: list[dict[str, Any]] = []
    anchor_set = set(ANCHOR_GEONAME_IDS)

    for line in tsv_text.splitlines():
        if not line:
            continue
        cols = line.split("\t")
        if len(cols) < 15:
            continue
        try:
            geoname_id = int(cols[0])
            lat = float(cols[4])
            lon = float(cols[5])
            pop = int(cols[14] or 0)
        except ValueError:
            continue

        feature_class = cols[6].strip()
        feature_code = cols[7].strip()
        cc = cols[8].strip().upper()
        if feature_class != "P":
            continue
        if feature_code not in ALLOWED_FEATURE_CODES and geoname_id not in anchor_set:
            continue
        if cc not in countries:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if pop <= 0 and geoname_id not in anchor_set:
            continue

        country = countries[cc]
        continent, region = classify_continent_and_region(cc, country["geo_continent"], lon)
        name_en = (cols[2].strip() or cols[1].strip())
        alts = [a.strip() for a in cols[3].split(",") if a.strip()]

        records.append(
            {
                "geoname_id": geoname_id,
                "name_en": name_en,
                "name_utf8": cols[1].strip(),
                "alternatenames": alts,
                "latitude": round(lat, 4),
                "longitude": round(lon, 4),
                "feature_code": feature_code,
                "country_code": cc,
                "country_en": country["country_en"],
                "country_pop": country["population"],
                "continent": continent,
                "region": region,
                "population": pop,
            }
        )

    return records


def fetch_wikidata_zh_labels(
    geoname_ids: list[int],
    *,
    batch_size: int = 120,
    timeout: float = 35.0,
    sleep_seconds: float = 0.6,
    fetcher: Callable[..., Any] = http_utils.get_json,
) -> dict[int, str]:
    """Query Wikidata SPARQL (``wdt:P1566``) for Simplified Chinese city names."""
    labels: dict[int, str] = {}
    unique_ids = list(dict.fromkeys(geoname_ids))

    for start in range(0, len(unique_ids), batch_size):
        chunk = unique_ids[start : start + batch_size]
        values = " ".join(f'"{gid}"' for gid in chunk)
        query = (
            "SELECT ?gnid ?zhcn ?zhhans ?zh WHERE {\n"
            f"  VALUES ?gnid {{ {values} }}\n"
            "  ?item wdt:P1566 ?gnid .\n"
            '  OPTIONAL { ?item rdfs:label ?zhcn . FILTER(LANG(?zhcn) = "zh-cn") }\n'
            '  OPTIONAL { ?item rdfs:label ?zhhans . FILTER(LANG(?zhhans) = "zh-hans") }\n'
            '  OPTIONAL { ?item rdfs:label ?zh . FILTER(LANG(?zh) = "zh") }\n'
            "}"
        )
        data = fetcher(
            WIKIDATA_SPARQL_URL,
            params={"query": query, "format": "json"},
            timeout=timeout,
            user_agent=BUILDER_USER_AGENT,
        )
        bindings = (data.get("results") or {}).get("bindings") or []
        for row in bindings:
            raw_gid = (row.get("gnid") or {}).get("value")
            if not raw_gid:
                continue
            try:
                gid = int(raw_gid)
            except ValueError:
                continue
            chosen = (
                (row.get("zhcn") or {}).get("value")
                or (row.get("zhhans") or {}).get("value")
                or (row.get("zh") or {}).get("value")
                or ""
            ).strip()
            if chosen and (gid not in labels or row.get("zhcn")):
                labels[gid] = chosen
        if start + batch_size < len(unique_ids) and sleep_seconds > 0:
            time.sleep(sleep_seconds)

    return labels


def fallback_chinese_from_alternates(alternatenames: list[str], country_code: str) -> str:
    """Extract a clean Chinese name from GeoNames alternatenames when Wikidata has none."""
    cands = [
        clean_chinese_city_name(alt, country_code=country_code)
        for alt in alternatenames
        if is_clean_chinese_label(alt)
    ]
    cands = [c for c in cands if is_clean_chinese_label(c)]
    if not cands:
        return ""
    # Prefer shorter standard names (2-5 CJK chars)
    cands.sort(key=lambda s: (abs(len(s) - 3), len(s), s))
    return cands[0]


def _is_too_close(
    cand: dict[str, Any],
    selected: list[dict[str, Any]],
    *,
    min_same_country_km: float = MIN_SAME_COUNTRY_KM,
    min_cross_border_km: float = MIN_CROSS_BORDER_KM,
) -> bool:
    lat1, lon1, cc1 = cand["latitude"], cand["longitude"], cand["country_code"]
    for existing in selected:
        dist = haversine_km(lat1, lon1, existing["latitude"], existing["longitude"])
        threshold = min_same_country_km if cc1 == existing["country_code"] else min_cross_border_km
        if dist < threshold:
            return True
    return False


def select_global_cities(
    candidates: list[dict[str, Any]],
    zh_labels: dict[int, str],
    *,
    target_count: int = TARGET_CITY_COUNT,
    region_quotas: dict[str, int] | None = None,
    min_same_country_km: float = MIN_SAME_COUNTRY_KM,
) -> list[dict[str, Any]]:
    """Deterministically select ``target_count`` spatially balanced global cities with Chinese names."""
    quotas = dict(region_quotas or REGION_QUOTAS)
    if sum(quotas.values()) != target_count:
        raise ValueError(
            f"REGION_QUOTAS sum ({sum(quotas.values())}) must equal target_count ({target_count})"
        )

    by_gid = {c["geoname_id"]: c for c in candidates}

    # Resolve verified Chinese city & country names up front
    enriched: list[dict[str, Any]] = []
    for c in candidates:
        gid = c["geoname_id"]
        cc = c["country_code"]
        country_zh = COUNTRY_ZH_SHORT.get(cc, "")
        if not country_zh:
            continue
        raw_zh = CITY_ZH_OVERRIDES.get(gid) or zh_labels.get(gid) or ""
        name_zh = clean_chinese_city_name(raw_zh, country_code=cc)
        if not is_clean_chinese_label(name_zh):
            name_zh = fallback_chinese_from_alternates(c.get("alternatenames") or [], cc)
        if not is_clean_chinese_label(name_zh):
            continue
        enriched.append({**c, "name_zh": name_zh, "country_zh": country_zh})

    enriched_by_gid = {c["geoname_id"]: c for c in enriched}

    selected: list[dict[str, Any]] = []
    selected_gids: set[int] = set()
    region_counts: dict[str, int] = {r: 0 for r in quotas}
    country_counts: dict[str, int] = {}

    def _cap_for(cc: str) -> int:
        return COUNTRY_CAP_OVERRIDES.get(cc, DEFAULT_COUNTRY_CAP)

    def _try_add(
        city: dict[str, Any],
        *,
        enforce_distance: bool = True,
        enforce_country_cap: bool = True,
        enforce_region_quota: bool = True,
    ) -> bool:
        gid = city["geoname_id"]
        if gid in selected_gids:
            return False
        region = city["region"]
        cc = city["country_code"]
        if enforce_region_quota and region_counts.get(region, 0) >= quotas.get(region, 0):
            return False
        if enforce_country_cap and country_counts.get(cc, 0) >= _cap_for(cc):
            return False
        if enforce_distance and _is_too_close(
            city, selected, min_same_country_km=min_same_country_km
        ):
            return False
        selected.append(city)
        selected_gids.add(gid)
        region_counts[region] = region_counts.get(region, 0) + 1
        country_counts[cc] = country_counts.get(cc, 0) + 1
        return True

    # Tier 1: Mandatory benchmark & extreme-climate anchors
    for gid in ANCHOR_GEONAME_IDS:
        anchor = enriched_by_gid.get(gid)
        if anchor is None and gid in by_gid:
            raise RuntimeError(f"Benchmark GeoNames ID {gid} missing Chinese label")
        if anchor is not None:
            _try_add(
                anchor,
                enforce_distance=False,
                enforce_country_cap=False,
                enforce_region_quota=False,
            )

    # Tier 2: One national capital (PPLC, fallback largest city) per country (pop >= 150k)
    by_country: dict[str, list[dict[str, Any]]] = {}
    for city in enriched:
        by_country.setdefault(city["country_code"], []).append(city)

    capital_candidates: list[dict[str, Any]] = []
    for cc, clist in by_country.items():
        if clist[0]["country_pop"] < MIN_CAPITAL_COUNTRY_POP and cc not in {"IS", "GL"}:
            continue
        pplcs = [c for c in clist if c["feature_code"] == "PPLC"]
        best = max(pplcs or clist, key=lambda c: (c["population"], -c["geoname_id"]))
        capital_candidates.append(best)

    capital_candidates.sort(key=lambda c: (-c["country_pop"], -c["population"], c["geoname_id"]))
    for cap in capital_candidates:
        if len(selected) >= target_count:
            break
        if country_counts.get(cap["country_code"], 0) >= 1:
            continue
        _try_add(cap, enforce_distance=True, enforce_country_cap=True, enforce_region_quota=True)

    # Tier 3: Fill each region to its exact quota by population descending
    by_pop = sorted(
        enriched,
        key=lambda c: (-c["population"], 0 if c["feature_code"] in {"PPLC", "PPLA"} else 1, c["geoname_id"]),
    )

    for city in by_pop:
        if len(selected) >= target_count:
            break
        _try_add(city, enforce_distance=True, enforce_country_cap=True, enforce_region_quota=True)

    # Relax country cap slightly inside under-filled regions (e.g. Oceania has AU/NZ/PG/FJ)
    if len(selected) < target_count:
        for city in by_pop:
            if len(selected) >= target_count:
                break
            _try_add(city, enforce_distance=True, enforce_country_cap=False, enforce_region_quota=True)

    # Final global backfill by population if any tiny region still fell short
    if len(selected) < target_count:
        for city in by_pop:
            if len(selected) >= target_count:
                break
            _try_add(city, enforce_distance=True, enforce_country_cap=False, enforce_region_quota=False)

    if len(selected) != target_count:
        raise RuntimeError(
            f"Could only select {len(selected)} cities (expected {target_count})"
        )

    # Sort cleanly by region order then population descending and assign deterministic slugs
    region_order = {r: idx for idx, r in enumerate(quotas.keys())}
    selected.sort(key=lambda c: (region_order.get(c["region"], 99), -c["population"], c["geoname_id"]))

    existing_ids: set[str] = set()
    output_cities: list[dict[str, Any]] = []
    for c in selected:
        slug = slugify_city(c["name_en"], c["country_code"], existing_ids)
        existing_ids.add(slug)
        output_cities.append(
            {
                "id": slug,
                "geoname_id": c["geoname_id"],
                "name_zh": c["name_zh"],
                "name_en": c["name_en"],
                "country_code": c["country_code"],
                "country_zh": c["country_zh"],
                "country_en": c["country_en"],
                "continent": c["continent"],
                "region": c["region"],
                "latitude": c["latitude"],
                "longitude": c["longitude"],
                "population": c["population"],
            }
        )
    return output_cities


def prefilter_for_wikidata(
    candidates: list[dict[str, Any]],
    *,
    per_region_limit: int = 260,
) -> list[int]:
    """Choose a generous candidate superset of GeoNames IDs for batch Wikidata zh-CN lookup."""
    chosen: list[int] = list(ANCHOR_GEONAME_IDS)
    seen = set(chosen)

    # Include top capital / largest city per country
    by_country: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        if c["country_code"] in COUNTRY_ZH_SHORT:
            by_country.setdefault(c["country_code"], []).append(c)

    for clist in by_country.values():
        pplcs = [c for c in clist if c["feature_code"] == "PPLC"]
        best = max(pplcs or clist, key=lambda c: c["population"])
        if best["geoname_id"] not in seen:
            chosen.append(best["geoname_id"])
            seen.add(best["geoname_id"])

    # Include top per_region_limit cities per region by population
    by_region: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        if c["country_code"] in COUNTRY_ZH_SHORT:
            by_region.setdefault(c["region"], []).append(c)

    for clist in by_region.values():
        clist.sort(key=lambda c: (-c["population"], c["geoname_id"]))
        for c in clist[:per_region_limit]:
            if c["geoname_id"] not in seen:
                chosen.append(c["geoname_id"])
                seen.add(c["geoname_id"])

    return chosen


def build_cities_dataset(
    *,
    cities_zip_path: Path | None = None,
    country_info_path: Path | None = None,
    target_count: int = TARGET_CITY_COUNT,
    skip_wikidata: bool = False,
) -> dict[str, Any]:
    """Download/load GeoNames dumps + Wikidata labels and build the 500-city JSON document."""
    if country_info_path is not None:
        country_text = country_info_path.read_text(encoding="utf-8")
    else:
        country_text = http_utils.get_text(
            GEONAMES_COUNTRY_INFO_URL,
            timeout=30.0,
            user_agent=BUILDER_USER_AGENT,
        )

    if cities_zip_path is not None:
        zip_bytes = cities_zip_path.read_bytes()
    else:
        zip_bytes = http_utils.get(
            GEONAMES_CITIES_URL,
            timeout=60.0,
            user_agent=BUILDER_USER_AGENT,
        ).content

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        tsv_text = zf.read("cities15000.txt").decode("utf-8")

    countries = parse_country_info(country_text)
    candidates = parse_cities15000(tsv_text, countries)

    if skip_wikidata:
        zh_labels: dict[int, str] = {}
    else:
        lookup_ids = prefilter_for_wikidata(candidates)
        zh_labels = fetch_wikidata_zh_labels(lookup_ids)

    cities = select_global_cities(candidates, zh_labels, target_count=target_count)
    region_summary: dict[str, int] = {}
    for city in cities:
        region_summary[city["region"]] = region_summary.get(city["region"], 0) + 1

    return {
        "version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "GeoNames cities15000 (CC BY 4.0) + Wikidata zh-CN labels (CC0)",
        "total_cities": len(cities),
        "distinct_countries": len({c["country_code"] for c in cities}),
        "region_counts": region_summary,
        "cities": cities,
    }


ACTIVE_QUOTAS = {"亚洲": 35, "欧洲": 28, "北美": 24, "南美": 18, "非洲": 23, "中东": 17, "大洋洲": 15}
# Active (160-city) anchors use GeoNames IDs, not translated names.
# Grouped by Asia, Europe, North America, South America, Africa/Middle East and Oceania.
ACTIVE_ANCHOR_IDS = frozenset({
    1796236, 1816670, 1809858, 1668341, 1819729, 1815286, 2037013, 1850147, 1880252, 1261481, 1172451, 2013159, 2028462, 1835848, 1609350,
    2643743, 2988507, 3169070, 3117735, 3413829, 2657896, 3143244, 658225, 524901,
    6167865, 6173331, 5128581, 5368361, 4887398, 5308655, 6185377, 5861897, 6077243, 3530597,
    3451190, 3833367, 3663517, 3936456, 3435910, 3448439, 3688689,
    360630, 3369157, 379252, 184745, 2332459, 993800, 292223, 290030, 108410,
    2147714, 2158177, 2193733, 2073124, 2063523, 2077895, 2179537,
})


def active_pool(source):
    """Keep key cities, then alternate countries in source population order."""
    selected = []
    for region, quota in ACTIVE_QUOTAS.items():
        pool = [c for c in source["cities"] if c["region"] == region]
        chosen = [c for c in pool if c["geoname_id"] in ACTIVE_ANCHOR_IDS]
        remaining = [c for c in pool if c not in chosen]
        while len(chosen) < quota:
            counts = [c["country_code"] for c in chosen]
            city = min(remaining, key=lambda c: counts.count(c["country_code"]))
            remaining.remove(city)
            chosen.append(city)
        selected.extend(chosen)
    return {**source, "cities": selected, "region_counts": ACTIVE_QUOTAS,
            "total_cities": len(selected),
            "distinct_countries": len({c["country_code"] for c in selected})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build 160 active cities and 500 source cities from GeoNames + Wikidata."
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Destination path for cities.json.",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=TARGET_CITY_COUNT,
        help="Target number of cities (default: 500).",
    )
    parser.add_argument(
        "--cities-zip",
        default=None,
        help="Optional local path to GeoNames cities15000.zip.",
    )
    parser.add_argument(
        "--country-info",
        default=None,
        help="Optional local path to GeoNames countryInfo.txt.",
    )
    parser.add_argument(
        "--skip-wikidata",
        action="store_true",
        help="Skip Wikidata SPARQL lookup and rely solely on GeoNames alternatenames.",
    )
    args = parser.parse_args(argv)

    dataset = build_cities_dataset(
        cities_zip_path=Path(args.cities_zip) if args.cities_zip else None,
        country_info_path=Path(args.country_info) if args.country_info else None,
        target_count=args.count,
        skip_wikidata=args.skip_wikidata,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.count == TARGET_CITY_COUNT:
        out_path.with_name("cities-source.json").write_text(
            json.dumps(dataset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        dataset = active_pool(dataset)
    out_path.write_text(
        json.dumps(dataset, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "output": str(out_path),
                "total_cities": dataset["total_cities"],
                "distinct_countries": dataset["distinct_countries"],
                "region_counts": dataset["region_counts"],
                "source": dataset["source"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
