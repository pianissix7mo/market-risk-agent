"""Fetch, filter, rank, and normalize daily Polymarket politics/macro/tech odds.

Single source of truth for the tech-pol-odds channel ("科技政经吐槽局"):
- Pulls active events ordered by 24h volume from Polymarket Gamma API (public, no key).
- Safely secondary-parses JSON-encoded ``outcomes`` and ``outcomePrices`` strings.
- Filters out sports betting, entertainment/pop-culture, social/tweet count, and pure
  crypto price-gambling markets; retains only macro/Fed, tariffs/trade, geopolitics,
  and AI/tech-giant events.
- Ranks by combined 24h volume and 24h probability shift to pick Top 5 (minimum 4).
- Produces clean Chinese short titles via deterministic rule-based mapping (with
  optional OpenAI-compatible LLM polish when an API key env var is present).
- Enforces fail-closed quality gates before writing ``output/latest_data.json``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import gemini_copy, history_store, http_utils
from shared.probability_labels import format_probability_pct

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")

POLYMARKET_EVENTS_URL = "https://gamma-api.polymarket.com/events"
POLYMARKET_QUERY_PARAMS: dict[str, Any] = {
    "active": "true",
    "closed": "false",
    "order": "volume24hr",
    "ascending": "false",
    "limit": 100,
}

MIN_VALID_EVENTS = 4
TOP_N = 5
MAX_TITLE_WEIGHT = 18.0

# ---------------------------------------------------------------------------
# Domain taxonomy: strict exclusions ALWAYS override inclusions.
# ---------------------------------------------------------------------------

EXCLUDED_TAGS: frozenset[str] = frozenset(
    {
        # Sports & betting
        "sports",
        "games",
        "nba",
        "nfl",
        "nhl",
        "mlb",
        "ufc",
        "mma",
        "soccer",
        "football",
        "basketball",
        "baseball",
        "hockey",
        "tennis",
        "cricket",
        "esports",
        "cfb",
        "cbb",
        "ncaa",
        "ncaa-basketball",
        "college-football",
        "college-basketball",
        "super-bowl",
        "nba-finals",
        "nba-tip-off",
        "nfl-gameday",
        "nfl-team-futures",
        "stanley-cup",
        "world-series",
        "atp",
        "wta",
        "ao",
        "wimbledon",
        "f1",
        "formula-1",
        "golf",
        "pga",
        "boxing",
        "olympics",
        "premier-league",
        "champions-league",
        "world-cup",
        "la-liga",
        "serie-a",
        "bundesliga",
        "ligue-1",
        "mls",
        "wnba",
        "rugby",
        "dota",
        "dota-2",
        "csgo",
        "cs2",
        "lol",
        "league-of-legends",
        "valorant",
        # Entertainment, pop culture, social media count gambling
        "pop-culture",
        "entertainment",
        "movies",
        "music",
        "celebrities",
        "tv",
        "awards",
        "oscars",
        "grammys",
        "emmys",
        "reality-tv",
        "box-office",
        "tweets-markets",
        "elon-tweets",
        "social-media",
        "streaming",
        "youtube",
        "culture",
        # Pure short-term crypto price gambling & weather
        "crypto-prices",
        "hit-price",
        "multi-strikes",
        "crypto-culture",
        "memecoins",
        "nft",
        "weather",
        "temperature",
    }
)

EXCLUDED_SLUG_PREFIXES: tuple[str, ...] = (
    "nba-",
    "nfl-",
    "nhl-",
    "mlb-",
    "ufc-",
    "mma-",
    "cfb-",
    "cbb-",
    "ncaa-",
    "atp-",
    "wta-",
    "epl-",
    "ucl-",
    "mls-",
    "f1-",
    "pga-",
    "wnba-",
    "soccer-",
    "tennis-",
    "cricket-",
    "esports-",
    "lol-",
    "cs2-",
    "dota-",
    "val-",
    "boxing-",
    "pro-football-",
    "elon-musk-of-tweets",
    "what-price-will-bitcoin",
    "what-price-will-ethereum",
    "what-price-will-solana",
    "what-price-will-xrp",
    "what-price-will-hyperliquid",
    "bitcoin-above-",
    "ethereum-above-",
    "solana-above-",
)

EXCLUDED_TEXT_RE = re.compile(
    r"(?i)"
    r"(?:\bvs\.?\b"
    r"|\b(nba|nfl|nhl|mlb|ufc|mma|wnba|ncaa|cfb|cbb|atp|wta|pga|lpga|nascar|fifa|uefa|epl|mls|"
    r"esports|dota|valorant|cs2|csgo|ipl|kbo|npb|rugby|cricket|tennis|soccer|hockey|baseball|"
    r"basketball|football|golf|boxing|badminton|volleyball)\b"
    r"|\b(super\s*bowl|world\s*series|stanley\s*cup|nba\s*finals|march\s*madness|grand\s*slam|"
    r"australian\s*open|french\s*open|us\s*open|wimbledon|champions\s*league|premier\s*league|"
    r"world\s*cup|playoffs|heisman|ballon\s*d'?or|cy\s*young|pro\s*football|mens?\s*singles|"
    r"womens?\s*singles|heavyweight|welterweight|lightweight)\b"
    r"|\b(tweets?|#\s*tweets|truth\s*social\s*posts?|box\s*office|highest\s*grossing|"
    r"oscars?|academy\s*awards?|grammys?|emmys?|golden\s*globes?|billboard|spotify|album|"
    r"movie|film|netflix|reality\s*tv|eurovision|american\s*idol|love\s*island|survivor|"
    r"big\s*brother|miss\s*universe|celebrity|taylor\s*swift|beyonce|kardashian|mrbeast|"
    r"gta\s*(?:vi|6))\b"
    r"|\b(what\s+price\s+will\s+(?:bitcoin|btc|ethereum|eth|solana|sol|xrp|doge|dogecoin|hyperliquid|hype)|"
    r"(?:bitcoin|btc|ethereum|eth|solana|sol)\s+(?:above|below|reach|dip|hit)\b|"
    r"satoshi\s+move|memecoin|highest\s+temperature|rainfall|snowfall)\b)"
)

CRYPTO_RE = re.compile(
    r"(?i)\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|doge|dogecoin|hyperliquid|crypto|cryptocurrency)\b"
)
POLICY_RE = re.compile(
    r"(?i)\b(regulat(?:e|ion|ions|ory)|legislation|bill|law|act|ban|bans)\b"
    r"|\bsec\b.{0,60}\b(approv\w*|reject\w*|deny|denial)\b"
    r"|\b(approval|approved|rejected)\b.{0,40}\bsec\b"
)
NOISE_RE = re.compile(
    r"(?i)\b(up or down|updown|price on|truth social posts?|elon musk posts?|"
    r"(?:how many|number of|count of) (?:x |twitter )?posts?|post count)\b"
    r"|#\s*(?:of\s+)?(?:tweets?|posts?)\b"
)

# Category taxonomy (ordered by specificity when classifying matched events)
CATEGORY_TAGS: dict[str, frozenset[str]] = {
    "AI科技": frozenset(
        {
            "tech",
            "technology",
            "ai",
            "artificial-intelligence",
            "ai-rankings",
            "openai",
            "anthropic",
            "google",
            "deepmind",
            "xai",
            "grok",
            "meta",
            "nvidia",
            "apple",
            "microsoft",
            "amazon",
            "tesla",
            "spacex",
            "tsmc",
            "semiconductors",
            "chips",
            "deepseek",
            "gpt-releases",
            "opus",
            "claude",
            "gemini",
            "llm",
            "robotics",
            "big-tech",
            "tiktok",
            "starlink",
            "science",
            "quantum",
        }
    ),
    "宏观利率": frozenset(
        {
            "fed",
            "fomc",
            "fed-rates",
            "global-rates",
            "interest-rates",
            "economy",
            "macro",
            "macro-indicators",
            "economic-policy",
            "inflation",
            "cpi",
            "gdp",
            "recession",
            "central-banks",
            "ecb",
            "boj",
            "pboc",
            "treasury",
            "debt-ceiling",
            "fiscal-policy",
            "unemployment",
            "jobs",
            "finance",
            "markets",
            "stocks",
            "wall-street",
            "business",
            "oil",
            "energy",
        }
    ),
    "关税贸易": frozenset(
        {
            "tariffs",
            "tariff",
            "trade",
            "trade-war",
            "sanctions",
            "shipping",
            "supply-chain",
            "antitrust",
            "export-controls",
        }
    ),
    "地缘政经": frozenset(
        {
            "politics",
            "geopolitics",
            "macro-geopolitics",
            "world",
            "world-affairs",
            "foreign-policy",
            "elections",
            "world-elections",
            "global-elections",
            "us-presidential-election",
            "main-election",
            "primaries",
            "2028-election",
            "congress",
            "senate",
            "supreme-court",
            "white-house",
            "trump",
            "china",
            "taiwan",
            "iran",
            "israel",
            "middle-east",
            "ukraine",
            "russia",
            "europe",
            "eu",
            "nato",
            "military",
            "military-action",
            "military-strikes",
            "diplomacy",
            "diplomacy-ceasefire",
            "ceasefire",
            "peace-deal",
            "blockade",
            "venezuela",
            "cuba",
            "france",
            "french-election",
            "french-elections",
            "uk",
            "germany",
            "japan",
            "korea",
            "india",
            "canada",
            "mexico",
        }
    ),
}

CATEGORY_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "AI科技",
        re.compile(
            r"(?i)\b(openai|anthropic|claude|gpt-?\d|chatgpt|gemini|deepmind|nvidia|tsmc|"
            r"apple|microsoft|google|meta|amazon|tesla|spacex|starlink|deepseek|xai|grok|"
            r"tiktok|semiconductor|ai\s+model|best\s+ai|artificial\s+intelligence|agi|"
            r"chip\s+ban|robotics|quantum|antitrust|ipo)\b"
        ),
    ),
    (
        "关税贸易",
        re.compile(
            r"(?i)\b(tariffs?|trade\s+war|trade\s+deal|export\s+control|sanctions?|"
            r"embargo|blockade|wto|customs\s+duty)\b"
        ),
    ),
    (
        "宏观利率",
        re.compile(
            r"(?i)\b(fed|fomc|federal\s+reserve|interest\s+rates?|rate\s+cut|rate\s+hike|"
            r"bps|basis\s+points?|inflation|cpi|pce|gdp|recession|unemployment|payroll|"
            r"treasury|yield|ecb|boj|central\s+bank|government\s+shutdown|debt\s+ceiling|"
            r"s&p\s*500|nasdaq|gold|crude\s+oil)\b"
        ),
    ),
    (
        "地缘政经",
        re.compile(
            r"(?i)\b(president|presidential|election|nominee|prime\s+minister|chancellor|"
            r"congress|senate|supreme\s+court|white\s+house|trump|biden|vance|rubio|"
            r"xi\s+jinping|putin|zelensky|macron|le\s+pen|netanyahu|khamenei|"
            r"china|taiwan|iran|israel|russia|ukraine|nato|european\s+union|ceasefire|"
            r"invade|invasion|military\s+strike|regime|diplomacy|peace\s+deal|cuba|venezuela)\b"
        ),
    ),
)

MONTH_MAP: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

COUNTRY_ZH: dict[str, str] = {
    "us": "美国",
    "u.s.": "美国",
    "u.s": "美国",
    "usa": "美国",
    "united states": "美国",
    "american": "美国",
    "china": "中国",
    "chinese": "中国",
    "taiwan": "台湾",
    "iran": "伊朗",
    "iranian": "伊朗",
    "israel": "以色列",
    "israeli": "以色列",
    "russia": "俄罗斯",
    "russian": "俄罗斯",
    "ukraine": "乌克兰",
    "ukrainian": "乌克兰",
    "france": "法国",
    "french": "法国",
    "germany": "德国",
    "german": "德国",
    "uk": "英国",
    "u.k.": "英国",
    "british": "英国",
    "britain": "英国",
    "japan": "日本",
    "japanese": "日本",
    "korea": "韩国",
    "south korea": "韩国",
    "north korea": "朝鲜",
    "india": "印度",
    "canada": "加拿大",
    "canadian": "加拿大",
    "mexico": "墨西哥",
    "mexican": "墨西哥",
    "cuba": "古巴",
    "cuban": "古巴",
    "venezuela": "委内瑞拉",
    "venezuelan": "委内瑞拉",
    "eu": "欧盟",
    "europe": "欧洲",
    "european": "欧洲",
    "nato": "北约",
    "greenland": "格陵兰",
    "gaza": "加沙",
    "lebanon": "黎巴嫩",
    "syria": "叙利亚",
    "brazil": "巴西",
    "colombia": "哥伦比亚",
    "colombian": "哥伦比亚",
    "peru": "秘鲁",
    "peruvian": "秘鲁",
    "australia": "澳大利亚",
}

BILATERAL_SHORT: dict[tuple[str, str], str] = {
    ("us", "china"): "中美",
    ("china", "us"): "中美",
    ("us", "iran"): "美伊",
    ("iran", "us"): "美伊",
    ("us", "cuba"): "美古",
    ("cuba", "us"): "美古",
    ("us", "russia"): "美俄",
    ("russia", "us"): "美俄",
    ("russia", "ukraine"): "俄乌",
    ("ukraine", "russia"): "俄乌",
    ("israel", "iran"): "以伊",
    ("iran", "israel"): "以伊",
    ("israel", "hamas"): "巴以",
    ("china", "taiwan"): "台海",
}

SHORT_PERSON_MAP: dict[str, str] = {
    "donald trump": "Trump",
    "trump": "Trump",
    "j.d. vance": "JD Vance",
    "jd vance": "JD Vance",
    "marco rubio": "Rubio",
    "ron desantis": "DeSantis",
    "gavin newsom": "Newsom",
    "jon ossoff": "Ossoff",
    "kamala harris": "Harris",
    "pete buttigieg": "Buttigieg",
    "josh shapiro": "Shapiro",
    "joe biden": "Biden",
    "elon musk": "Musk",
    "jerome powell": "Powell",
    "kevin warsh": "Warsh",
    "marine le pen": "Le Pen",
    "emmanuel macron": "Macron",
    "xi jinping": "习近平",
    "vladimir putin": "Putin",
    "volodymyr zelensky": "Zelensky",
    "benjamin netanyahu": "Netanyahu",
    "miguel diaz-canel": "古巴领导人",
    "miguel díaz-canel": "古巴领导人",
    "nicolas maduro": "Maduro",
    "nicolás maduro": "Maduro",
    "sam altman": "Altman",
    "jensen huang": "黄仁勋",
}


# ---------------------------------------------------------------------------
# Low-level parsers & formatters
# ---------------------------------------------------------------------------

def parse_json_list(raw: Any) -> list[Any]:
    """Decode Polymarket JSON-encoded string arrays (or pass through lists)."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("Empty JSON list string")
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError(f"Expected JSON list, got {type(parsed).__name__}")
        return parsed
    raise ValueError(f"Unsupported list payload type: {type(raw).__name__}")


def parse_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def format_volume_usd(volume: float) -> str:
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError(f"Volume must be positive finite number, got {volume!r}")
    if volume >= 1_000_000_000:
        return f"${volume / 1_000_000_000:.1f}B"
    if volume >= 1_000_000:
        return f"${volume / 1_000_000:.1f}M"
    if volume >= 100_000:
        return f"${volume / 1_000:.0f}K"
    if volume >= 1_000:
        return f"${volume / 1_000:.1f}K"
    return f"${volume:.0f}"


def format_delta_pct(delta_ratio: float | None) -> tuple[float, str, str]:
    """Convert Polymarket oneDayPriceChange (-1..1) to (delta_pp, label, direction)."""
    if delta_ratio is None:
        return 0.0, "0%", "flat"
    if not math.isfinite(delta_ratio) or abs(delta_ratio) > 1.0:
        raise ValueError(f"oneDayPriceChange out of valid [-1, 1] range: {delta_ratio!r}")
    pp = round(delta_ratio * 100.0, 2)
    if abs(pp) < 0.1:
        return 0.0, "0%", "flat"
    direction = "up" if pp > 0 else "down"
    if abs(pp) >= 1.0:
        rounded = int(round(pp))
        if rounded == 0:
            return 0.0, "0%", "flat"
        return round(pp, 1), f"{rounded:+d}%", direction
    return round(pp, 1), f"{pp:+.1f}%", direction


def _visual_weight(text: str) -> float:
    weight = 0.0
    for ch in text:
        if ord(ch) > 127:
            weight += 1.0
        elif ch.isspace():
            weight += 0.35
        else:
            weight += 0.58
    return weight


def truncate_title_zh(text: str, max_weight: float = MAX_TITLE_WEIGHT) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip(" ？?!。，,·-—")
    if _visual_weight(cleaned) <= max_weight:
        return cleaned
    out: list[str] = []
    acc = 0.0
    limit = max_weight - 1.0
    for ch in cleaned:
        w = 1.0 if ord(ch) > 127 else (0.35 if ch.isspace() else 0.58)
        if acc + w > limit:
            break
        out.append(ch)
        acc += w
    return "".join(out).rstrip(" ：:·-—，,") + "…"


# ---------------------------------------------------------------------------
# Domain filtering
# ---------------------------------------------------------------------------

def extract_tag_slugs(event: dict[str, Any]) -> set[str]:
    slugs: set[str] = set()
    for tag in event.get("tags") or []:
        if isinstance(tag, dict):
            for key in ("slug", "label"):
                raw = str(tag.get(key) or "").strip().lower()
                if raw:
                    slugs.add(raw)
        elif isinstance(tag, str) and tag.strip():
            slugs.add(tag.strip().lower())
    return slugs


def classify_event_domain(event: dict[str, Any]) -> tuple[bool, str | None, str]:
    """Return ``(keep, category_zh, reason)`` for a Polymarket event."""
    slug = str(event.get("slug") or "").strip().lower()
    title = str(event.get("title") or "").strip()
    tags = extract_tag_slugs(event)
    combined = f"{title} {slug.replace('-', ' ')}"

    matched_excluded_tags = sorted(tags & EXCLUDED_TAGS)
    if matched_excluded_tags:
        return False, None, f"excluded_tag:{matched_excluded_tags[0]}"

    for prefix in EXCLUDED_SLUG_PREFIXES:
        if slug.startswith(prefix):
            return False, None, f"excluded_slug_prefix:{prefix}"

    if EXCLUDED_TEXT_RE.search(combined):
        return False, None, "excluded_text_pattern"

    if NOISE_RE.search(combined):
        return False, None, "price_or_post_count"
    if CRYPTO_RE.search(combined):
        if POLICY_RE.search(combined):
            return True, "地缘政经", "crypto_policy"
        return False, None, "crypto_speculation"

    if re.search(r"\btariffs?\b|关税", " ".join([combined, *tags]), re.I):
        return True, "关税贸易", "tariff"

    # Positive domain classification (tag priority, then text regex fallback)
    for category, cat_tags in CATEGORY_TAGS.items():
        if tags & cat_tags:
            return True, category, f"tag_match:{category}"

    for category, pattern in CATEGORY_TEXT_PATTERNS:
        if pattern.search(combined):
            return True, category, f"text_match:{category}"

    return False, None, "out_of_domain"


# ---------------------------------------------------------------------------
# Market parsing & primary market selection
# ---------------------------------------------------------------------------

def parse_market_odds(market: dict[str, Any]) -> dict[str, Any]:
    """Parse a single Polymarket sub-market, including secondary JSON decoding."""
    outcomes = parse_json_list(market.get("outcomes"))
    raw_prices = parse_json_list(market.get("outcomePrices"))

    if len(outcomes) < 2 or len(outcomes) != len(raw_prices):
        raise ValueError(
            f"Mismatched outcomes/outcomePrices lengths: {len(outcomes)} vs {len(raw_prices)}"
        )

    prices: list[float] = []
    for raw_p in raw_prices:
        val = parse_finite_float(raw_p)
        if val is None or not (0.0 <= val <= 1.0):
            raise ValueError(f"Invalid outcome price: {raw_p!r}")
        prices.append(val)

    normalized_outcomes = [str(o).strip() for o in outcomes]
    yes_index: int | None = None
    for idx, label in enumerate(normalized_outcomes):
        if label.lower() == "yes":
            yes_index = idx
            break

    if yes_index is not None:
        best_idx = yes_index
        prob = prices[yes_index]
        chosen_outcome = str(market.get("groupItemTitle") or "").strip() or "Yes"
        is_binary_yes_no = True
    else:
        best_idx = max(range(len(prices)), key=lambda i: prices[i])
        prob = prices[best_idx]
        chosen_outcome = normalized_outcomes[best_idx]
        is_binary_yes_no = False

    raw_delta = market.get("oneDayPriceChange")
    if raw_delta is None or raw_delta == "":
        delta_ratio: float | None = None
    else:
        delta_ratio = parse_finite_float(raw_delta)
        if delta_ratio is None or abs(delta_ratio) > 1.0:
            raise ValueError(f"Invalid oneDayPriceChange: {raw_delta!r}")

        # The feed quotes the first outcome. Only a binary complement is inferable.
        if best_idx != 0:
            delta_ratio = -delta_ratio if len(prices) == 2 else None

    market_vol24 = parse_finite_float(market.get("volume24hr"))
    if market_vol24 is None or market_vol24 < 0:
        market_vol24 = 0.0

    raw_end = str(market.get("endDateIso") or market.get("endDate") or "").strip()
    end_date = raw_end[:10] if len(raw_end) >= 10 and raw_end[4:5] == "-" else ""

    return {
        "market_id": str(market.get("id") or ""),
        "question": str(market.get("question") or "").strip(),
        "group_item_title": str(market.get("groupItemTitle") or "").strip(),
        "outcome_label": chosen_outcome,
        "is_binary_yes_no": is_binary_yes_no,
        "probability": prob,
        "one_day_price_change": delta_ratio,
        "market_volume_24hr": market_vol24,
        "end_date": end_date,
    }


def select_primary_market(event: dict[str, Any]) -> dict[str, Any]:
    """Select the most representative active market from an event."""
    raw_markets = event.get("markets")
    if not isinstance(raw_markets, list) or not raw_markets:
        raise ValueError(f"Event {event.get('slug')!r} has no markets")

    parsed_markets: list[dict[str, Any]] = []
    parse_errors: list[str] = []
    for market in raw_markets:
        if not isinstance(market, dict):
            continue
        if market.get("active") is not True or market.get("closed") is not False:
            continue
        question = str(market.get("question") or "")
        if NOISE_RE.search(question) or EXCLUDED_TEXT_RE.search(question):
            continue
        if CRYPTO_RE.search(question) and not POLICY_RE.search(f"{event.get('title')} {question}"):
            continue
        try:
            parsed_markets.append(parse_market_odds(market))
        except (ValueError, json.JSONDecodeError) as exc:
            parse_errors.append(str(exc))

    if not parsed_markets:
        detail = parse_errors[0] if parse_errors else "no active markets with valid prices"
        raise ValueError(f"Event {event.get('slug')!r} has no valid active markets: {detail}")

    if len(parsed_markets) == 1:
        return parsed_markets[0]

    contested = [m for m in parsed_markets if 0.05 <= m["probability"] <= 0.95]
    if not contested:
        return max(parsed_markets, key=lambda m: (m["probability"], m["market_volume_24hr"]))

    max_vol = max(m["market_volume_24hr"] for m in contested)
    return max(contested, key=lambda m: (
        compute_rank_score(m["market_volume_24hr"], 100 * (m["one_day_price_change"] or 0),
                           m["probability"], max_volume=max_vol),
        m["market_volume_24hr"], m["probability"],
    ))


# ---------------------------------------------------------------------------
# Pure rule-based Chinese short title mapper (+ optional LLM polish)
# ---------------------------------------------------------------------------

def _shorten_person(name: str) -> str:
    raw = name.strip()
    key = raw.lower()
    if key in SHORT_PERSON_MAP:
        return SHORT_PERSON_MAP[key]
    parts = raw.split()
    if len(parts) >= 2 and all(re.fullmatch(r"[A-Za-zÀ-ÿ.'-]+", p) for p in parts):
        return parts[-1]
    return raw


def _country_zh(name: str) -> str:
    key = re.sub(r"\s+", " ", name.strip().lower()).rstrip(".")
    if key in COUNTRY_ZH:
        return COUNTRY_ZH[key]
    if f"{key}." in COUNTRY_ZH:
        return COUNTRY_ZH[f"{key}."]
    return name.strip()


def _format_date_zh(text: str) -> str:
    raw = text.strip()
    m = re.search(
        r"(?i)\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|"
        r"july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)"
        r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
        raw,
    )
    if m:
        month = MONTH_MAP[m.group(1).lower()]
        day = int(m.group(2))
        if month == 12 and day == 31:
            return f"{m.group(3)}年底" if m.group(3) else "12月底"
        return f"{m.group(3) + '年' if m.group(3) else ''}{month}月{day}日"
    m_month = re.search(
        r"(?i)\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|"
        r"july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)\b",
        raw,
    )
    if m_month:
        return f"{MONTH_MAP[m_month.group(1).lower()]}月"
    m_year = re.search(r"\b(20\d{2})\b", raw)
    if m_year:
        return f"{m_year.group(1)}年"
    return raw


def _format_fed_outcome_zh(outcome: str) -> str:
    lower = outcome.lower()
    m_bps = re.search(r"(\d+\+?)\s*bps?", lower)
    bps = m_bps.group(1) if m_bps else ""
    if "no change" in lower or "hold" in lower or "unchanged" in lower:
        return "按兵不动"
    if "decrease" in lower or "cut" in lower:
        return f"降息{bps}bp" if bps else "降息"
    if "increase" in lower or "hike" in lower:
        return f"加息{bps}bp" if bps else "加息"
    return outcome.strip()


def _bilateral_zh(a: str, b: str) -> str:
    ka = re.sub(r"[^a-z]", "", a.lower())
    kb = re.sub(r"[^a-z]", "", b.lower())
    if ka == "unitedstates":
        ka = "us"
    if kb == "unitedstates":
        kb = "us"
    if (ka, kb) in BILATERAL_SHORT:
        return BILATERAL_SHORT[(ka, kb)]
    return f"{_country_zh(a)}与{_country_zh(b)}"


_GAMBLING = re.compile(
    r"\b(?:bets?|betting|wagers?|wagering|gambling|gamble|odds|casino|sportsbook)\b"
    r"|博彩|赌博|赌盘|下注|押注|赔率|盘口", re.I,
)
_CONFLICT = re.compile(
    r"\b(?:wars?|armed conflicts?|conflicts?|attacks?|air[ -]?strikes?|strikes?|invade[sd]?|"
    r"invasions?|bomb(?:s|ing|ed)?|kill(?:s|ed|ing)?|assassinat(?:e|ed|ion)|missiles?|"
    r"military|violence|violent|blockades?)\b|战争|冲突|空袭|袭击|入侵|轰炸|暗杀|军事|封锁", re.I,
)


def neutral_title(title: str) -> str:
    title = _GAMBLING.sub(lambda m: "市场概率" if not m[0].isascii() else "probability", title)
    title = re.sub(r"(?i)\btrade[ -]war\b", "trade tensions", title)
    return _CONFLICT.sub(lambda m: "局势变化" if not m[0].isascii() else "tensions", title)


def build_rule_title_zh(
    event_title: str,
    outcome_label: str = "",
    *,
    is_multi_market: bool = False,
    question: str = "",
) -> str:
    """Map an English Polymarket event title into a crisp, card-safe Chinese headline."""
    option = outcome_label.strip()
    if option.casefold() in {"yes", "no"} or option.casefold() in event_title.casefold():
        option = ""
    headline = _rule_headline(event_title, option)
    # A rule may have cut the decisive condition. Recover a complete source question.
    if headline.endswith("…") or "..." in headline or headline == event_title.strip():
        if question and question.rstrip(" ?") != event_title.rstrip(" ?"):
            # The specific submarket question already includes the selected leg,
            # except for a non-binary event option absent from the question.
            headline = question
            if is_multi_market and option and set(re.findall(r"\w+", option.casefold())) <= set(
                    re.findall(r"\w+", question.casefold())):
                return _source_fallback_title(event_title, question, outcome_label)
        else:
            headline = event_title
    rendered = neutral_title(with_option(headline, headline, option))
    if question and not _preserves_conditions(rendered, question, outcome_label):
        # Only mechanically validated compact copy can substitute for the
        # selected submarket question. This also covers demo/no-key mode.
        rendered = _source_fallback_title(event_title, question, outcome_label)
    return rendered


def _rule_headline(event_title: str, outcome: str) -> str:
    title = re.sub(r"\s+", " ", (event_title or "").strip())
    title_l = title.lower()

    # 1. Fed rate decision
    m = re.search(r"(?i)\bfed(?:eral reserve)?\s+(?:rate\s+)?decision(?:\s+in\s+([a-z]+))?", title)
    if m:
        month_zh = _format_date_zh(m.group(1)) if m.group(1) else ""
        action = _format_fed_outcome_zh(outcome) if outcome else "利率决议"
        return truncate_title_zh(f"Fed {month_zh}议息 · {action}".replace("  ", " "))

    m = re.search(r"(?i)\bfed\s+(?:cut|decrease|hike|increase)\s+interest\s+rates?", title)
    if m:
        verb = "降息" if any(k in title_l for k in ("cut", "decrease")) else "加息"
        when = _format_date_zh(title)
        prefix = f"{when}" if when and when != title else ""
        return truncate_title_zh(f"Fed {prefix}{verb}".replace("  ", " "))

    # 2. Best AI model
    if re.search(r"(?i)\bbest\s+ai\s+model\b", title):
        year_m = re.search(r"\b(20\d{2})\b", title)
        year = year_m.group(1) if year_m else ""
        leader = f" · {outcome}" if outcome else ""
        return truncate_title_zh(f"{year}{'年底' if year and 'end of' in title_l else ''}最强AI模型{leader}")

    # 3. US Presidential Nominee / Winner
    m = re.search(r"(?i)^(?:(?:us|u\.s\.|united states)\s+)?(republican|democratic)\s+presidential\s+nominee\s*(20\d{2})?$", title)
    if m:
        party = "共和党" if m.group(1).lower() == "republican" else "民主党"
        year = m.group(2) or ""
        leader = f" · {_shorten_person(outcome)}" if outcome else ""
        return truncate_title_zh(f"{year}{party}提名{leader}")

    m = re.search(r"(?i)^(?:the\s+)?(?:us|u\.s\.|usa|united states|american)\s+presidential\s+election\s+winner\s*(20\d{2})?", title)
    if m:
        year = m.group(1) or ""
        leader = f" · {_shorten_person(outcome)}" if outcome else ""
        return truncate_title_zh(f"{year}美国总统大选{leader}")

    # 4. International Elections
    m = re.search(r"(?i)^([A-Za-z.\s]+?)\s+(?:presidential|general|parliamentary)?\s*election(?:\s+winner)?", title)
    if m:
        country = _country_zh(m.group(1))
        # Unrecognized country/actor: keep the event text rather than guessing.
        if country != m.group(1).strip():
            year = re.search(r"\b20\d{2}\b", title)
            leader = f" · {_shorten_person(outcome)}" if outcome else ""
            return truncate_title_zh(f"{year[0] if year else ''}{country}大选{leader}")

    # 5. Effective ceasefire continues through ...
    m = re.search(r"(?i)^([A-Za-z.\s]+?)\s*[-x×]\s*([A-Za-z.\s]+?)\s+(?:effective\s+)?ceasefire", title)
    if m:
        pair = _bilateral_zh(m.group(1), m.group(2))
        until = _format_date_zh(outcome) if outcome else ""
        suffix = f"至{until}" if until else ""
        return truncate_title_zh(f"{pair}停火维持{suffix}")

    # 6. End of blockade / sanctions / tariff
    m = re.search(r"(?i)(?:us|u\.s\.)\s+announces?\s+end\s+of\s+([a-z]+)\s+blockade", title)
    if m:
        target = _country_zh(m.group(1))
        until = _format_date_zh(outcome) if outcome else ""
        suffix = f"({until})" if until else ""
        return truncate_title_zh(f"美国放宽对{target}限制{suffix}")

    if "tariff" in title_l:
        # Only translate into a directional headline with an explicit actor.
        # In particular, "tariffs on US goods" does not mean US-imposed tariffs.
        m = re.match(
            r"(?i)^(?:will\s+(?:the\s+)?)?(us|u\.s\.|usa|united states|trump|china|canada|mexico|eu|europe)\s+"
            r"(cut|lower|drop|reduce|raise|increase|impose)(?:s|d|ed|ing)?\s+(.+?)\??$",
            title,
        )
        if m and "tariff" in m.group(3).lower():
            actor = _country_zh(m.group(1))
            if actor.casefold() == "trump":
                actor = "Trump"
            rest = m.group(3)
            target = ""
            targets = (("china", "对华"), ("eu", "对欧"), ("europe", "对欧"),
                       ("canada", "对加"), ("mexico", "对墨"), ("united states", "对美"),
                       ("us", "对美"), ("chip", "芯片"), ("semiconductor", "芯片"))
            # Match the object immediately after "tariffs on/against" or a
            # named modifier before "tariffs". Do not infer a target from a
            # country mentioned later (e.g. tariffs imposed by Canada).
            hits = {zh for key, zh in targets if re.search(
                rf"(?i)^(?:tariffs?\s+(?:on|against)\s+(?:the\s+)?{key}s?\b|{key}s?\s+tariffs?\b)", rest
            )}
            if len(hits) == 1:
                target = hits.pop()
            # Multiple named counterparties and unclear syntax are safer in
            # their original wording than as a guessed target or direction.
            if target:
                verb = "下调" if m.group(2).lower() in {"cut", "lower", "drop", "reduce"} else "提高" if m.group(2).lower() in {"raise", "increase"} else "加征"
                return truncate_title_zh(f"{actor}{verb}{target}关税")
        # Preserve the original actor, object, date and market option when the
        # grammar is ambiguous. Keep glossary translation direction-neutral.
        fallback = re.sub(r"(?i)^(?:betting\s+odds|odds|probability)\s+on\s+", "", title)
        return truncate_title_zh(re.sub(r"(?i)\btariffs?\b", "关税", fallback))

    # 7. Conflict / Invasion (neutral analytical phrasing)
    m = re.search(
        r"(?i)will\s+(?:the\s+)?(u\.s\.?|us|china|russia|israel|iran)\s+(?:invade|strike|attack)\s+([A-Za-z.\s]+?)(?:\s+(by|before|in)\s+(.+?))?\??$",
        title,
    )
    if m:
        actor_a, actor_b = m.group(1), m.group(2).strip()
        prep = (m.group(3) or "").lower()
        timing = (m.group(4) or "").strip()
        pair = _bilateral_zh(actor_a, actor_b)
        date_zh = _format_date_zh(timing) if timing else ""
        if date_zh and prep in {"before", "by"} and not date_zh.endswith("前"):
            date_zh = f"{date_zh}前"
        if pair == "台海":
            return truncate_title_zh(f"{date_zh}台海局势变化" if date_zh else "台海局势变化")
        prefix = f"{date_zh}" if date_zh and date_zh != timing else ""
        return truncate_title_zh(f"{prefix}{pair}局势变化")

    # 8. Recession / Inflation / Shutdown
    if "recession" in title_l:
        year_m = re.search(r"\b(20\d{2})\b", title)
        year = f"{year_m.group(1)}" if year_m else ""
        country = "美国" if re.search(r"(?i)\b(us|u\.s\.|united states)\b", title) else ""
        return truncate_title_zh(f"{year}{country}经济陷入衰退")

    if "government shutdown" in title_l or "us shutdown" in title_l:
        when = _format_date_zh(outcome or title)
        prefix = when if when and when != title else ""
        return truncate_title_zh(f"{prefix}美国政府停摆")

    # 9. Leadership / Regime change / Custody
    m = re.search(r"(?i)^([A-Za-z\s.'-]+?)\s+regime\s+falls?", title)
    if m:
        country = _country_zh(m.group(1))
        until = _format_date_zh(outcome) if outcome else ""
        suffix = f"({until})" if until else ""
        return truncate_title_zh(f"{country}政局变动风险{suffix}")

    m = re.search(r"(?i)^(.+?)\s+in\s+(?:u\.s\.|us)\s+custody(?:\s+(?:by|before)\s*(.*?))?\??$", title)
    if m:
        raw_who = re.sub(r"(?i)^[a-z]+\s+leader\s+", "", m.group(1)).strip()
        who = _shorten_person(raw_who)
        raw_when = outcome or (m.group(2) or "").strip(". ")
        when = _format_date_zh(raw_when) if raw_when else ""
        prefix = f"{when}前" if when and when != raw_when else ""
        return truncate_title_zh(f"{prefix}{who}遭美方拘押")

    m = re.search(r"(?i)^(.+?)\s+out\s+(?:as\s+.+?)?\s*(?:before|by|in)\s*(.+?)\??$", title)
    if m:
        who = _shorten_person(m.group(1))
        raw_when = outcome or m.group(2).strip(". ")
        when = _format_date_zh(raw_when) if raw_when else ""
        prefix = f"{when}前" if when and when != raw_when else ""
        return truncate_title_zh(f"{prefix}{who}离任")

    m = re.search(r"(?i)^([A-Za-z.\s]+?)\s+leader\s+(?:end\s+of|in)\s+(20\d{2})", title)
    if m:
        country = _country_zh(m.group(1))
        year = m.group(2)
        who = f" · {_shorten_person(outcome)}" if outcome else ""
        return truncate_title_zh(f"{year}年底{country}掌权者{who}")

    # 10. Big Tech / AI company milestones
    m = re.search(
        r"(?i)\b(openai|anthropic|nvidia|apple|google|microsoft|meta|tesla|spacex|tiktok|tsmc|deepseek|xai)\b",
        title,
    )
    if m:
        brand = {
            "openai": "OpenAI",
            "anthropic": "Anthropic",
            "nvidia": "Nvidia",
            "apple": "Apple",
            "google": "Google",
            "microsoft": "Microsoft",
            "meta": "Meta",
            "tesla": "Tesla",
            "spacex": "SpaceX",
            "tiktok": "TikTok",
            "tsmc": "TSMC",
            "deepseek": "DeepSeek",
            "xai": "xAI",
        }[m.group(1).lower()]
        if "largest company" in title_l or "market cap" in title_l:
            return truncate_title_zh(f"{brand}登顶全球市值第一")
        if "ipo" in title_l:
            return truncate_title_zh(f"{brand}启动IPO上市")
        if "ban" in title_l:
            return truncate_title_zh(f"{brand}美国禁令落地")
        if "release" in title_l or "launch" in title_l:
            model_m = re.search(r"(?i)\b(gpt-?[\d.]+|claude\s*[\d.]+|gemini\s*[\d.]+|grok\s*[\d.]+|r2|v4|fsd|starship|robotaxi)\b", title)
            model = model_m.group(1).upper() if model_m else "重磅新品"
            return truncate_title_zh(f"{brand}发布{model}")

    # An unknown title reads better intact than cut in half by a mixed-language glossary.
    return title


def with_option(headline: str, title: str, option: str) -> str:
    """Reserve headline space for the selected option, including after LLM polish."""
    if not option or option.casefold() in {"yes", "no"} or option.casefold() in title.casefold():
        return headline
    label = SHORT_PERSON_MAP.get(option.lower(), option)
    if re.search(r"(?i)\b(fed|fomc|federal reserve)\b", title):
        label = _format_fed_outcome_zh(option)
    elif re.fullmatch(r"[A-Za-z]+\.? \d{1,2}(?:st|nd|rd|th)?(?:,? 20\d{2})?", option):
        label = _format_date_zh(option)
    normalized = headline.casefold().replace("基点", "bp")
    if any(x.casefold() in normalized for x in (option, label)):
        return headline
    if " · " in headline and headline.endswith("…"):
        headline = headline.split(" · ", 1)[0]
    return f"{headline} · {label}"


# Explicit English dates, including ordinal suffixes. Do not use end_date:
# that is the market's settlement timestamp, not necessarily its condition.
_EN_DATE = re.compile(
    r"\b(" + "|".join(MONTH_MAP) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d{2}))?\b",
    re.I,
)
_ZH_DATE = re.compile(r"(?<![\d.])(?:(20\d{2})年\s*)?(0?[1-9]|1[0-2])月\s*(0?[1-9]|[12]\d|3[01])(?:日|号)?(?!\d)")
_ZH_YEAR_END = re.compile(r"(?:(20\d{2})\s*)?年(?:底|末)|(?:(20\d{2})年\s*)?12月底")
_NUM = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])")
_RELEASE = re.compile(r"\b(?:releas\w*|launch\w*)\b", re.I)
_NEG_RELEASE = re.compile(r"\b(?:no|not|won't|never)\b.{0,120}\b(?:releas\w*|launch\w*)\b", re.I)
_ZH_NEG_RELEASE = re.compile(r"(?<!会)(?:不会|不再|不予|不能|不|未(?:能|曾)?|没有|暂无|无新[^，。？?]{0,15})(?:发布|推出|上线|问世)")
_DOWN = re.compile(r"\b(?:decrease\w*|cut\w*|reduce\w*|lower\w*|drop\w*|below|less than)\b", re.I)
_UP = re.compile(r"\b(?:increase\w*|hike\w*|raise\w*|rise\w*|above|exceed\w*|more than)\b", re.I)
_HOLD = re.compile(r"\b(?:no change|hold|unchanged)\b", re.I)
_ZH_DOWN = re.compile(r"降息|下调|降低|减少|下跌|低于|少于|小于|下修")
_ZH_UP = re.compile(r"加息|上调|提高|增加|上涨|高于|多于|大于|超过|加征")
_ZH_HOLD = re.compile(r"不变|维持|按兵不动|保持")


def _candidate_dates(candidate: str) -> list[tuple[int, int, str, int, int]]:
    dates = [(int(m[2]), int(m[3]), m[1] or "", m.start(), m.end()) for m in _ZH_DATE.finditer(candidate)]
    dates.extend((12, 31, m[1] or m[2] or "", m.start(), m.end()) for m in _ZH_YEAR_END.finditer(candidate))
    return dates


def _numbers(text: str, *, chinese: bool = False) -> set[str]:
    # Remove dates before matching quantities. In particular, a day or year
    # cannot accidentally satisfy a rate/price/model-version check.
    if chinese:
        text = _ZH_YEAR_END.sub(" ", _ZH_DATE.sub(" ", text))
        text = re.sub(r"\d{1,2}月", " ", text)
    else:
        text = _EN_DATE.sub(" ", text)
    text = re.sub(r"(?<!\d)20\d{2}(?!\d)", " ", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    return set(_NUM.findall(text))


def _preserves_conditions(candidate: str, question: str, option: str) -> bool:
    """Check conditions we can mechanically verify; otherwise keep source copy."""
    source = question + " " + option
    source_dates = [(MONTH_MAP[m[1].lower()], int(m[2]), m[3] or "", m) for m in _EN_DATE.finditer(source)]
    dates = _candidate_dates(candidate)
    year_ends = set(re.findall(r"\b(?:end of|year-end)\s+(20\d{2})\b", source, re.I))
    expected_days = {(m, d) for m, d, _, _ in source_dates}
    if year_ends:
        expected_days.add((12, 31))
        if not all(any(m == 12 and d == 31 and y == year for m, d, y, _, _ in dates)
                   for year in year_ends):
            return False
    if expected_days != {(m, d) for m, d, _, _, _ in dates}:
        return False
    # Explicit years cannot be omitted, changed, or invented. Bind a date's
    # explicit year to that date, rather than accepting a year elsewhere.
    if set(re.findall(r"(?<!\d)20\d{2}(?!\d)", source)) != set(re.findall(r"(?<!\d)20\d{2}(?!\d)", candidate)):
        return False
    for month, day, year, match in source_dates:
        choices = [(start, end) for m, d, y, start, end in dates if (m, d) == (month, day) and (not year or year == y)]
        if not choices:
            return False
        timing = re.search(r"\b(by|before|through|until|after|on)\s*$", source[max(0, match.start()-24):match.start()], re.I)
        if timing:
            relation = timing[1].lower()
            checks = {
                "by": (r"(?:截至|截止|不晚于|最迟|到|至)\s*$", r"^(?:之前|以前|前|为止)"),
                "before": (r"先于\s*$", r"^(?:之前|以前|前)"),
                "through": (r"(?:到|至|截至|持续到|维持至)\s*$", r"^为止"),
                "until": (r"(?:到|至|截至|持续到|维持至)\s*$", r"^为止"),
                "after": (r"(?:晚于|之后)\s*$", r"^(?:之后|以后|后)"),
                "on": (r"(?:在|于)\s*$", r"^(?!之前|以前|前|之后|以后|后)"),
            }
            pre, post = checks[relation]
            if relation == "on":
                if not any(re.search(post, candidate[end:]) and not re.search(r"(?:截至|截止|最迟|不晚于|到|至)\s*$", candidate[:start]) for start, end in choices):
                    return False
            elif not any(re.search(pre, candidate[:start]) or re.search(post, candidate[end:]) for start, end in choices):
                return False
    # Preserve month-only conditions (for example a Fed decision in January).
    source_without_dates = _EN_DATE.sub(" ", source)
    for m in re.finditer(r"\b(" + "|".join(MONTH_MAP) + r")\b", source_without_dates, re.I):
        if not re.search(rf"(?<!\d)0?{MONTH_MAP[m[1].lower()]}月", candidate):
            return False
    # "After the June 2027 meeting" is not "before/during the meeting".
    if re.search(r"\bafter (?:the )?(?:" + "|".join(MONTH_MAP) + r") 20\d{2} (?:FOMC )?meeting\b", question, re.I):
        if not re.search(r"(?:会议|议息|会)(?:结束)?(?:之|以)?后", candidate):
            return False
    if _RELEASE.search(source):
        if not re.search(r"发布|推出|上线|问世", candidate):
            return False
        if bool(_NEG_RELEASE.search(source)) != bool(_ZH_NEG_RELEASE.search(candidate)):
            return False
    elif re.search(r"\b(?:will not|won't|never)\b", source, re.I) and not re.search(r"未|不|无|没有", candidate):
        return False
    # A numeric model version/threshold is not a substring of another version.
    # Values and explicit plus qualifiers (4.8+, 50+ bps) must survive.
    if _numbers(source) != _numbers(candidate, chinese=True):
        return False
    plus_values = set(re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\+(?![\d.])", source))
    candidate_plus = set(re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?:\+|及以上|或更高|以上)(?![\d.])", candidate))
    if plus_values != candidate_plus:
        return False
    for value in re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?:\+)?\s*(?:bp[s]?\b|basis points?\b)", source, re.I):
        if not re.search(r"(?<![\d.])" + re.escape(value) + r"(?:\+|及以上|以上)?\s*(?:bp[s]?\b|基点)", candidate, re.I):
            return False
    for value in re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:%|percent\b)", source, re.I):
        if not re.search(r"(?<![\d.])" + re.escape(value) + r"\s*[%％]|百分之" + re.escape(value) + r"(?![\d.])", candidate):
            return False
    # The selected option takes precedence when the parent question mentions
    # several directions. Reject an inversion even if its number is correct.
    directional_source = option if _DOWN.search(option) or _UP.search(option) or _HOLD.search(option) else question
    if _DOWN.search(directional_source) and not _UP.search(directional_source):
        if not _ZH_DOWN.search(candidate) or _ZH_UP.search(candidate):
            return False
    if _UP.search(directional_source) and not _DOWN.search(directional_source):
        if not _ZH_UP.search(candidate) or _ZH_DOWN.search(candidate):
            return False
    if _HOLD.search(directional_source) and not _ZH_HOLD.search(candidate):
        return False
    # Preserve a selected named outcome. Unknown translations fall back rather
    # than silently assigning the chosen probability to someone/something else.
    label = option.strip()
    if (label and label.casefold() not in {"yes", "no"} and not _EN_DATE.search(label)
            and not _NUM.search(label) and not (_DOWN.search(label) or _UP.search(label)
                    or _HOLD.search(label) or _RELEASE.search(label))):
        variants = {label, SHORT_PERSON_MAP.get(label.lower(), label), _country_zh(label)}
        if not any(v.casefold() in candidate.casefold() for v in variants):
            return False
    # Keep known named products/actors where they are explicitly part of
    # the source question. Unknown translations still use the source fallback.
    for brand, zh in {
        "Fed": "美联储", "Grok": "", "OpenAI": "", "ChatGPT": "", "Anthropic": "", "Claude": "",
        "Gemini": "", "DeepSeek": "深度求索", "Google": "谷歌", "Nvidia": "英伟达",
    }.items():
        pattern = r"(?<![A-Za-z0-9])" + brand + r"(?![A-Za-z0-9])"
        if re.search(pattern, source, re.I) and not (re.search(pattern, candidate, re.I) or (zh and zh in candidate)):
            return False
    return True


def _source_fallback_title(event_title: str, question: str, option: str) -> str:
    """Prefer complete selected-leg wording when a compact rule loses meaning."""
    source = question.strip() or event_title.strip()
    label = option.strip()
    # Translate the selected leg, not the generic parent "Fed Decision in June?".
    # Full matching avoids dropping qualifiers (e.g. "at least" or multiple meetings).
    fed = re.fullmatch(
        r"Will (?:the )?(?:Fed|Federal Reserve) (increase|decrease|cut|raise|lower|hike) "
        r"(?:interest )?rates? by (\d+(?:\.\d+)?) (?:bps?|basis points?) "
        r"after (?:the )?(" + "|".join(MONTH_MAP) + r") (20\d{2}) (?:FOMC )?meeting\??",
        source, re.I,
    )
    if fed:
        verb = "加息" if fed[1].lower() in {"increase", "raise", "hike"} else "降息"
        rendered = f"美联储会在{fed[4]}年{MONTH_MAP[fed[3].lower()]}月会议后{verb}{fed[2]}基点吗？"
        if _preserves_conditions(rendered, source, label):
            return rendered
    # Preserve the polarity of the representative release question without the provider.
    dates = list(_EN_DATE.finditer(source))
    model = re.search(r"\bGrok\s+(?:model\s+)?\(?(\d+(?:\.\d+)?\+?)\)?", source, re.I)
    if model and len(dates) == 1 and _RELEASE.search(source):
        date_match = dates[0]
        date_zh = _format_date_zh(date_match[0])
        relation = re.search(r"\b(by|before)\s*$", source[:date_match.start()], re.I)
        if relation:
            prefix = f"截至{date_zh}" if relation[1].lower() == "by" else f"在{date_zh}之前"
            verb = "仍未发布" if _NEG_RELEASE.search(source) else "会发布吗"
            rendered = f"{prefix}，Grok {model[1]}{verb}？"
            if _preserves_conditions(rendered, source, label):
                return rendered
    # Keep the original complete question and, if it does not already include
    # the selected option, the option as well. No truncation or invented date.
    if label and label.casefold() not in {"yes", "no"}:
        canonical = lambda v: re.sub(r"\W+", "", v).casefold()
        if canonical(label) not in canonical(source):
            source += " · " + label
    return neutral_title(source)


def maybe_polish_titles_with_llm(
    items: list[dict[str, Any]], *, source_events: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """One bounded editorial pass over the selected board, never over its numbers."""
    if any(os.getenv(k, "").strip().lower() in {"1", "true", "yes"} for k in ("DISABLE_LLM_TITLES", "DISABLE_LLM")):
        return items, False

    rows: list[dict[str, str]] = []
    for item in items:
        source = (source_events or {}).get(item["id"], {})
        market = next((m for m in (source.get("markets") or []) if isinstance(m, dict)
                       and str(m.get("id") or "") == str(item.get("market_id") or "")), {})
        row = {"id": item["id"], "title": str(source.get("title") or item["title_en"]),
               "question": str(market.get("question") or item.get("question_en") or ""),
               "option": str(market.get("groupItemTitle") or item.get("group_item_title")
                             or item.get("outcome_label") or ""),
               "outcome": str(item.get("outcome_label") or ""),
               "end_date": str(item.get("end_date") or ""),
               "direction_24h": str(item.get("delta_direction") or "")}
        # Even if this batch is read from older generated data, a missing
        # or untrustworthy date/condition must not survive provider fallback.
        actual_question = row["question"] or row["title"]
        if not _preserves_conditions(item["title_zh"], actual_question, row["option"]) or "…" in item["title_zh"]:
            item["title_zh"] = _source_fallback_title(row["title"], actual_question, row["option"])
        # Skip this record rather than truncate the condition at the end of a question.
        if all(len(v) <= 700 for v in row.values()):
            rows.append(row)

    source_by_id = {row["id"]: row for row in rows}
    titles = gemini_copy.request_copy(
        "为政经/科技预测事件写简短自然中文问句，通常12–22字，最多两行。"
        "必须保留可识别的主体、条件、时间和被选子选项；英文专名可保留，但不要夹杂半句英文。"
        "有月份和日期要用阿拉伯数字写出完整日期，原文明确的年份不得省略；截至、之前、之后等条件不能颠倒。负向选项明确否定，版本号与加号保留。"
        "question才是具体盘口；end_date是结算时间，绝不能替换问题的截止日。以问句或假设表述。"
        "不要把问题写成已经发生的新闻，或把选项说成胜者。不复述概率或变动，不添加事实、下注措辞或建议。"
        "若意思不清请返回空字符串，而不是补猜。", rows, "titles")
    applied = False
    for item in items:
        candidate = titles.get(item["id"], "").strip()
        if (gemini_copy.plain_zh(candidate, low=4, high=56) and _visual_weight(candidate) <= 32
                and not _GAMBLING.search(candidate)
                and not re.search(r"\b(?:will the|be released by|interest rates by|after the meeting)\b", candidate, re.I)):
            # Preserve checkable numeric sub-options even when an otherwise fluent
            # response omits them. Leave the deterministic original if in doubt.
            row = source_by_id.get(item["id"])
            if row is None:
                continue
            question, option = row["question"] or row["title"], row["option"]
            if not _preserves_conditions(candidate, question, option):
                continue
            item["title_zh"] = candidate
            applied = True
    return items, applied


# ---------------------------------------------------------------------------
# Ranking, topic diversity & fail-closed quality gate
# ---------------------------------------------------------------------------

def _topic_cluster_key(event: dict[str, Any]) -> str:
    slug = str(event.get("slug") or "").lower()
    title = str(event.get("title") or "").lower()
    tags = extract_tag_slugs(event)
    if "cuba" in slug or "cuba" in tags or "diaz-canel" in slug:
        return "cuba"
    if "taiwan" in slug or "taiwan" in title:
        return "taiwan"
    if "iran" in slug or "iran" in tags:
        return "iran"
    if "2028-election" in tags or ("2028" in slug and ("presidential" in slug or "nominee" in slug)):
        return "us-2028"
    if "fed" in tags or "fomc" in tags or "fed-" in slug:
        return "fed"
    if "ai-rankings" in tags or "best-ai-model" in slug:
        return "best-ai"
    return slug


# Clusters above are diversity preferences. These keys are hard exclusions, even
# in overflow/cooldown backfill. Never combine prices of separate contracts.
def _editorial_keys(item: dict[str, Any]) -> set[tuple]:
    q = " ".join(str(item.get("question_en") or item.get("title_en") or "").casefold().split()).strip(" ?")
    label = " ".join(str(item.get("group_item_title") or item.get("outcome_label") or "").casefold().split())
    keys = {("market", item["market_id"])} if item.get("market_id") else set()
    if q:
        # Normalize only an explicit yes/no question's auxiliary negation.
        # Keep the complete predicate, dates and named outcome: no fuzzy
        # keyword matching of different candidates, countries or policies.
        predicate = re.sub(r"^won['’]t ", "will ", q)
        predicate = re.sub(r"^(will [^?!;]{1,80}?) not (?=\w)", r"\1 ", predicate)
        keys.add(("question", predicate, "" if label in {"", "yes", "no"} else label))
    # A dated launch/no-launch of adjacent versions of the same model family
    # is one editorial story. Don't group benchmarks, valuations, platforms,
    # geographies, other products, or different release windows.
    release = re.fullmatch(
        r"(?:will (?:there be )?)?(?:no |not |next )*(grok|gpt|gemini|claude)"
        r"[ -]*(?:model\s*)?\(?\d+(?:\.\d+)*\+?\)?\s+"
        r"(?:be |not be )?(?:released?|launched?)\s+(by|before|on) (.+)", q)
    if release:
        when = _EN_DATE.fullmatch(release[3])
        if when:
            keys.add(("model-launch", release[1], release[2], MONTH_MAP[when[1].lower()],
                      int(when[2]), when[3] or item.get("end_date") or ""))
    return keys


def compute_rank_score(
    volume_24hr: float,
    delta_pp: float,
    probability: float,
    *,
    max_volume: float,
) -> float:
    """Blend log-scaled 24h volume with 24h absolute probability movement.

    Slightly penalizes near-settled dust markets (<2% or >98%) so genuinely active
    prediction markets take precedence when ranking the Top 5 board.
    """
    log_vol = math.log10(max(volume_24hr, 1.0))
    log_max = math.log10(max(max_volume, 10.0))
    vol_norm = min(1.0, max(0.0, log_vol / log_max)) if log_max > 0 else 0.0
    move_norm = min(1.5, abs(delta_pp) / 15.0)
    liveness = 0.25 if 0.02 <= probability <= 0.98 else -0.45
    return round(0.30 * vol_norm + 0.70 * move_norm + liveness, 4)


def build_event_record(event: dict[str, Any], category_zh: str) -> dict[str, Any]:
    """Normalize a domain-matched Polymarket event into a validated record."""
    primary = select_primary_market(event)

    ev_vol = parse_finite_float(event.get("volume24hr"))
    mkt_vol = primary["market_volume_24hr"]
    volume_24hr = ev_vol if (ev_vol is not None and ev_vol > 0) else mkt_vol
    if volume_24hr is None or not math.isfinite(volume_24hr) or volume_24hr <= 0:
        raise ValueError(f"Event {event.get('slug')!r} missing valid positive volume24hr")

    prob = primary["probability"]
    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
        raise ValueError(f"Event {event.get('slug')!r} has out-of-range probability: {prob!r}")

    _, delta_label, delta_direction = format_delta_pct(primary["one_day_price_change"])
    raw_markets = event.get("markets") or []
    is_multi = len(raw_markets) > 1
    title_en = str(event.get("title") or "").strip()
    if not title_en:
        raise ValueError(f"Event {event.get('id')!r} has empty title")

    outcome_for_title = primary["group_item_title"] or (
        "" if primary["is_binary_yes_no"] else primary["outcome_label"]
    )
    title_zh = build_rule_title_zh(
        title_en,
        outcome_for_title,
        is_multi_market=is_multi,
        question=primary["question"],
    )

    raw_ev_end = str(event.get("endDateIso") or event.get("endDate") or "").strip()
    ev_end_date = raw_ev_end[:10] if len(raw_ev_end) >= 10 and raw_ev_end[4:5] == "-" else ""
    end_date = primary.get("end_date") or ev_end_date or None

    return {
        "id": str(event.get("id") or event.get("slug") or ""),
        "slug": str(event.get("slug") or ""),
        "category": category_zh,
        "title_en": neutral_title(title_en),
        "title_zh": title_zh,
        "group_item_title": neutral_title(primary["group_item_title"]),
        "market_id": primary["market_id"],
        "question_en": neutral_title(primary["question"]),
        "outcome_label": neutral_title(outcome_for_title or primary["outcome_label"]),
        "probability": prob,
        "probability_pct": round(prob * 100.0, 1),
        "probability_label": format_probability_pct(prob),
        "delta_24h_pp": (primary["one_day_price_change"] or 0) * 100,
        "delta_label": delta_label,
        "delta_direction": delta_direction,
        "volume_24hr": round(volume_24hr, 2),
        "volume_label": format_volume_usd(volume_24hr),
        "end_date": end_date,
        "cluster_key": _topic_cluster_key(event),
        "tags": sorted(tag for tag in extract_tag_slugs(event)
                       if not _GAMBLING.search(tag) and not _CONFLICT.search(tag)),
    }


def select_top_events(
    candidates: list[dict[str, Any]],
    *,
    top_n: int = TOP_N,
    max_per_cluster: int = 1,
    recent: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not candidates or top_n <= 0:
        return []
    max_vol = max(item["volume_24hr"] for item in candidates)
    scored: list[dict[str, Any]] = []
    cooled = []
    seen = set()
    for item in candidates:
        if not item["id"] or item["id"] in seen:
            continue
        seen.add(item["id"])
        copy = dict(item)
        copy["rank_score"] = compute_rank_score(
            item["volume_24hr"],
            item["delta_24h_pp"],
            item["probability"],
            max_volume=max_vol,
        )
        entry = (recent or {}).get(item["id"])
        meta = entry.get("meta") if isinstance(entry, dict) else None
        previous = parse_finite_float(meta.get("probability")) if isinstance(meta, dict) else None
        # Compare unrounded prices, never the rounded percentages on the cards.
        if (previous is not None and 0 <= previous <= 1
                and round(abs(item["probability"] - previous), 12) < 0.03
                and abs(item["delta_24h_pp"]) < 3):
            cooled.append(copy)
        else:
            scored.append(copy)

    scored.sort(
        # A reliable Chinese rule headline wins a score tie; never replace the
        # actual contract or fabricate copy just to avoid English.
        key=lambda x: (x["rank_score"], bool(re.search(r"[\u3400-\u9fff]", x.get("title_zh", ""))),
                       x["volume_24hr"], abs(x["delta_24h_pp"]), x["slug"]),
        reverse=True,
    )

    selected: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    cluster_counts: dict[str | tuple, int] = {}

    used_topics: set[tuple] = set()

    def admit(item: dict[str, Any]) -> bool:
        keys = _editorial_keys(item)
        if used_topics.intersection(keys):
            return False
        used_topics.update(keys)
        selected.append(item)
        return True

    for item in scored:
        # Different deadlines are distinct contracts but, if fresh alternatives
        # exist, the same product's launches still only get one editorial slot.
        cluster = next((key[:2] for key in _editorial_keys(item) if key[0] == "model-launch"),
                       item["cluster_key"])
        if cluster_counts.get(cluster, 0) < max_per_cluster:
            if admit(item):
                cluster_counts[cluster] = cluster_counts.get(cluster, 0) + 1
        else:
            overflow.append(item)
        if len(selected) >= top_n:
            break

    # If strict 1-per-cluster yielded fewer than top_n, backfill from highest-scoring overflow.
    for item in overflow:
        if len(selected) >= top_n:
            break
        admit(item)

    selected.sort(
        key=lambda x: (x["rank_score"], x["volume_24hr"], abs(x["delta_24h_pp"])),
        reverse=True,
    )
    missing = min(top_n, MIN_VALID_EVENTS) - len(selected)
    if missing > 0:
        cooled.sort(key=lambda x: x["volume_24hr"], reverse=True)
        for item in cooled:
            if admit(item):
                missing -= 1
                if not missing:
                    break
    for rank, item in enumerate(selected, start=1):
        item["rank"] = rank
    return selected


def validate_quality_gate(
    events: list[dict[str, Any]],
    *,
    min_events: int = MIN_VALID_EVENTS,
    fetched_count: int = 0,
    domain_matched_count: int = 0,
    malformed_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed publication quality gate for tech-pol-odds."""
    issues: list[str] = []
    if len(events) < min_events:
        issues.append(
            f"Only {len(events)} valid politics/macro/tech events available "
            f"(minimum required: {min_events}; fetched={fetched_count}, "
            f"domain_matched={domain_matched_count})"
        )

    for idx, item in enumerate(events, start=1):
        prob = parse_finite_float(item.get("probability"))
        vol = parse_finite_float(item.get("volume_24hr"))
        delta = parse_finite_float(item.get("delta_24h_pp"))
        if prob is None or not (0.0 <= prob <= 1.0):
            issues.append(f"Event #{idx} ({item.get('slug')}) has invalid probability: {item.get('probability')!r}")
        if vol is None or vol <= 0:
            issues.append(f"Event #{idx} ({item.get('slug')}) has invalid volume_24hr: {item.get('volume_24hr')!r}")
        if delta is None or abs(delta) > 100.0:
            issues.append(f"Event #{idx} ({item.get('slug')}) has invalid delta_24h_pp: {item.get('delta_24h_pp')!r}")
        if not str(item.get("title_zh") or "").strip():
            issues.append(f"Event #{idx} ({item.get('slug')}) is missing title_zh")

    if issues:
        err_tail = ""
        if malformed_errors:
            err_tail = f"; malformed_samples={malformed_errors[:3]}"
        raise RuntimeError("Quality gate failed (fail-closed): " + "; ".join(issues) + err_tail)

    return {
        "status": "pass",
        "fetched_count": fetched_count,
        "domain_matched_count": domain_matched_count,
        "valid_count": len(events),
        "minimum_required": min_events,
        "malformed_skipped": len(malformed_errors or []),
    }


def fetch_raw_events(
    *,
    url: str = POLYMARKET_EVENTS_URL,
    params: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    payload = http_utils.get_json(url, params=params or POLYMARKET_QUERY_PARAMS, timeout=timeout)
    if not isinstance(payload, list):
        raise RuntimeError(f"Unexpected Polymarket API payload type: {type(payload).__name__}")
    return [ev for ev in payload if isinstance(ev, dict)]


def build_daily_payload(
    raw_events: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    source_mode: str = "live",
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Full single-source-of-truth transform from raw Polymarket events to standardized JSON."""
    current = (now or datetime.now(CHANNEL_TZ)).astimezone(CHANNEL_TZ)
    market_date = current.date().isoformat()

    domain_events: list[tuple[dict[str, Any], str]] = []
    filtered_out = 0
    for ev in raw_events:
        keep, category, _reason = classify_event_domain(ev)
        if keep and category:
            domain_events.append((ev, category))
        else:
            filtered_out += 1

    valid_records: list[dict[str, Any]] = []
    malformed_errors: list[str] = []
    for ev, category in domain_events:
        try:
            valid_records.append(build_event_record(ev, category))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            malformed_errors.append(f"{ev.get('slug') or ev.get('id')}: {exc}")

    # Validate before trimming to top_n so <4 valid domain events always fail closed.
    if len(valid_records) < MIN_VALID_EVENTS:
        validate_quality_gate(
            valid_records,
            min_events=MIN_VALID_EVENTS,
            fetched_count=len(raw_events),
            domain_matched_count=len(domain_events),
            malformed_errors=malformed_errors,
        )

    recent = {"entries": {
        key: entry for key, entry in (history or {}).get("entries", {}).items()
        if isinstance(entry, dict) and entry.get("recorded_at")
    }}
    history_store.prune_entries(recent, ttl_days=2, now=current)
    top_events = select_top_events(valid_records, recent=recent["entries"])
    llm_polished = False
    if source_mode == "live":
        source_events = {str(e.get("id") or e.get("slug") or ""): e for e, _ in domain_events}
        top_events, llm_polished = maybe_polish_titles_with_llm(top_events, source_events=source_events)

    quality_gate = validate_quality_gate(
        top_events,
        min_events=MIN_VALID_EVENTS,
        fetched_count=len(raw_events),
        domain_matched_count=len(domain_events),
        malformed_errors=malformed_errors,
    )

    total_top_volume = round(sum(e["volume_24hr"] for e in top_events), 2)
    biggest_mover = max(top_events, key=lambda e: (abs(e["delta_24h_pp"]), e["volume_24hr"]))
    hottest_volume = max(top_events, key=lambda e: e["volume_24hr"])
    lead_event = top_events[0]

    return {
        "channel": "tech-pol-odds",
        "channel_name": "科技政经吐槽局",
        "board_title": "每日政经/科技 · 市场概率榜",
        "market_date": market_date,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Polymarket Gamma API",
        "source_mode": source_mode,
        "source_disclaimer": "Polymarket 实时预测市场 · 非投资建议",
        "llm_polished": llm_polished,
        "summary": {
            "event_count": len(top_events),
            "total_volume_24hr": total_top_volume,
            "total_volume_label": format_volume_usd(total_top_volume),
            "filtered_out_count": filtered_out,
            "lead_event_id": lead_event["id"],
            "biggest_mover_id": biggest_mover["id"],
            "hottest_volume_id": hottest_volume["id"],
        },
        "events": top_events,
        "quality_gate": quality_gate,
    }


def demo_raw_events() -> list[dict[str, Any]]:
    """Deterministic offline Polymarket-shaped fixture (including sports traps to verify filtering)."""
    return [
        {
            "id": "demo-sports-nba",
            "slug": "nba-lal-bos-2026-12-30",
            "title": "Lakers vs. Celtics",
            "volume24hr": 4_200_000.0,
            "tags": [{"slug": "sports"}, {"slug": "nba"}, {"slug": "basketball"}],
            "markets": [
                {
                    "id": "m-nba",
                    "question": "Lakers vs. Celtics",
                    "outcomes": '["Lakers", "Celtics"]',
                    "outcomePrices": '["0.61", "0.39"]',
                    "oneDayPriceChange": 0.19,
                    "volume24hr": 2_900_000.0,
                    "active": True,
                    "closed": False,
                }
            ],
        },
        {
            "id": "demo-fed-jan",
            "slug": "fed-decision-in-january-2027",
            "title": "Fed Decision in January?",
            "endDate": "2027-01-29",
            "volume24hr": 12_400_000.0,
            "negRisk": True,
            "tags": [{"slug": "fed"}, {"slug": "fomc"}, {"slug": "economy"}, {"slug": "fed-rates"}],
            "markets": [
                {
                    "id": "m-fed-hold",
                    "question": "Will there be no change in Fed interest rates after the January meeting?",
                    "groupItemTitle": "No change",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.74", "0.26"]',
                    "oneDayPriceChange": 0.08,
                    "volume24hr": 7_800_000.0,
                    "active": True,
                    "closed": False,
                },
                {
                    "id": "m-fed-cut25",
                    "question": "Will the Fed decrease interest rates by 25 bps after the January meeting?",
                    "groupItemTitle": "25 bps decrease",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.23", "0.77"]',
                    "oneDayPriceChange": -0.07,
                    "volume24hr": 3_400_000.0,
                    "active": True,
                    "closed": False,
                },
            ],
        },
        {
            "id": "demo-best-ai",
            "slug": "which-company-has-best-ai-model-2027",
            "title": "Which company has best AI model end of 2027?",
            "endDate": "2027-12-31",
            "volume24hr": 5_650_000.0,
            "negRisk": True,
            "tags": [{"slug": "tech"}, {"slug": "ai"}, {"slug": "openai"}, {"slug": "anthropic"}],
            "markets": [
                {
                    "id": "m-ai-openai",
                    "question": "Will OpenAI have the best AI model at the end of 2027?",
                    "groupItemTitle": "OpenAI",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.62", "0.38"]',
                    "oneDayPriceChange": 0.14,
                    "volume24hr": 2_400_000.0,
                    "active": True,
                    "closed": False,
                },
                {
                    "id": "m-ai-google",
                    "question": "Will Google have the best AI model at the end of 2027?",
                    "groupItemTitle": "Google",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.27", "0.73"]',
                    "oneDayPriceChange": -0.09,
                    "volume24hr": 1_800_000.0,
                    "active": True,
                    "closed": False,
                },
            ],
        },
        {
            "id": "demo-tariff-china",
            "slug": "us-china-tariff-increase-q1-2027",
            "title": "Will Trump raise tariffs on China in Q1 2027?",
            "endDate": "2027-03-31",
            "volume24hr": 3_820_000.0,
            "tags": [{"slug": "tariffs"}, {"slug": "trade"}, {"slug": "china"}, {"slug": "trump"}],
            "markets": [
                {
                    "id": "m-tariff",
                    "question": "Will Trump raise tariffs on China in Q1 2027?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.46", "0.54"]',
                    "oneDayPriceChange": -0.11,
                    "volume24hr": 3_820_000.0,
                    "active": True,
                    "closed": False,
                }
            ],
        },
        {
            "id": "demo-ceasefire-iran",
            "slug": "us-iran-effective-ceasefire-continues-through",
            "title": "US-Iran effective ceasefire continues through...?",
            "endDate": "2027-01-31",
            "volume24hr": 2_450_000.0,
            "negRisk": False,
            "tags": [{"slug": "geopolitics"}, {"slug": "iran"}, {"slug": "diplomacy-ceasefire"}],
            "markets": [
                {
                    "id": "m-iran-jan31",
                    "question": "US x Iran effective ceasefire continues through January 31, 2027?",
                    "groupItemTitle": "January 31, 2027",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.58", "0.42"]',
                    "oneDayPriceChange": 0.06,
                    "volume24hr": 1_310_000.0,
                    "active": True,
                    "closed": False,
                }
            ],
        },
        {
            "id": "demo-nvidia-cap",
            "slug": "nvidia-largest-company-by-market-cap-2027",
            "title": "Will Nvidia be the largest company by market cap in 2027?",
            "endDate": "2027-06-30",
            "volume24hr": 1_940_000.0,
            "tags": [{"slug": "tech"}, {"slug": "nvidia"}, {"slug": "stocks"}],
            "markets": [
                {
                    "id": "m-nvda",
                    "question": "Will Nvidia be the largest company by market cap in 2027?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.53", "0.47"]',
                    "oneDayPriceChange": -0.04,
                    "volume24hr": 1_940_000.0,
                    "active": True,
                    "closed": False,
                }
            ],
        },
        {
            "id": "demo-tweets-trap",
            "slug": "elon-musk-of-tweets-december-2026",
            "title": "Elon Musk # tweets December 28 - December 30, 2026?",
            "volume24hr": 9_500_000.0,
            "tags": [{"slug": "pop-culture"}, {"slug": "politics"}, {"slug": "tweets-markets"}],
            "markets": [
                {
                    "id": "m-tweets",
                    "question": "Will Elon Musk post 100-119 tweets?",
                    "groupItemTitle": "100-119",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.42", "0.58"]',
                    "oneDayPriceChange": 0.25,
                    "volume24hr": 4_100_000.0,
                    "active": True,
                    "closed": False,
                }
            ],
        },
    ]


HISTORY_TTL_DAYS = 2


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/tech-pol-odds.json``."""
    return {
        "market_date": str(payload.get("market_date") or ""),
        "total_volume_24hr": (payload.get("summary") or {}).get("total_volume_24hr"),
        "events": [
            {
                "id": item.get("id"),
                "market_id": item.get("market_id"),
                "rank": item.get("rank"),
                "category": item.get("category"),
                "title_zh": item.get("title_zh"),
                "probability": item.get("probability"),
                "delta_24h_pp": item.get("delta_24h_pp"),
                "volume_24hr": item.get("volume_24hr"),
            }
            for item in (payload.get("events") or [])
        ],
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    market_date = str(payload["market_date"])
    events = payload.get("events") or []
    meta_by_id = {
        str(item["id"]): {
            "probability": item["probability"],
            "market_id": item.get("market_id"),
            "market_date": market_date,
        }
        for item in events
        if item.get("id")
    }
    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel="tech-pol-odds",
        item_ids=list(meta_by_id.keys()),
        meta_by_id=meta_by_id,
        ttl_days=HISTORY_TTL_DAYS,
        market_date=market_date,
        message=f"Record tech-pol-odds cooldown history for {market_date}",
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel="tech-pol-odds",
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record tech-pol-odds snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch Polymarket politics/macro/tech Top 5 odds.")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write standardized latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use deterministic offline demo data instead of querying Polymarket API.",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading remote HistoryStore and staging pending files (dry run).",
    )
    args = parser.parse_args(argv)

    if args.demo:
        raw_events = demo_raw_events()
        source_mode = "demo"
    else:
        raw_events = fetch_raw_events()
        source_mode = "live"

    history = (
        None
        if (args.demo or args.no_history)
        else history_store.HistoryStore("tech-pol-odds", ttl_days=HISTORY_TTL_DAYS).load()
    )
    payload = build_daily_payload(raw_events, source_mode=source_mode, history=history)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.demo and not args.no_history:
        stage_pending_records(payload, out_path.parent)

    print(
        f"Wrote {len(payload['events'])} events ({source_mode}) for {payload['market_date']} to {out_path}"
    )
    for item in payload["events"]:
        print(
            f"  #{item['rank']} [{item['category']}] {item['title_zh']} | "
            f"{item['probability_label']} ({item['delta_label']}) | 24h {item['volume_label']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
