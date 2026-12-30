"""Fetch, enrich, deduplicate, and select daily trending books for daily-book ("一日一书").

Single source of truth for the Chinese ``daily-book`` channel ("一日一书"):
- Source 1 (Chinese primary — Apple Books official RSS + iTunes Lookup, keyless):
  * Taiwan & Hong Kong top-paid / top-free book charts (with US top-paid supplement):
    ``https://rss.marketingtools.apple.com/api/v2/tw/books/top-paid/25/books.json``
    (plus ``tw/top-free``, ``hk/top-paid``, ``hk/top-free``, ``us/top-paid``).
  * Calls ``https://itunes.apple.com/lookup?id=<book_id>&country=<country>`` for
    candidate books to enrich description, user rating, genres, and HD cover URL
    (upgrading ``100x100bb`` / thumbnail dimensions to ``600x600bb``).
- Source 2 (Global surge — Open Library official API, keyless):
  * ``https://openlibrary.org/trending/daily.json?limit=25``
  * Optional ``https://openlibrary.org/search.json`` enrichment for
    ``trending_z_score`` / ratings and ``/works/<olid>.json`` for blurb/subjects.
  * Cover URLs strictly include ``?default=false``
    (``https://covers.openlibrary.org/b/id/{cover_i}-L.jpg?default=false``) to
    prevent silent 1x1 transparent placeholders.
- Dual schedule mode (America/Toronto):
  * Monday–Saturday (``daily_book`` — 「今日飙升 1 本书」):
    Skips book IDs recorded in ``shared/history_store.py`` (``history/daily-book.json``)
    within the past 180 days, scores candidates by chart rank, 24h rank surge vs.
    yesterday's snapshot, and Chinese-source priority, and selects 1 unseen book.
  * Sunday (``weekly_top5`` — 「本周热门书单 Top 5」):
    Aggregates this week's chart snapshots and live Chinese/global feeds to select
    5 unique trending books with thumbnail covers and rank deltas.
- Fail-closed quality gate:
  * Every selected book must have a valid title, author, source chart, and a
    verified accessible HD cover image (HTTP 200, valid image >= 100x100 px; any
    404 or corrupt/placeholder cover automatically falls through to the next
    candidate).
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, timedelta, timezone
import html
import io
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from PIL import Image
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, http_utils

CHANNEL_SLUG = "daily-book"
CHANNEL_NAME = "一日一书"
SOURCE_DISCLAIMER = "数据来源：Apple Books 畅销榜 · Open Library 全球热读榜"

CHANNEL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")
WEEKDAYS_ZH = "一二三四五六日"

DAILY_BOOK_USER_AGENT = (
    "DailyBookStudio/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "daily-trending-books-short)"
)

APPLE_RSS_BASE = "https://rss.marketingtools.apple.com/api/v2"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
OPEN_LIBRARY_DAILY_URL = "https://openlibrary.org/trending/daily.json"
OPEN_LIBRARY_SEARCH_URL = "https://openlibrary.org/search.json"
OPEN_LIBRARY_WORK_URL = "https://openlibrary.org/works/{olid}.json"
OPEN_LIBRARY_COVER_URL = "https://covers.openlibrary.org/b/id/{cover_i}-L.jpg?default=false"

# Ordered Apple Books RSS feeds: TW paid/free primary, HK paid/free + US paid supplement.
APPLE_CHART_FEEDS: tuple[dict[str, Any], ...] = (
    {
        "key": "apple_tw_paid",
        "country": "tw",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/tw/books/top-paid/25/books.json",
        "label_zh": "Apple Books 台湾畅销榜",
        "short_label": "台湾畅销榜",
        "is_chinese_chart": True,
        "priority_weight": 1.00,
    },
    {
        "key": "apple_tw_free",
        "country": "tw",
        "chart": "top-free",
        "url": f"{APPLE_RSS_BASE}/tw/books/top-free/25/books.json",
        "label_zh": "Apple Books 台湾热读榜",
        "short_label": "台湾热读榜",
        "is_chinese_chart": True,
        "priority_weight": 0.92,
    },
    {
        "key": "apple_hk_paid",
        "country": "hk",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/hk/books/top-paid/25/books.json",
        "label_zh": "Apple Books 香港畅销榜",
        "short_label": "香港畅销榜",
        "is_chinese_chart": True,
        "priority_weight": 0.88,
    },
    {
        "key": "apple_hk_free",
        "country": "hk",
        "chart": "top-free",
        "url": f"{APPLE_RSS_BASE}/hk/books/top-free/25/books.json",
        "label_zh": "Apple Books 香港热读榜",
        "short_label": "香港热读榜",
        "is_chinese_chart": True,
        "priority_weight": 0.82,
    },
    {
        "key": "apple_us_paid",
        "country": "us",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/us/books/top-paid/25/books.json",
        "label_zh": "Apple Books 美国畅销榜",
        "short_label": "美国畅销榜",
        "is_chinese_chart": False,
        "priority_weight": 0.72,
    },
)

MODE_DAILY = "daily_book"
MODE_WEEKLY_TOP5 = "weekly_top5"
VALID_MODES = frozenset({MODE_DAILY, MODE_WEEKLY_TOP5})

HISTORY_TTL_DAYS = 180
SNAPSHOT_KEY_PREFIX = "snapshot:"
OPEN_LIBRARY_LIMIT = 25
TOP5_COUNT = 5
MIN_COVER_DIMENSION = 100

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_APPLE_ARTWORK_DIM_RE = re.compile(r"/\d+x\d+bb(\.[A-Za-z0-9]+)$")
_HTML_BLOCK_BREAK_RE = re.compile(r"(?i)<\s*(?:br\s*/?|/?p|/?div|/?li|/?h[1-6])\b[^>]*>")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_OL_WORK_KEY_RE = re.compile(r"(?:^|/)(OL\d+W)$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")

_GENERIC_GENRES: frozenset[str] = frozenset(
    {"books", "book", "书籍", "書籍", "電子書", "电子书", "ebooks", "ebook"}
)
_BOGUS_TITLES: frozenset[str] = frozenset(
    {
        "untitled",
        "unknown",
        "none",
        "n/a",
        "no title",
        "no, original english-language work",
        "original english-language work",
    }
)
_EXPLICIT_MARKERS: frozenset[str] = frozenset({"explicit", "explict", "adult", "erotica"})

_GENRE_ZH_MAP: dict[str, str] = {
    "fiction": "文学小说",
    "fiction & literature": "文学小说",
    "literary": "纯文学",
    "literature": "经典文学",
    "classics": "古典名著",
    "mystery": "悬疑推理",
    "mysteries & thrillers": "悬疑惊悚",
    "thrillers": "惊悚小说",
    "sci-fi & fantasy": "科幻奇幻",
    "science fiction": "科幻小说",
    "fantasy": "奇幻文学",
    "history": "历史人文",
    "biography & memoir": "人物传记",
    "biographies & memoirs": "人物传记",
    "business & personal finance": "商业理财",
    "business": "商业思维",
    "economics": "经济金融",
    "finance": "投资理财",
    "self-improvement": "个人成长",
    "self-help": "自我成长",
    "psychology": "心理洞察",
    "philosophy": "哲学思辨",
    "science & nature": "科普自然",
    "computers & internet": "科技前沿",
    "technology": "科技趋势",
    "nonfiction": "非虚构",
    "non-fiction": "非虚构",
    "young adult": "青春文学",
    "romance": "情感文学",
    "ghost stories": "奇谭悬疑",
    "management & leadership": "管理思维",
    "personal finance": "个人理财",
    "politics & current events": "政经观察",
    "poetry": "诗歌散文",
    "essays": "随笔散文",
}

CoverChecker = Callable[[str], tuple[bool, str]]
AppleLookupFn = Callable[[str, str], dict[str, Any] | None]
OpenLibraryWorkFn = Callable[[str], dict[str, Any] | None]


# ---------------------------------------------------------------------------
# Low-level text, numeric, cover URL & cleaning helpers
# ---------------------------------------------------------------------------

def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"\s+", " ", raw).strip()


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _parse_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def is_valid_book_title(title: str) -> bool:
    cleaned = _clean_text(title)
    if len(cleaned) < 1:
        return False
    lowered = cleaned.lower()
    if lowered in _BOGUS_TITLES:
        return False
    if lowered.startswith("no, original ") and "language work" in lowered:
        return False
    return True


def is_explicit_entry(raw: dict[str, Any]) -> bool:
    advisory = _clean_text(raw.get("contentAdvisoryRating")).lower()
    if advisory and any(marker in advisory for marker in _EXPLICIT_MARKERS):
        return True
    genres = raw.get("genres")
    if isinstance(genres, list):
        for g in genres:
            name = _clean_text(g.get("name") if isinstance(g, dict) else g).lower()
            if name in {"erotica", "hentai", "adult"}:
                return True
    return False


def upgrade_apple_cover_url(raw_url: Any) -> str:
    """Upgrade Apple Books / iTunes artwork URL from 100x100bb (or NxMbb) to 600x600bb."""
    url = _clean_text(raw_url)
    if not url:
        return ""
    if "100x100bb" in url:
        return url.replace("100x100bb", "600x600bb")
    upgraded = _APPLE_ARTWORK_DIM_RE.sub(r"/600x600bb\1", url)
    return upgraded


def build_open_library_cover_url(cover_i: Any) -> str:
    """Build Open Library large cover URL with mandatory ``?default=false``."""
    cid = _parse_positive_int(cover_i)
    if cid is None:
        return ""
    return OPEN_LIBRARY_COVER_URL.format(cover_i=cid)


def validate_cover_url_format(raw_url: Any, *, source_family: str = "") -> str:
    """Validate cover URL scheme and enforce ``default=false`` for Open Library covers."""
    url = _clean_text(raw_url)
    if not url:
        raise ValueError("Missing cover image URL")
    lower = url.lower()
    if lower.startswith("data:image/"):
        return url
    if not lower.startswith(("https://", "http://")):
        raise ValueError(f"Unsupported cover URL scheme: {url!r}")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "covers.openlibrary.org" or source_family == "open_library":
        qs = parse_qs(parsed.query)
        if [v.lower() for v in qs.get("default", [])] != ["false"]:
            raise ValueError(
                f"Open Library cover URL must include ?default=false to block 1x1 placeholders: {url!r}"
            )
    return url


def verify_cover_accessible(
    url: str,
    *,
    timeout: float = 15.0,
    min_dim: int = MIN_COVER_DIMENSION,
) -> tuple[bool, str]:
    """Verify a cover URL returns HTTP 200 and a real image >= ``min_dim`` px on both sides."""
    try:
        cleaned = validate_cover_url_format(url)
    except ValueError as exc:
        return False, str(exc)

    if cleaned.lower().startswith("data:image/"):
        return True, "inline_data_uri"

    try:
        response = http_utils.get(
            cleaned,
            timeout=timeout,
            max_attempts=2,
            user_agent=DAILY_BOOK_USER_AGENT,
        )
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "http_error"
        return False, f"http_{code}"
    except requests.RequestException as exc:
        return False, f"network_error:{type(exc).__name__}"

    raw_bytes = response.content or b""
    if not raw_bytes:
        return False, "empty_image_payload"

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            img.verify()
    except Exception as exc:
        return False, f"invalid_image:{type(exc).__name__}"

    if width < min_dim or height < min_dim:
        return False, f"placeholder_too_small:{width}x{height}"
    return True, f"{width}x{height}"


def normalize_book_dedup_key(title: str, author: str) -> str:
    """Create a normalized (title, primary_author) fingerprint to avoid duplicate editions."""
    clean_title = re.sub(r"[\s《》「」『』()（）\[\]【】:：\-—·.,，。!?！？'\"’“”]+", "", _clean_text(title).lower())
    first_author = re.split(r"[,，&、/;；]", _clean_text(author))[0]
    clean_author = re.sub(r"[\s.·\-_]+", "", first_author.lower())
    return f"{clean_title}|{clean_author}"


def shorten_title(title: str, max_chars: int = 24) -> str:
    cleaned = _clean_text(title)
    limit = max_chars if has_cjk(cleaned) else max(max_chars + 12, 34)
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[: limit - 1].rstrip(" :：;；,，-—/|·")
    if not has_cjk(cleaned) and " " in cut and len(cut) > limit // 2:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" :;,-—/|")
        if len(word_cut) >= limit // 2:
            cut = word_cut
    return f"{cut}…"


def clean_summary_text(raw: Any, *, max_cjk_chars: int = 68, max_en_chars: int = 118) -> str:
    """Strip HTML tags/entities and extract a concise card-friendly one-sentence core summary."""
    if isinstance(raw, dict):
        raw = raw.get("value") or ""
    if not isinstance(raw, str):
        return ""
    text = _HTML_BLOCK_BREAK_RE.sub(" ", raw)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ").replace("\u3000", " ")
    # Remove markdown links [label](url) -> label
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    # Remove bare URLs
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n-—|•·*#")
    if not text:
        return ""

    is_zh = has_cjk(text)
    limit = max_cjk_chars if is_zh else max_en_chars

    if len(text) <= limit:
        return text

    # Prefer stopping at a natural sentence boundary inside the limit if long enough.
    min_sentence = max(22, limit // 2) if is_zh else max(45, limit // 2)
    sentence_ends = [
        m.end()
        for m in re.finditer(r"(?:[。！？]|[.!?](?=\s|$))", text[: limit + 1])
        if m.end() >= min_sentence
    ]
    if sentence_ends:
        return text[: sentence_ends[-1]].strip()

    # Otherwise try stopping cleanly at a clause separator before truncating.
    cut = text[: limit - 1]
    if is_zh:
        clause_matches = list(re.finditer(r"[，、；：]", cut))
        if clause_matches and clause_matches[-1].start() >= int(limit * 0.62):
            cut = cut[: clause_matches[-1].start()]
    else:
        if " " in cut and len(cut) > limit // 2:
            word_cut = cut.rsplit(" ", 1)[0]
            if len(word_cut) >= limit // 2:
                cut = word_cut

    cut = cut.rstrip(" ,，、;；:：-—/|·\"'“‘(")
    return f"{cut}…"


def synthesize_fallback_summary(book: dict[str, Any]) -> str:
    """Build a natural Chinese one-sentence summary when upstream description is absent."""
    source_label = _clean_text(book.get("source_label")) or "热门书榜"
    rank = _parse_positive_int(book.get("rank"))
    genre = _clean_text(book.get("genre_label")) or "精选书目"
    year = _parse_positive_int(book.get("publish_year"))
    editions = _parse_positive_int(book.get("edition_count"))
    author = _clean_text(book.get("author")) or "知名作者"

    rank_part = f"登上{source_label}第 {rank} 名" if rank else f"入选{source_label}"
    if year and editions and editions >= 5:
        return f"{author}代表作，首版于 {year} 年并累计 {editions} 个版本，今日{rank_part}。"
    if year:
        return f"{author}于 {year} 年推出的{genre}关注之作，今日热度攀升并{rank_part}。"
    return f"{author}创作的{genre}热门读物，今日读者关注度飙升，{rank_part}。"


def normalize_genres(raw_genres: Any) -> tuple[list[str], str]:
    """Filter generic 'Books'/'書籍' labels and return (genres_list, display_label)."""
    cleaned: list[str] = []
    if isinstance(raw_genres, list):
        for item in raw_genres:
            name = _clean_text(item.get("name") if isinstance(item, dict) else item)
            if not name or name.lower() in _GENERIC_GENRES:
                continue
            mapped = _GENRE_ZH_MAP.get(name.lower(), name)
            if mapped not in cleaned:
                cleaned.append(mapped)
    selected = cleaned[:2]
    label = " · ".join(selected) if selected else "精选书目"
    return selected, label


def format_rating(
    average_rating: Any,
    rating_count: Any = None,
) -> tuple[float | None, int | None, str]:
    avg = _parse_finite_float(average_rating)
    cnt = _parse_positive_int(rating_count)
    if avg is None or avg <= 0 or avg > 5.0:
        return None, cnt, "热榜新晋"
    rounded = round(avg, 1)
    if cnt is not None and cnt >= 1000:
        cnt_label = f"{cnt / 1000:.1f}K" if cnt < 10000 else f"{cnt / 1000:.0f}K"
        return rounded, cnt, f"★ {rounded:.1f} ({cnt_label})"
    if cnt is not None:
        return rounded, cnt, f"★ {rounded:.1f} ({cnt})"
    return rounded, None, f"★ {rounded:.1f}"


def extract_year(raw: Any) -> int | None:
    if isinstance(raw, int) and 1400 <= raw <= 2100:
        return raw
    if isinstance(raw, str):
        m = _YEAR_RE.search(raw)
        if m:
            return int(m.group(1))
    return None


def normalize_ol_work_id(raw_key: Any) -> str:
    text = _clean_text(raw_key)
    if not text:
        return ""
    m = _OL_WORK_KEY_RE.search(text)
    if m:
        return m.group(1).upper()
    return ""


# ---------------------------------------------------------------------------
# Upstream API fetchers (keyless Apple Books RSS + iTunes Lookup + Open Library)
# ---------------------------------------------------------------------------

def fetch_apple_rss_chart(
    url: str,
    *,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Fetch one Apple Marketing Tools RSS v2 book chart JSON."""
    payload = http_utils.get_json(
        url,
        timeout=timeout,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from Apple RSS {url}, got {type(payload).__name__}")
    feed = payload.get("feed")
    if not isinstance(feed, dict):
        raise ValueError(f"Apple RSS response missing 'feed' object: {url}")
    results = feed.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        raise ValueError(f"Apple RSS response 'feed.results' must be a list: {url}")
    return [item for item in results if isinstance(item, dict)]


def fetch_itunes_lookup(
    book_id: str,
    country: str = "tw",
    *,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Call iTunes Lookup API for a single Apple book ID to enrich metadata & HD cover."""
    bid = _clean_text(str(book_id))
    cc = (_clean_text(country) or "tw").lower()
    if not bid:
        return None
    payload = http_utils.get_json(
        ITUNES_LOOKUP_URL,
        params={"id": bid, "country": cc},
        timeout=timeout,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        return None
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return None
    first = results[0]
    return first if isinstance(first, dict) else None


def fetch_open_library_daily(
    *,
    limit: int = OPEN_LIBRARY_LIMIT,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Fetch Open Library daily trending works (keyless)."""
    payload = http_utils.get_json(
        OPEN_LIBRARY_DAILY_URL,
        params={"limit": int(limit)},
        timeout=timeout,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from Open Library, got {type(payload).__name__}")
    works = payload.get("works")
    if not isinstance(works, list):
        raise ValueError("Open Library trending/daily.json missing 'works' list")
    return [item for item in works if isinstance(item, dict)]


def fetch_open_library_trending_scores(
    *,
    limit: int = OPEN_LIBRARY_LIMIT,
    timeout: float = 15.0,
) -> dict[str, dict[str, Any]]:
    """Optionally query Open Library search.json for ``trending_z_score`` & ratings."""
    payload = http_utils.get_json(
        OPEN_LIBRARY_SEARCH_URL,
        params={
            "q": "ratings_count:[10 TO *]",
            "sort": "trending",
            "limit": int(limit),
            "fields": "key,trending_z_score,ratings_average,ratings_count,first_sentence",
        },
        timeout=timeout,
        max_attempts=2,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        return {}
    docs = payload.get("docs")
    if not isinstance(docs, list):
        return {}
    scores: dict[str, dict[str, Any]] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        olid = normalize_ol_work_id(doc.get("key"))
        if not olid:
            continue
        scores[f"ol:{olid}"] = {
            "trending_z_score": _parse_finite_float(doc.get("trending_z_score")),
            "ratings_average": _parse_finite_float(doc.get("ratings_average")),
            "ratings_count": _parse_positive_int(doc.get("ratings_count")),
            "first_sentence": doc.get("first_sentence"),
        }
    return scores


def fetch_open_library_work(
    olid: str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Optionally fetch an Open Library work JSON for description and subjects."""
    norm = normalize_ol_work_id(olid)
    if not norm:
        return None
    payload = http_utils.get_json(
        OPEN_LIBRARY_WORK_URL.format(olid=norm),
        timeout=timeout,
        max_attempts=2,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Record parsing & enrichment
# ---------------------------------------------------------------------------

def parse_apple_rss_entry(
    raw: dict[str, Any],
    *,
    chart_meta: dict[str, Any],
    chart_rank: int,
) -> dict[str, Any]:
    """Normalize one Apple Books RSS entry into the shared candidate schema."""
    if not isinstance(raw, dict):
        raise ValueError("Apple RSS entry must be an object")
    if is_explicit_entry(raw):
        raise ValueError("Filtered explicit Apple Books entry")

    raw_id = _clean_text(str(raw.get("id") or ""))
    if not raw_id:
        raise ValueError("Apple RSS entry missing id")

    title = _clean_text(raw.get("name"))
    if not is_valid_book_title(title):
        raise ValueError(f"Apple book {raw_id} has invalid title: {title!r}")

    author = _clean_text(raw.get("artistName"))
    if not author:
        raise ValueError(f"Apple book {raw_id} ({title}) missing artistName")

    cover_url = upgrade_apple_cover_url(raw.get("artworkUrl100"))
    validate_cover_url_format(cover_url, source_family="apple")

    genres, genre_label = normalize_genres(raw.get("genres"))
    publish_year = extract_year(raw.get("releaseDate"))
    is_zh = has_cjk(title) or has_cjk(author) or bool(chart_meta.get("is_chinese_chart"))

    return {
        "book_id": f"apple:{raw_id}",
        "raw_id": raw_id,
        "source_family": "apple",
        "source_chart": str(chart_meta["key"]),
        "source_label": str(chart_meta["label_zh"]),
        "source_short_label": str(chart_meta["short_label"]),
        "country": str(chart_meta["country"]),
        "chart_rank": int(chart_rank),
        "priority_weight": float(chart_meta["priority_weight"]),
        "is_chinese": is_zh,
        "is_cjk_title": has_cjk(title),
        "title": title,
        "short_title": shorten_title(title),
        "author": author,
        "cover_image_url": cover_url,
        "genres": genres,
        "genre_label": genre_label,
        "publish_year": publish_year,
        "average_rating": None,
        "rating_count": None,
        "rating_label": "热榜新晋",
        "trending_z_score": None,
        "edition_count": None,
        "summary": "",
        "store_url": _clean_text(raw.get("url")),
        "charts_appeared": [str(chart_meta["key"])],
    }


def parse_open_library_work(
    raw: dict[str, Any],
    *,
    chart_rank: int,
    search_enrichment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one Open Library trending/daily.json work into the shared candidate schema."""
    if not isinstance(raw, dict):
        raise ValueError("Open Library work must be an object")

    olid = normalize_ol_work_id(raw.get("key"))
    if not olid:
        raise ValueError(f"Open Library work missing valid key: {raw.get('key')!r}")

    title = _clean_text(raw.get("title"))
    if not is_valid_book_title(title):
        raise ValueError(f"Open Library work {olid} has invalid title: {title!r}")

    raw_authors = raw.get("author_name")
    authors: list[str] = []
    if isinstance(raw_authors, list):
        for a in raw_authors:
            cleaned_a = _clean_text(a)
            if cleaned_a and cleaned_a not in authors:
                authors.append(cleaned_a)
    elif isinstance(raw_authors, str) and raw_authors.strip():
        authors.append(_clean_text(raw_authors))
    author = " / ".join(authors[:2])
    if not author:
        raise ValueError(f"Open Library work {olid} ({title}) missing author_name")

    cover_i = _parse_positive_int(raw.get("cover_i"))
    if cover_i is None:
        raise ValueError(f"Open Library work {olid} ({title}) missing cover_i")
    cover_url = build_open_library_cover_url(cover_i)
    validate_cover_url_format(cover_url, source_family="open_library")

    extra = search_enrichment or {}
    z_score = _parse_finite_float(
        raw.get("trending_z_score") if raw.get("trending_z_score") is not None else extra.get("trending_z_score")
    )
    avg_rating, rating_count, rating_label = format_rating(
        raw.get("ratings_average") if raw.get("ratings_average") is not None else extra.get("ratings_average"),
        raw.get("ratings_count") if raw.get("ratings_count") is not None else extra.get("ratings_count"),
    )
    first_sentence_raw = extra.get("first_sentence")
    if isinstance(first_sentence_raw, list) and first_sentence_raw:
        first_sentence_raw = first_sentence_raw[0]
    initial_summary = clean_summary_text(raw.get("description") or first_sentence_raw)

    genres, genre_label = normalize_genres(raw.get("subject") or raw.get("subjects"))
    if genre_label == "精选书目":
        genre_label = "全球热读"

    return {
        "book_id": f"ol:{olid}",
        "raw_id": olid,
        "source_family": "open_library",
        "source_chart": "open_library_daily",
        "source_label": "Open Library 全球热读榜",
        "source_short_label": "全球热读榜",
        "country": "global",
        "chart_rank": int(chart_rank),
        "priority_weight": 0.78,
        "is_chinese": has_cjk(title),
        "is_cjk_title": has_cjk(title),
        "title": title,
        "short_title": shorten_title(title),
        "author": author,
        "cover_i": cover_i,
        "cover_image_url": cover_url,
        "genres": genres,
        "genre_label": genre_label,
        "publish_year": extract_year(raw.get("first_publish_year")),
        "average_rating": avg_rating,
        "rating_count": rating_count,
        "rating_label": rating_label,
        "trending_z_score": round(z_score, 2) if z_score is not None else None,
        "edition_count": _parse_positive_int(raw.get("edition_count")),
        "summary": initial_summary,
        "store_url": f"https://openlibrary.org/works/{olid}",
        "charts_appeared": ["open_library_daily"],
    }


def enrich_apple_candidate(
    candidate: dict[str, Any],
    *,
    lookup_fn: AppleLookupFn | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Enrich an Apple Books candidate using iTunes Lookup (description, rating, genres, 600x600bb)."""
    enriched = dict(candidate)
    if lookup_fn is None:
        if not enriched.get("summary"):
            enriched["summary"] = synthesize_fallback_summary(enriched)
        return enriched

    try:
        info = lookup_fn(str(enriched["raw_id"]), str(enriched.get("country") or "tw"))
    except Exception as exc:
        if errors is not None:
            errors.append(f"itunes_lookup({enriched['book_id']}): {exc}")
        info = None

    if isinstance(info, dict):
        lookup_art = upgrade_apple_cover_url(info.get("artworkUrl100") or info.get("artworkUrl60"))
        if lookup_art:
            try:
                enriched["cover_image_url"] = validate_cover_url_format(lookup_art, source_family="apple")
            except ValueError:
                pass

        desc = clean_summary_text(info.get("description"))
        if desc:
            enriched["summary"] = desc

        avg_rating, rating_count, rating_label = format_rating(
            info.get("averageUserRating"),
            info.get("userRatingCount"),
        )
        if avg_rating is not None:
            enriched["average_rating"] = avg_rating
            enriched["rating_count"] = rating_count
            enriched["rating_label"] = rating_label

        genres, genre_label = normalize_genres(info.get("genres"))
        if genres:
            enriched["genres"] = genres
            enriched["genre_label"] = genre_label

        release_year = extract_year(info.get("releaseDate"))
        if release_year is not None:
            enriched["publish_year"] = release_year

        if _clean_text(info.get("trackName")) and is_valid_book_title(info["trackName"]):
            enriched["title"] = _clean_text(info["trackName"])
            enriched["short_title"] = shorten_title(enriched["title"])
        if _clean_text(info.get("artistName")):
            enriched["author"] = _clean_text(info["artistName"])

    if not _clean_text(enriched.get("summary")):
        enriched["summary"] = synthesize_fallback_summary(enriched)
    return enriched


def enrich_open_library_candidate(
    candidate: dict[str, Any],
    *,
    ol_work_fn: OpenLibraryWorkFn | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Optionally enrich an Open Library work candidate with description and subjects."""
    enriched = dict(candidate)
    if ol_work_fn is not None and not _clean_text(enriched.get("summary")):
        try:
            work_info = ol_work_fn(str(enriched["raw_id"]))
        except Exception as exc:
            if errors is not None:
                errors.append(f"open_library_work({enriched['book_id']}): {exc}")
            work_info = None
        if isinstance(work_info, dict):
            desc = clean_summary_text(work_info.get("description"))
            if desc:
                enriched["summary"] = desc
            if not enriched.get("genres"):
                genres, genre_label = normalize_genres(work_info.get("subjects"))
                if genres:
                    enriched["genres"] = genres
                    enriched["genre_label"] = genre_label

    if not _clean_text(enriched.get("summary")):
        enriched["summary"] = synthesize_fallback_summary(enriched)
    return enriched


# ---------------------------------------------------------------------------
# HistoryStore helpers: 180-day dedup & daily snapshot rank diff
# ---------------------------------------------------------------------------

def _snapshot_date_from_key(raw_key: str) -> date | None:
    key = (raw_key or "").strip()
    if key.startswith(SNAPSHOT_KEY_PREFIX):
        date_part = key[len(SNAPSHOT_KEY_PREFIX) :]
    elif _ISO_DATE_RE.fullmatch(key):
        date_part = key
    else:
        return None
    if not _ISO_DATE_RE.fullmatch(date_part):
        return None
    try:
        return date.fromisoformat(date_part)
    except ValueError:
        return None


def _extract_ranks_from_entry(entry: Any) -> dict[str, int]:
    if not isinstance(entry, dict):
        return {}
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else entry
    if not isinstance(meta, dict):
        return {}
    raw_ranks = meta.get("ranks")
    ranks: dict[str, int] = {}
    if isinstance(raw_ranks, dict):
        for raw_id, raw_rank in raw_ranks.items():
            key = str(raw_id).strip()
            val = _parse_positive_int(raw_rank)
            if key and val is not None:
                ranks[key] = val
    return ranks


def extract_seen_book_ids(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    now: datetime | None = None,
    ttl_days: int = HISTORY_TTL_DAYS,
) -> set[str]:
    """Return book IDs recommended within the last ``ttl_days`` (180 days) before ``current_date``."""
    if not isinstance(history_data, dict):
        return set()
    normalized = history_store._normalize_history(history_data, CHANNEL_SLUG)
    ref_now = (
        now.astimezone(timezone.utc)
        if now is not None and now.tzinfo is not None
        else (
            now.replace(tzinfo=timezone.utc)
            if now is not None
            else datetime.fromisoformat(f"{current_date}T23:59:59+00:00")
        )
    )
    history_store.prune_entries(normalized, ttl_days=ttl_days, now=ref_now)

    seen: set[str] = set()
    for raw_key, entry in normalized["entries"].items():
        key = str(raw_key).strip()
        if not key or _snapshot_date_from_key(key) is not None:
            continue
        if isinstance(entry, dict):
            meta = entry.get("meta")
            if isinstance(meta, dict):
                if meta.get("kind") == "snapshot":
                    continue
                # Same-day rerun stays idempotent: do not self-exclude today's own pick.
                if str(meta.get("market_date") or "").strip() == current_date:
                    continue
        seen.add(key)
    return seen


def extract_previous_ranks(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
) -> tuple[str | None, dict[str, int]]:
    """Find the most recent chart rank snapshot strictly before ``current_date``."""
    if not isinstance(history_data, dict):
        return None, {}
    entries = history_data.get("entries")
    if not isinstance(entries, dict) or not entries:
        return None, {}

    target_day = date.fromisoformat(current_date)
    candidates: list[tuple[date, str, dict[str, int]]] = []
    for raw_key, entry in entries.items():
        entry_day = _snapshot_date_from_key(str(raw_key))
        if entry_day is None or entry_day >= target_day:
            continue
        ranks = _extract_ranks_from_entry(entry)
        if ranks:
            candidates.append((entry_day, entry_day.isoformat(), ranks))

    if not candidates:
        return None, {}
    candidates.sort(key=lambda item: item[0], reverse=True)
    _day, prev_date, prev_ranks = candidates[0]
    return prev_date, prev_ranks


def extract_weekly_appearances(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    window_days: int = 7,
) -> dict[str, dict[str, Any]]:
    """Aggregate the past ``window_days`` snapshots for Sunday's Weekly Top 5 ranking."""
    if not isinstance(history_data, dict):
        return {}
    entries = history_data.get("entries")
    if not isinstance(entries, dict) or not entries:
        return {}

    target_day = date.fromisoformat(current_date)
    min_day = target_day - timedelta(days=max(1, window_days - 1))
    stats: dict[str, dict[str, Any]] = {}

    for raw_key, entry in entries.items():
        entry_day = _snapshot_date_from_key(str(raw_key))
        if entry_day is None or entry_day < min_day or entry_day >= target_day:
            continue
        ranks = _extract_ranks_from_entry(entry)
        for book_id, rank in ranks.items():
            rec = stats.setdefault(book_id, {"days": 0, "best_rank": rank, "rank_sum": 0})
            rec["days"] += 1
            rec["best_rank"] = min(rec["best_rank"], rank)
            rec["rank_sum"] += rank
    return stats


def compute_rank_delta(
    book_id: str,
    current_rank: int,
    previous_ranks: dict[str, int] | None,
) -> tuple[int | None, int | None, str, str]:
    """Compute 24h rank movement: ``(prev_rank, rank_delta, delta_label, delta_direction)``."""
    key = (book_id or "").strip()
    if not previous_ranks or key not in previous_ranks:
        return None, None, "NEW", "new"
    prev_rank = int(previous_ranks[key])
    delta = prev_rank - int(current_rank)
    if delta > 0:
        return prev_rank, delta, f"▲ +{delta}", "up"
    if delta < 0:
        return prev_rank, delta, f"▼ {delta}", "down"
    return prev_rank, 0, "—", "flat"


# ---------------------------------------------------------------------------
# Schedule mode, candidate scoring, selection & fail-closed quality gate
# ---------------------------------------------------------------------------

def resolve_mode(market_date: str, mode_arg: str = "auto") -> str:
    cleaned = (mode_arg or "auto").strip().lower()
    if cleaned in {"daily", "weekday", MODE_DAILY}:
        return MODE_DAILY
    if cleaned in {"sunday", "weekly", "top5", MODE_WEEKLY_TOP5}:
        return MODE_WEEKLY_TOP5
    if cleaned != "auto":
        raise ValueError(f"Unsupported mode: {mode_arg!r} (expected auto, daily, or sunday)")
    day = date.fromisoformat(market_date)
    return MODE_WEEKLY_TOP5 if day.isoweekday() == 7 else MODE_DAILY


def _merge_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate candidates across charts by book_id and normalized (title, author)."""
    by_id: dict[str, dict[str, Any]] = {}
    by_fp: dict[str, str] = {}

    ordered = sorted(
        candidates,
        key=lambda c: (-float(c.get("priority_weight", 0.5)), int(c.get("chart_rank", 99)), str(c["book_id"])),
    )

    for item in ordered:
        bid = str(item["book_id"])
        fp = normalize_book_dedup_key(str(item["title"]), str(item["author"]))

        if bid in by_id:
            existing = by_id[bid]
            for ch in item.get("charts_appeared") or []:
                if ch not in existing["charts_appeared"]:
                    existing["charts_appeared"].append(ch)
            if int(item["chart_rank"]) < int(existing["chart_rank"]):
                existing["chart_rank"] = int(item["chart_rank"])
            continue

        if fp and fp in by_fp:
            existing = by_id[by_fp[fp]]
            for ch in item.get("charts_appeared") or []:
                if ch not in existing["charts_appeared"]:
                    existing["charts_appeared"].append(ch)
            if existing.get("trending_z_score") is None and item.get("trending_z_score") is not None:
                existing["trending_z_score"] = item["trending_z_score"]
            continue

        copy_item = dict(item)
        copy_item["charts_appeared"] = list(item.get("charts_appeared") or [item["source_chart"]])
        by_id[bid] = copy_item
        if fp:
            by_fp[fp] = bid

    return list(by_id.values())


def _score_daily_candidate(item: dict[str, Any]) -> float:
    """Compute Monday–Saturday 'Today's #1 Rising Book' selection priority score."""
    rank = max(1, min(30, int(item.get("chart_rank") or 25)))
    weight = float(item.get("priority_weight") or 0.75)

    # Strong base score from chart rank & source priority (Chinese Apple Books primary).
    score = weight * 100.0 + (26 - rank) * 2.6
    if item.get("is_cjk_title"):
        score += 18.0
    elif item.get("is_chinese"):
        score += 6.0

    # Reward sharp 24h rank climbs vs yesterday's snapshot.
    rank_delta = item.get("rank_delta")
    if isinstance(rank_delta, int) and rank_delta > 0:
        score += min(rank_delta, 15) * 4.5
    elif item.get("delta_direction") == "new" and rank <= 10:
        score += 8.0
    elif isinstance(rank_delta, int) and rank_delta < 0:
        score -= min(abs(rank_delta), 10) * 1.2

    # Optional Open Library trending z-score boost.
    z_score = _parse_finite_float(item.get("trending_z_score"))
    if z_score is not None and z_score > 0:
        score += min(z_score, 10.0) * 3.0

    # Cross-chart confirmation (e.g. TW + HK or Apple + Open Library).
    charts_count = len(item.get("charts_appeared") or [])
    if charts_count > 1:
        score += min(charts_count - 1, 3) * 6.0

    return round(score, 2)


def _score_weekly_candidate(
    item: dict[str, Any],
    weekly_stats: dict[str, dict[str, Any]],
) -> float:
    """Compute Sunday 'Weekly Top 5 Books' score combining live rank and 7-day presence."""
    base = _score_daily_candidate(item)
    hist = weekly_stats.get(str(item["book_id"]))
    if hist:
        days = int(hist.get("days") or 0)
        best_rank = int(hist.get("best_rank") or 25)
        base += min(days, 6) * 5.0 + max(0, 15 - best_rank) * 1.2
    return round(base, 2)


def _build_chart_badge(book: dict[str, Any]) -> str:
    source_short = _clean_text(book.get("source_short_label")) or _clean_text(book.get("source_label")) or "热读榜"
    chart_rank = int(book.get("chart_rank") or book.get("rank") or 1)
    delta_label = _clean_text(book.get("delta_label"))
    if delta_label and delta_label != "—":
        return f"{source_short} #{chart_rank} · {delta_label}"
    return f"{source_short} #{chart_rank}"


def validate_quality_gate(
    books: list[dict[str, Any]],
    *,
    mode: str,
    fetched_count: int = 0,
    dedup_skipped_count: int = 0,
    cover_fallback_count: int = 0,
    skipped_covers: list[dict[str, str]] | None = None,
    malformed_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed quality gate verifying required book count, metadata, and verified HD covers."""
    if mode not in VALID_MODES:
        raise RuntimeError(f"Quality gate failed: invalid mode {mode!r}")

    min_required = 1 if mode == MODE_DAILY else TOP5_COUNT
    if len(books) < min_required:
        raise RuntimeError(
            f"Quality gate failed for mode={mode}: only {len(books)} valid book(s) survived "
            f"(minimum required: {min_required}, fetched: {fetched_count}, "
            f"dedup_skipped: {dedup_skipped_count}, cover_404_fallbacks: {cover_fallback_count})"
        )

    seen_ids: set[str] = set()
    for idx, book in enumerate(books, start=1):
        bid = _clean_text(book.get("book_id"))
        if not bid or bid in seen_ids:
            raise RuntimeError(f"Quality gate failed: book #{idx} has invalid or duplicate book_id {bid!r}")
        seen_ids.add(bid)

        title = _clean_text(book.get("title"))
        if not is_valid_book_title(title):
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) has invalid title")

        author = _clean_text(book.get("author"))
        if not author:
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) missing author")

        source_label = _clean_text(book.get("source_label"))
        if not source_label:
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) missing source_label")

        if book.get("cover_verified") is not True:
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) cover not verified accessible")

        try:
            validate_cover_url_format(
                book.get("cover_image_url"),
                source_family=str(book.get("source_family") or ""),
            )
        except ValueError as exc:
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) invalid cover URL: {exc}") from exc

        if not _clean_text(book.get("summary")):
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) missing summary")

        if book.get("delta_direction") not in {"up", "down", "flat", "new"} or not _clean_text(
            book.get("delta_label")
        ):
            raise RuntimeError(f"Quality gate failed: book #{idx} ({bid}) missing valid rank delta")

    return {
        "status": "pass",
        "mode": mode,
        "selected_count": len(books),
        "minimum_required": min_required,
        "fetched_count": fetched_count,
        "dedup_skipped_count": dedup_skipped_count,
        "cover_fallback_count": cover_fallback_count,
        "skipped_covers": list(skipped_covers or [])[:15],
        "malformed_count": len(malformed_errors or []),
        "malformed_errors": list(malformed_errors or [])[:10],
    }


def _select_verified_books(
    ranked_candidates: list[dict[str, Any]],
    *,
    target_count: int,
    lookup_fn: AppleLookupFn | None,
    ol_work_fn: OpenLibraryWorkFn | None,
    cover_checker: CoverChecker,
    errors: list[str],
    prefer_balanced_weekly: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Enrich and verify cover accessibility, automatically falling through on 404/broken covers."""
    selected: list[dict[str, Any]] = []
    skipped_covers: list[dict[str, str]] = []
    selected_ids: set[str] = set()

    def _try_accept(cand: dict[str, Any]) -> bool:
        bid = str(cand["book_id"])
        if bid in selected_ids:
            return False
        if cand["source_family"] == "apple":
            enriched = enrich_apple_candidate(cand, lookup_fn=lookup_fn, errors=errors)
        else:
            enriched = enrich_open_library_candidate(cand, ol_work_fn=ol_work_fn, errors=errors)

        cover_url = str(enriched.get("cover_image_url") or "")
        ok, detail = cover_checker(cover_url)
        if not ok:
            skipped_covers.append(
                {
                    "book_id": bid,
                    "title": str(enriched.get("title") or ""),
                    "cover_image_url": cover_url,
                    "reason": detail,
                }
            )
            return False

        enriched["cover_verified"] = True
        enriched["cover_verification"] = detail
        enriched["rank"] = len(selected) + 1
        enriched["chart_badge"] = _build_chart_badge(enriched)
        selected.append(enriched)
        selected_ids.add(bid)
        return True

    if prefer_balanced_weekly and target_count >= 5:
        # Sunday Top 5: aim for a curated mix (up to 3 Chinese books + up to 2 global books,
        # then backfill from remaining highest-ranked candidates so we always hit 5 if available).
        zh_pool = [c for c in ranked_candidates if c.get("is_chinese")]
        global_pool = [c for c in ranked_candidates if not c.get("is_chinese")]

        zh_taken = 0
        for cand in zh_pool:
            if zh_taken >= 3 or len(selected) >= target_count:
                break
            if _try_accept(cand):
                zh_taken += 1

        global_taken = 0
        for cand in global_pool:
            if global_taken >= 2 or len(selected) >= target_count:
                break
            if _try_accept(cand):
                global_taken += 1

        for cand in ranked_candidates:
            if len(selected) >= target_count:
                break
            _try_accept(cand)

        # Re-rank selected Top 5 by selection_score descending for clean #1..#5 display.
        selected.sort(
            key=lambda b: (-float(b.get("selection_score", 0.0)), int(b.get("chart_rank", 99)), str(b["book_id"]))
        )
        for rank, book in enumerate(selected, start=1):
            book["rank"] = rank
            book["chart_badge"] = _build_chart_badge(book)
    else:
        for cand in ranked_candidates:
            if len(selected) >= target_count:
                break
            _try_accept(cand)

    return selected, skipped_covers


def build_daily_payload(
    *,
    apple_feeds_data: dict[str, list[dict[str, Any]]] | None = None,
    open_library_works: list[dict[str, Any]] | None = None,
    open_library_scores: dict[str, dict[str, Any]] | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    mode_arg: str = "auto",
    source_mode: str = "live",
    lookup_fn: AppleLookupFn | None = None,
    ol_work_fn: OpenLibraryWorkFn | None = None,
    cover_checker: CoverChecker = verify_cover_accessible,
    upstream_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Aggregate dual book sources, apply 180d dedup/Sunday mode, verify covers, and build JSON."""
    current_dt = (
        datetime.now(CHANNEL_TZ)
        if now is None
        else (now.replace(tzinfo=CHANNEL_TZ) if now.tzinfo is None else now.astimezone(CHANNEL_TZ))
    )
    market_date = current_dt.date().isoformat()
    weekday_num = current_dt.isoweekday()
    weekday_zh = f"周{WEEKDAYS_ZH[weekday_num - 1]}"
    mode = resolve_mode(market_date, mode_arg)

    errors: list[str] = list(upstream_errors or [])
    malformed_errors: list[str] = []
    raw_candidates: list[dict[str, Any]] = []
    fetched_count = 0

    chart_meta_map = {cfg["key"]: cfg for cfg in APPLE_CHART_FEEDS}
    apple_feeds_dict = apple_feeds_data or {}

    for cfg in APPLE_CHART_FEEDS:
        key = cfg["key"]
        entries = apple_feeds_dict.get(key) or []
        fetched_count += len(entries)
        for rank, raw in enumerate(entries, start=1):
            try:
                raw_candidates.append(parse_apple_rss_entry(raw, chart_meta=cfg, chart_rank=rank))
            except (ValueError, KeyError, TypeError) as exc:
                malformed_errors.append(f"{key}#{rank}: {exc}")

    # Support any extra custom Apple chart key passed in tests.
    for extra_key, entries in apple_feeds_dict.items():
        if extra_key in chart_meta_map:
            continue
        fallback_meta = {
            "key": extra_key,
            "country": "tw",
            "chart": "top-paid",
            "label_zh": "Apple Books 畅销榜",
            "short_label": "畅销榜",
            "is_chinese_chart": True,
            "priority_weight": 0.90,
        }
        fetched_count += len(entries or [])
        for rank, raw in enumerate(entries or [], start=1):
            try:
                raw_candidates.append(parse_apple_rss_entry(raw, chart_meta=fallback_meta, chart_rank=rank))
            except (ValueError, KeyError, TypeError) as exc:
                malformed_errors.append(f"{extra_key}#{rank}: {exc}")

    ol_works = open_library_works or []
    ol_scores = open_library_scores or {}
    fetched_count += len(ol_works)
    for rank, raw in enumerate(ol_works, start=1):
        olid = normalize_ol_work_id(raw.get("key") if isinstance(raw, dict) else "")
        extra_score = ol_scores.get(f"ol:{olid}") if olid else None
        try:
            raw_candidates.append(
                parse_open_library_work(raw, chart_rank=rank, search_enrichment=extra_score)
            )
        except (ValueError, KeyError, TypeError) as exc:
            malformed_errors.append(f"open_library#{rank}: {exc}")

    merged = _merge_candidates(raw_candidates)
    prev_date, prev_ranks = extract_previous_ranks(history_data, current_date=market_date)
    weekly_stats = extract_weekly_appearances(history_data, current_date=market_date)

    # Compute chart rank deltas vs yesterday's snapshot and build today's snapshot map.
    for cand in merged:
        prev_rank, rank_delta, delta_label, delta_direction = compute_rank_delta(
            cand["book_id"],
            int(cand["chart_rank"]),
            prev_ranks,
        )
        cand["previous_rank"] = prev_rank
        cand["rank_delta"] = rank_delta
        cand["delta_label"] = delta_label
        cand["delta_direction"] = delta_direction
        cand["weekly_days"] = int((weekly_stats.get(cand["book_id"]) or {}).get("days", 0))

    snapshot_ranks: dict[str, int] = {
        cand["book_id"]: int(cand["chart_rank"]) for cand in merged
    }

    seen_book_ids = extract_seen_book_ids(
        history_data,
        current_date=market_date,
        now=current_dt.astimezone(timezone.utc),
        ttl_days=HISTORY_TTL_DAYS,
    )

    dedup_skipped_count = 0
    if mode == MODE_DAILY:
        eligible: list[dict[str, Any]] = []
        for cand in merged:
            if cand["book_id"] in seen_book_ids:
                dedup_skipped_count += 1
                continue
            cand["selection_score"] = _score_daily_candidate(cand)
            eligible.append(cand)
        eligible.sort(
            key=lambda c: (-float(c["selection_score"]), int(c["chart_rank"]), str(c["book_id"]))
        )
        selected_books, skipped_covers = _select_verified_books(
            eligible,
            target_count=1,
            lookup_fn=lookup_fn,
            ol_work_fn=ol_work_fn,
            cover_checker=cover_checker,
            errors=errors,
            prefer_balanced_weekly=False,
        )
    else:
        for cand in merged:
            cand["selection_score"] = _score_weekly_candidate(cand, weekly_stats)
        ranked_weekly = sorted(
            merged,
            key=lambda c: (-float(c["selection_score"]), int(c["chart_rank"]), str(c["book_id"])),
        )
        selected_books, skipped_covers = _select_verified_books(
            ranked_weekly,
            target_count=TOP5_COUNT,
            lookup_fn=lookup_fn,
            ol_work_fn=ol_work_fn,
            cover_checker=cover_checker,
            errors=errors,
            prefer_balanced_weekly=True,
        )

    quality_gate = validate_quality_gate(
        selected_books,
        mode=mode,
        fetched_count=fetched_count,
        dedup_skipped_count=dedup_skipped_count,
        cover_fallback_count=len(skipped_covers),
        skipped_covers=skipped_covers,
        malformed_errors=malformed_errors,
    )

    featured_book = selected_books[0]
    if mode == MODE_DAILY:
        mode_label = "今日飙升 1 本书"
        board_title = "今日飙升好书推荐"
        history_record_ids = [featured_book["book_id"]]
    else:
        mode_label = "本周热门书单 Top 5"
        board_title = "本周热门书单 TOP 5"
        history_record_ids = []

    climbers = [b for b in selected_books if (b.get("rank_delta") or 0) > 0]
    biggest_mover = (
        max(climbers, key=lambda b: (int(b["rank_delta"]), -int(b["rank"])))
        if climbers
        else next((b for b in selected_books if b.get("delta_direction") == "new"), featured_book)
    )
    highest_rated = max(
        selected_books,
        key=lambda b: (
            float(b["average_rating"]) if b.get("average_rating") is not None else -1.0,
            -int(b["rank"]),
        ),
    )

    apple_valid_count = sum(1 for c in merged if c["source_family"] == "apple")
    ol_valid_count = sum(1 for c in merged if c["source_family"] == "open_library")

    return {
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "mode": mode,
        "mode_label": mode_label,
        "board_title": board_title,
        "market_date": market_date,
        "weekday": weekday_num,
        "weekday_zh": weekday_zh,
        "previous_snapshot_date": prev_date,
        "has_previous_snapshot": prev_date is not None,
        "dedup_window_days": HISTORY_TTL_DAYS,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "featured_book": featured_book,
        "books": selected_books,
        "snapshot_ranks": snapshot_ranks,
        "history_record_ids": history_record_ids,
        "summary": {
            "mode": mode,
            "selected_count": len(selected_books),
            "featured_book_id": featured_book["book_id"],
            "featured_title": featured_book["title"],
            "biggest_mover_id": biggest_mover["book_id"],
            "highest_rated_id": highest_rated["book_id"],
            "apple_candidates": apple_valid_count,
            "open_library_candidates": ol_valid_count,
            "total_merged_candidates": len(merged),
            "dedup_seen_count": len(seen_book_ids),
            "dedup_skipped_count": dedup_skipped_count,
            "cover_fallback_count": len(skipped_covers),
        },
        "quality_gate": quality_gate,
        "errors": errors,
    }


def fetch_live_sources() -> tuple[
    dict[str, list[dict[str, Any]]],
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    list[str],
]:
    """Fetch live Apple Books RSS charts + Open Library trending feeds (all keyless)."""
    apple_feeds: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []

    for cfg in APPLE_CHART_FEEDS:
        key = cfg["key"]
        try:
            apple_feeds[key] = fetch_apple_rss_chart(cfg["url"])
        except Exception as exc:
            errors.append(f"apple_rss({key}): {exc}")
            apple_feeds[key] = []

    ol_works: list[dict[str, Any]] = []
    try:
        ol_works = fetch_open_library_daily(limit=OPEN_LIBRARY_LIMIT)
    except Exception as exc:
        errors.append(f"open_library_daily: {exc}")

    ol_scores: dict[str, dict[str, Any]] = {}
    if ol_works:
        try:
            ol_scores = fetch_open_library_trending_scores(limit=OPEN_LIBRARY_LIMIT)
        except Exception as exc:
            # Optional enrichment: never block publication if Open Library search is busy.
            errors.append(f"open_library_search_optional: {exc}")

    return apple_feeds, ol_works, ol_scores, errors


# ---------------------------------------------------------------------------
# HistoryStore integration (history/daily-book.json, 180-day TTL)
# ---------------------------------------------------------------------------

def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load persisted 180-day dedup & daily snapshot history from local file or HistoryStore."""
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
    return active_store.load(now=now, prune=True)


def save_history_snapshot(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically record today's chart snapshot and recommended book ID into ``history/daily-book.json``."""
    market_date = str(payload["market_date"])
    mode = str(payload["mode"])
    snapshot_key = f"{SNAPSHOT_KEY_PREFIX}{market_date}"
    snapshot_meta = {
        "kind": "snapshot",
        "market_date": market_date,
        "mode": mode,
        "ranks": dict(payload.get("snapshot_ranks") or {}),
        "selected_ids": [str(b["book_id"]) for b in (payload.get("books") or [])],
    }

    item_ids: list[str] = [snapshot_key]
    meta_by_id: dict[str, dict[str, Any]] = {snapshot_key: snapshot_meta}

    for rec_id in payload.get("history_record_ids") or []:
        cleaned_id = _clean_text(str(rec_id))
        if not cleaned_id or cleaned_id in meta_by_id:
            continue
        matched = next(
            (b for b in (payload.get("books") or []) if str(b.get("book_id")) == cleaned_id),
            payload.get("featured_book") or {},
        )
        item_ids.append(cleaned_id)
        meta_by_id[cleaned_id] = {
            "kind": "recommended",
            "market_date": market_date,
            "title": str(matched.get("title") or ""),
            "author": str(matched.get("author") or ""),
            "source_chart": str(matched.get("source_chart") or ""),
        }

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    timestamp = ref_now.isoformat(timespec="seconds")

    if history_file is not None:
        existing = load_history(history_file=history_file, now=ref_now)
        history_store.prune_entries(existing, ttl_days=HISTORY_TTL_DAYS, now=ref_now)
        for item_id in item_ids:
            existing["entries"][item_id] = {
                "recorded_at": timestamp,
                "meta": meta_by_id[item_id],
            }
        existing["updated_at"] = timestamp
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return existing

    active_store = store or history_store.HistoryStore(
        CHANNEL_SLUG,
        ttl_days=HISTORY_TTL_DAYS,
    )
    return active_store.record(
        item_ids,
        meta_by_id=meta_by_id,
        message=f"Record daily-book ({mode}) history & snapshot for {market_date}",
        now=ref_now,
    )


# ---------------------------------------------------------------------------
# Offline synthetic demo fixture (with vintage literary hardcover SVG covers)
# ---------------------------------------------------------------------------

def _demo_book_cover_svg_data_uri(
    title: str,
    author: str,
    primary: str,
    secondary: str,
    gold: str,
    edition_tag: str,
) -> str:
    """Create a rich 480x680 vintage hardcover book SVG portrait encoded as a data URI."""
    is_cjk = has_cjk(title)
    safe_title = html.escape(title[:16] if is_cjk else title[:24])
    title_font_size = 44 if (is_cjk or len(safe_title) <= 13) else 32
    safe_author = html.escape(author[:22])
    safe_tag = html.escape(edition_tag[:18])
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="480" height="680" viewBox="0 0 480 680">
  <defs>
    <linearGradient id="cloth" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="{primary}"/>
      <stop offset="56%" stop-color="{secondary}"/>
      <stop offset="100%" stop-color="#110c09"/>
    </linearGradient>
    <linearGradient id="spine" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0%" stop-color="#000000" stop-opacity="0.45"/>
      <stop offset="4%" stop-color="#fff4d6" stop-opacity="0.22"/>
      <stop offset="8%" stop-color="#000000" stop-opacity="0.18"/>
      <stop offset="14%" stop-color="#000000" stop-opacity="0"/>
    </linearGradient>
    <radialGradient id="lamp" cx="50%" cy="32%" r="55%">
      <stop offset="0%" stop-color="{gold}" stop-opacity="0.26"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="480" height="680" fill="url(#cloth)"/>
  <rect width="480" height="680" fill="url(#lamp)"/>
  <rect width="480" height="680" fill="url(#spine)"/>
  <rect x="28" y="28" width="424" height="624" rx="8" fill="none" stroke="{gold}" stroke-width="2.5" stroke-opacity="0.82"/>
  <rect x="40" y="40" width="400" height="600" rx="4" fill="none" stroke="{gold}" stroke-width="1" stroke-opacity="0.45"/>
  <g stroke="{gold}" stroke-width="1.6" fill="none" stroke-opacity="0.72">
    <circle cx="240" cy="390" r="98"/>
    <circle cx="240" cy="390" r="76" stroke-dasharray="6 6"/>
    <polygon points="240,308 308,390 240,472 172,390" stroke-opacity="0.65"/>
    <line x1="120" y1="246" x2="360" y2="246" stroke-opacity="0.5"/>
    <line x1="140" y1="538" x2="340" y2="538" stroke-opacity="0.5"/>
  </g>
  <circle cx="240" cy="390" r="14" fill="{gold}" fill-opacity="0.86"/>
  <text x="240" y="96" text-anchor="middle" fill="{gold}" font-family="Noto Serif CJK SC, Georgia, serif" font-size="18" letter-spacing="4">{safe_tag}</text>
  <text x="240" y="182" text-anchor="middle" fill="#f8f0df" font-family="Noto Serif CJK SC, Georgia, serif" font-weight="700" font-size="{title_font_size}" letter-spacing="1.5">{safe_title}</text>
  <text x="240" y="226" text-anchor="middle" fill="#e6d3ad" font-family="Noto Serif CJK SC, Georgia, serif" font-size="22" letter-spacing="2">{safe_author}</text>
  <text x="240" y="592" text-anchor="middle" fill="{gold}" fill-opacity="0.88" font-family="Georgia, serif" font-size="17" letter-spacing="4">EX LIBRIS · DAILY BOOK</text>
</svg>"""
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def demo_fixture_data() -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """Deterministic offline dual-source fixture (Apple Books TW/HK + iTunes Lookup + Open Library)."""
    covers = {
        "tw_1": _demo_book_cover_svg_data_uri("置身事内", "兰小欢", "#1b3a2f", "#0f221b", "#e3be74", "经典社科 · 畅销"),
        "tw_2": _demo_book_cover_svg_data_uri("长安的荔枝", "马伯庸", "#4c2119", "#24100c", "#e6c37a", "历史小说 · 典藏"),
        "tw_3": _demo_book_cover_svg_data_uri("纳瓦尔宝典", "埃里克·乔根森", "#2b241c", "#16120e", "#d9b061", "财富与幸福指南"),
        "tw_4": _demo_book_cover_svg_data_uri("芯片战争", "克里斯·米勒", "#1a2b38", "#0d161e", "#d8b46c", "全球科技史诗"),
        "ol_1": _demo_book_cover_svg_data_uri("Atomic Habits", "James Clear", "#2c3627", "#141a12", "#e4c278", "GLOBAL TRENDING"),
        "ol_2": _demo_book_cover_svg_data_uri("Psychology of Money", "Morgan Housel", "#3b271c", "#1b120d", "#dfb96e", "GLOBAL TRENDING"),
    }

    apple_tw_paid = [
        {
            "id": "1601000001",
            "name": "置身事内：中国政府与经济发展",
            "artistName": "兰小欢",
            "releaseDate": "2021-08-01",
            "artworkUrl100": covers["tw_1"],
            "genres": [{"name": "經濟與商業"}, {"name": "書籍"}],
        },
        {
            "id": "1601000002",
            "name": "长安的荔枝",
            "artistName": "马伯庸",
            "releaseDate": "2022-10-01",
            "artworkUrl100": covers["tw_2"],
            "genres": [{"name": "歷史小說"}, {"name": "書籍"}],
        },
        {
            "id": "1601000003",
            "name": "纳瓦尔宝典",
            "artistName": "埃里克·乔根森",
            "releaseDate": "2022-04-01",
            "artworkUrl100": covers["tw_3"],
            "genres": [{"name": "個人成長"}, {"name": "書籍"}],
        },
        {
            "id": "1601000004",
            "name": "芯片战争",
            "artistName": "克里斯·米勒",
            "releaseDate": "2023-05-01",
            "artworkUrl100": covers["tw_4"],
            "genres": [{"name": "科技史"}, {"name": "書籍"}],
        },
    ]

    apple_hk_paid = [
        {
            "id": "1601000001",
            "name": "置身事内：中国政府与经济发展",
            "artistName": "兰小欢",
            "releaseDate": "2021-08-01",
            "artworkUrl100": covers["tw_1"],
            "genres": [{"name": "經濟與商業"}],
        },
        {
            "id": "1601000002",
            "name": "长安的荔枝",
            "artistName": "马伯庸",
            "releaseDate": "2022-10-01",
            "artworkUrl100": covers["tw_2"],
            "genres": [{"name": "歷史小說"}],
        },
    ]

    lookup_map = {
        "1601000001": {
            "trackId": 1601000001,
            "trackName": "置身事内：中国政府与经济发展",
            "artistName": "兰小欢",
            "artworkUrl100": covers["tw_1"],
            "averageUserRating": 4.8,
            "userRatingCount": 4820,
            "genres": ["经济金融", "书籍", "社会科学"],
            "releaseDate": "2021-08-01T00:00:00Z",
            "description": "<p>用最通俗的实证视角拆解地方政府运作逻辑，看懂中国经济三十年腾飞背后的底层制度与现实权衡。</p>",
        },
        "1601000002": {
            "trackId": 1601000002,
            "trackName": "长安的荔枝",
            "artistName": "马伯庸",
            "artworkUrl100": covers["tw_2"],
            "averageUserRating": 4.7,
            "userRatingCount": 3690,
            "genres": ["历史小说", "书籍", "文学"],
            "releaseDate": "2022-10-01T00:00:00Z",
            "description": "<p>一位九品小吏奉命将岭南鲜荔枝运抵长安，在盛唐官场夹缝中展开一场惊心动魄的极限物流博弈。</p>",
        },
        "1601000003": {
            "trackId": 1601000003,
            "trackName": "纳瓦尔宝典",
            "artistName": "埃里克·乔根森",
            "artworkUrl100": covers["tw_3"],
            "averageUserRating": 4.6,
            "userRatingCount": 2910,
            "genres": ["个人成长", "商业思维", "书籍"],
            "releaseDate": "2022-04-01T00:00:00Z",
            "description": "硅谷天使投资人纳瓦尔关于杠杆、复利、判断力与内心平静的十年思想精华合集。",
        },
        "1601000004": {
            "trackId": 1601000004,
            "trackName": "芯片战争",
            "artistName": "克里斯·米勒",
            "artworkUrl100": covers["tw_4"],
            "averageUserRating": 4.7,
            "userRatingCount": 2150,
            "genres": ["科技前沿", "历史人文", "书籍"],
            "releaseDate": "2023-05-01T00:00:00Z",
            "description": "全景回溯硅谷、台积电与光刻机如何重塑世界格局，揭开决定现代文明命脉的半导体争夺史。",
        },
    }

    ol_works = [
        {
            "key": "/works/OL17930368W",
            "title": "Atomic Habits",
            "author_name": ["James Clear"],
            "cover_i": 12539702,
            "first_publish_year": 2018,
            "edition_count": 142,
            "subject": ["Self-Improvement", "Psychology"],
            "description": "每天进步 1% 的微习惯复利系统，用环境设计与身份认同彻底重塑长期行为惯性。",
            "_demo_cover_uri": covers["ol_1"],
        },
        {
            "key": "/works/OL21640039W",
            "title": "The Psychology of Money",
            "author_name": ["Morgan Housel"],
            "cover_i": 10389354,
            "first_publish_year": 2020,
            "edition_count": 96,
            "subject": ["Finance", "Psychology"],
            "description": "19 个跨越百年的财富故事，揭示决定长期复利成败的往往不是智商，而是面对风险时的行为定力。",
            "_demo_cover_uri": covers["ol_2"],
        },
    ]

    ol_scores = {
        "ol:OL17930368W": {
            "trending_z_score": 4.6,
            "ratings_average": 4.4,
            "ratings_count": 5320,
        },
        "ol:OL21640039W": {
            "trending_z_score": 3.8,
            "ratings_average": 4.5,
            "ratings_count": 3180,
        },
    }

    return (
        {"apple_tw_paid": apple_tw_paid, "apple_hk_paid": apple_hk_paid},
        lookup_map,
        ol_works,
        ol_scores,
    )


def demo_previous_history(market_date: str) -> dict[str, Any]:
    """Synthetic yesterday snapshot + 1 prior recommended book for offline demo."""
    day = date.fromisoformat(market_date)
    prev_day = (day - timedelta(days=1)).isoformat()
    older_day = (day - timedelta(days=12)).isoformat()
    return {
        "version": history_store.SCHEMA_VERSION,
        "channel": CHANNEL_SLUG,
        "updated_at": f"{prev_day}T23:55:00+00:00",
        "entries": {
            f"{SNAPSHOT_KEY_PREFIX}{prev_day}": {
                "recorded_at": f"{prev_day}T23:55:00+00:00",
                "meta": {
                    "kind": "snapshot",
                    "market_date": prev_day,
                    "ranks": {
                        "apple:1601000001": 5,  # #5 -> #1 => ▲ +4
                        "apple:1601000002": 3,  # #3 -> #2 => ▲ +1
                        "apple:1601000003": 2,  # #2 -> #3 => ▼ -1
                        "ol:OL17930368W": 4,    # #4 -> #1 => ▲ +3
                        "ol:OL21640039W": 2,    # #2 -> #2 => —
                    },
                },
            },
            # Simulate an older book already recommended 12 days ago (not in top demo picks)
            "apple:1600999999": {
                "recorded_at": f"{older_day}T23:55:00+00:00",
                "meta": {
                    "kind": "recommended",
                    "market_date": older_day,
                    "title": "人类简史",
                },
            },
        },
    }


def build_demo_payload(
    *,
    now: datetime | None = None,
    mode_arg: str = "auto",
) -> dict[str, Any]:
    """Build a 100% offline deterministic demo payload with inline vintage SVG book covers."""
    current_dt = (
        datetime.now(CHANNEL_TZ)
        if now is None
        else (now.replace(tzinfo=CHANNEL_TZ) if now.tzinfo is None else now.astimezone(CHANNEL_TZ))
    )
    market_date = current_dt.date().isoformat()
    apple_feeds, lookup_map, ol_works, ol_scores = demo_fixture_data()
    history_data = demo_previous_history(market_date)
    ol_demo_cover_map = {
        f"ol:{normalize_ol_work_id(w['key'])}": w["_demo_cover_uri"] for w in ol_works
    }

    def _demo_lookup(book_id: str, _country: str) -> dict[str, Any] | None:
        return lookup_map.get(book_id)

    def _demo_cover_checker(url: str) -> tuple[bool, str]:
        validate_cover_url_format(url)
        return True, "demo_verified"

    payload = build_daily_payload(
        apple_feeds_data=apple_feeds,
        open_library_works=ol_works,
        open_library_scores=ol_scores,
        history_data=history_data,
        now=current_dt,
        mode_arg=mode_arg,
        source_mode="demo",
        lookup_fn=_demo_lookup,
        ol_work_fn=None,
        cover_checker=_demo_cover_checker,
    )

    # Preserve canonical ?default=false URL on Open Library items while attaching inline demo cover
    # for fully offline rendering without network calls.
    for book in payload["books"]:
        if book["book_id"] in ol_demo_cover_map:
            book["cover_image_render_uri"] = ol_demo_cover_map[book["book_id"]]
    if payload["featured_book"]["book_id"] in ol_demo_cover_map:
        payload["featured_book"]["cover_image_render_uri"] = ol_demo_cover_map[
            payload["featured_book"]["book_id"]
        ]
    return payload


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch dual-source trending books and build daily-book (一日一书) JSON."
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use offline synthetic dual-source book fixture (no network or upload-state writes).",
    )
    parser.add_argument(
        "--mode",
        default="auto",
        choices=("auto", "daily", "sunday"),
        help="Schedule mode override: auto (Mon-Sat 1 book, Sun Top 5), daily, or sunday.",
    )
    parser.add_argument(
        "--date",
        default="",
        help="Optional ISO date (YYYY-MM-DD) in America/Toronto for deterministic testing.",
    )
    parser.add_argument(
        "--history-file",
        default="",
        help="Optional local JSON file for 180-day dedup & snapshots instead of upload-state branch.",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading/writing HistoryStore (useful for dry runs).",
    )
    args = parser.parse_args(argv)

    now_dt: datetime | None = None
    if args.date.strip():
        target = date.fromisoformat(args.date.strip())
        now_dt = datetime(target.year, target.month, target.day, 19, 0, tzinfo=CHANNEL_TZ)

    history_file = Path(args.history_file) if args.history_file.strip() else None

    if args.demo:
        payload = build_demo_payload(now=now_dt, mode_arg=args.mode)
    else:
        history_data: dict[str, Any] | None = None
        if not args.no_history:
            history_data = load_history(history_file=history_file, now=now_dt)

        apple_feeds, ol_works, ol_scores, upstream_errors = fetch_live_sources()
        payload = build_daily_payload(
            apple_feeds_data=apple_feeds,
            open_library_works=ol_works,
            open_library_scores=ol_scores,
            history_data=history_data,
            now=now_dt,
            mode_arg=args.mode,
            source_mode="live",
            lookup_fn=fetch_itunes_lookup,
            ol_work_fn=fetch_open_library_work,
            cover_checker=verify_cover_accessible,
            upstream_errors=upstream_errors,
        )

        if not args.no_history:
            save_history_snapshot(payload, history_file=history_file, now=now_dt)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    featured = payload["featured_book"]
    print(
        f"Wrote {output_path} (date={payload['market_date']}, mode={payload['mode']}, "
        f"books={len(payload['books'])}, lead={featured['title']!r} [{featured['chart_badge']}], "
        f"dedup_skipped={payload['quality_gate']['dedup_skipped_count']}, "
        f"cover_fallbacks={payload['quality_gate']['cover_fallback_count']}, gate=pass)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
