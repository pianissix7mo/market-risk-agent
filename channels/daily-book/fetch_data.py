"""Fetch, enrich, deduplicate, and select daily trending books for daily-book ("一日一书").

Single source of truth for the Chinese ``daily-book`` channel ("一日一书"):
- 3-Tier Ladder Candidate Pool (500–1,000+ books) for Monday–Saturday (``daily_book``):
  * Tier 1 (Chinese primary — Apple Books official RSS Top 100 + iTunes Lookup, keyless):
    ``https://rss.marketingtools.apple.com/api/v2/tw/books/top-paid/100/books.json``
    plus ``tw/top-free``, ``hk/top-paid``, ``hk/top-free``, and ``us/top-paid`` supplement
    (deduplicated by book ID & normalized title with Chinese priority, enriched via
    ``itunes.apple.com/lookup`` for description, rating, genres, and ``600x600bb`` cover).
  * Tier 2 (Global surge — Open Library official API, keyless):
    ``https://openlibrary.org/trending/daily.json?limit=50`` +
    ``https://openlibrary.org/trending/weekly.json?limit=100``, with optional
    ``search.json`` trending z-score/rating enrichment and mandatory ``?default=false``
    on all cover URLs.
  * Tier 3 (Anti-depletion curated subject pool — Open Library Subjects API, keyless):
    ``https://openlibrary.org/subjects/{subject}.json?limit=50`` across 16 rotating
    non-fiction/classic disciplines selected by ISO week number. Automatically activates
    when Tier 1 and Tier 2 candidates are exhausted by 180-day dedup or cover checks.
- Dual schedule mode (America/Toronto):
  * Monday–Saturday (``daily_book`` — 「今日飙升 1 本书」):
    Skips books recorded in ``shared/history_store.py`` (``history/daily-book.json``)
    within the past 180 days, selects 1 unseen book via strict Tier 1 -> Tier 2 -> Tier 3
    fallback with automatic cover-404 fallthrough.
  * Sunday (``weekly_top5`` — 4-theme rotation by ``iso_week % 4``):
    0: 中文付费畅销 Top 5; 1: 中文热门免费 Top 5; 2: 全球飙升热读 Top 5;
    3: 本周学科专题书单 Top 5 (from the current ISO week's Tier 3 subject).
- Chinese-channel presentation for English books:
  * Supports optional Google Gemini display copy (``LLM_API_KEY``,
    ``LLM_BASE_URL``, ``LLM_MODEL``) to generate a concise Chinese one-sentence intro.
  * Zero-LLM-key mode formats a structured Chinese card summary with standard prefix
    (e.g. ``【全球热读 · 心理学】``), concise original title, author, and heat metrics.
- Fail-closed quality gate:
  * Every selected book must have a valid title, author, source chart, Chinese-ready
    summary, and verified accessible HD cover image (HTTP 200, valid image >= 100x100 px;
    any 404 or placeholder automatically falls through until all 3 tiers are exhausted).
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, timedelta, timezone
import html
import io
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
import unicodedata
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from PIL import Image
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import cover_fetch, gemini_copy, history_store, http_utils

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
APPLE_RSS_LIMIT = 100
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
OPEN_LIBRARY_DAILY_URL = "https://openlibrary.org/trending/daily.json"
OPEN_LIBRARY_WEEKLY_URL = "https://openlibrary.org/trending/weekly.json"
OPEN_LIBRARY_SUBJECT_URL = "https://openlibrary.org/subjects/{subject}.json"
OPEN_LIBRARY_SEARCH_URL = "https://openlibrary.org/search.json"
OPEN_LIBRARY_WORK_URL = "https://openlibrary.org/works/{olid}.json"
OPEN_LIBRARY_COVER_URL = "https://covers.openlibrary.org/b/id/{cover_i}-L.jpg?default=false"


# Ordered Tier 1 Apple Books RSS Top 100 feeds: TW paid/free + HK paid/free primary, US paid supplement.
APPLE_CHART_FEEDS: tuple[dict[str, Any], ...] = (
    {
        "key": "apple_tw_paid",
        "country": "tw",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/tw/books/top-paid/{APPLE_RSS_LIMIT}/books.json",
        "label_zh": "Apple Books 台湾畅销榜",
        "short_label": "台湾畅销榜",
        "is_chinese_chart": True,
        "tier": 1,
        "priority_weight": 1.00,
    },
    {
        "key": "apple_tw_free",
        "country": "tw",
        "chart": "top-free",
        "url": f"{APPLE_RSS_BASE}/tw/books/top-free/{APPLE_RSS_LIMIT}/books.json",
        "label_zh": "Apple Books 台湾热读榜",
        "short_label": "台湾热读榜",
        "is_chinese_chart": True,
        "tier": 1,
        "priority_weight": 0.92,
    },
    {
        "key": "apple_hk_paid",
        "country": "hk",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/hk/books/top-paid/{APPLE_RSS_LIMIT}/books.json",
        "label_zh": "Apple Books 香港畅销榜",
        "short_label": "香港畅销榜",
        "is_chinese_chart": True,
        "tier": 1,
        "priority_weight": 0.88,
    },
    {
        "key": "apple_hk_free",
        "country": "hk",
        "chart": "top-free",
        "url": f"{APPLE_RSS_BASE}/hk/books/top-free/{APPLE_RSS_LIMIT}/books.json",
        "label_zh": "Apple Books 香港热读榜",
        "short_label": "香港热读榜",
        "is_chinese_chart": True,
        "tier": 1,
        "priority_weight": 0.82,
    },
    {
        "key": "apple_us_paid",
        "country": "us",
        "chart": "top-paid",
        "url": f"{APPLE_RSS_BASE}/us/books/top-paid/{APPLE_RSS_LIMIT}/books.json",
        "label_zh": "Apple Books 美国畅销榜",
        "short_label": "美国畅销榜",
        "is_chinese_chart": False,
        "tier": 1,
        "priority_weight": 0.72,
    },
)

# Tier 3 anti-depletion subject pool: 16 curated non-fiction & classic disciplines rotated by ISO week.
TIER3_SUBJECTS: tuple[dict[str, str], ...] = (
    {"slug": "psychology", "label_zh": "心理学", "genre_zh": "心理洞察"},
    {"slug": "history", "label_zh": "历史学", "genre_zh": "历史人文"},
    {"slug": "science", "label_zh": "自然科学", "genre_zh": "科普自然"},
    {"slug": "economics", "label_zh": "经济学", "genre_zh": "经济金融"},
    {"slug": "philosophy", "label_zh": "哲学", "genre_zh": "哲学思辨"},
    {"slug": "biography", "label_zh": "人物传记", "genre_zh": "人物传记"},
    {"slug": "sociology", "label_zh": "社会学", "genre_zh": "社会观察"},
    {"slug": "business", "label_zh": "商业管理", "genre_zh": "商业思维"},
    {"slug": "technology", "label_zh": "科技前沿", "genre_zh": "科技前沿"},
    {"slug": "astronomy", "label_zh": "天文学", "genre_zh": "天文宇宙"},
    {"slug": "medicine", "label_zh": "医学健康", "genre_zh": "医学健康"},
    {"slug": "design", "label_zh": "设计美学", "genre_zh": "设计美学"},
    {"slug": "literature", "label_zh": "经典文学", "genre_zh": "经典文学"},
    {"slug": "mathematics", "label_zh": "数学思维", "genre_zh": "数学思维"},
    {"slug": "art", "label_zh": "艺术史", "genre_zh": "艺术人文"},
    {"slug": "earth_sciences", "label_zh": "地球科学", "genre_zh": "地球科学"},
)
TIER3_SUBJECT_BY_SLUG: dict[str, dict[str, str]] = {item["slug"]: item for item in TIER3_SUBJECTS}

# Sunday Top 5 theme rotation indexed by (iso_week % 4) to prevent weekly repetition.
SUNDAY_THEME_SPECS: tuple[dict[str, str], ...] = (
    {
        "key": "cn_paid_top5",
        "label": "本周中文付费畅销 Top 5",
        "board_title": "中文付费畅销 TOP 5",
        "board_subtitle": "Apple Books 港台付费畅销榜 · 本周热读精选",
        "eyebrow": "SUNDAY SPECIAL · 中文付费畅销榜",
        "mode_badge": "周日特辑 · 中文付费畅销",
        "footer_right": "中文付费畅销 TOP 5",
    },
    {
        "key": "cn_free_top5",
        "label": "本周中文热门免费 Top 5",
        "board_title": "中文热门免费 TOP 5",
        "board_subtitle": "Apple Books 港台免费热读榜 · 高口碑零门槛",
        "eyebrow": "SUNDAY SPECIAL · 中文热门免费榜",
        "mode_badge": "周日特辑 · 中文热门免费",
        "footer_right": "中文热门免费 TOP 5",
    },
    {
        "key": "global_trending_top5",
        "label": "本周全球飙升热读 Top 5",
        "board_title": "全球飙升热读 TOP 5",
        "board_subtitle": "Open Library 全球日/周热读榜 · 跨语种飙升",
        "eyebrow": "SUNDAY SPECIAL · 全球飙升热读榜",
        "mode_badge": "周日特辑 · 全球飙升热读",
        "footer_right": "全球飙升热读 TOP 5",
    },
    {
        "key": "subject_special_top5",
        "label": "本周{subject_zh}专题书单 Top 5",
        "board_title": "{subject_zh}专题书单 TOP 5",
        "board_subtitle": "Open Library {subject_zh}专题 · 经典非虚构精选",
        "eyebrow": "SUNDAY SPECIAL · 本周学科专题 · {subject_zh}",
        "mode_badge": "周日特辑 · {subject_zh}专题",
        "footer_right": "{subject_zh}专题 TOP 5",
    },
)

MODE_DAILY = "daily_book"
MODE_WEEKLY_TOP5 = "weekly_top5"
VALID_MODES = frozenset({MODE_DAILY, MODE_WEEKLY_TOP5})

HISTORY_TTL_DAYS = 180
SNAPSHOT_KEY_PREFIX = "snapshot:"
OPEN_LIBRARY_DAILY_LIMIT = 50
OPEN_LIBRARY_WEEKLY_LIMIT = 100
OPEN_LIBRARY_SUBJECT_LIMIT = 50
OPEN_LIBRARY_LIMIT = OPEN_LIBRARY_DAILY_LIMIT
TOP5_COUNT = 5
MIN_COVER_DIMENSION = 100
MIN_COVER_WIDTH = 360

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\uff66-\uff9f]")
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
    "world history": "世界历史",
    "biography": "人物传记",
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
    "science": "科普自然",
    "science & nature": "科普自然",
    "sociology": "社会观察",
    "social sciences": "社会科学",
    "computers & internet": "科技前沿",
    "computer science": "计算机科学",
    "technology": "科技前沿",
    "astronomy": "天文宇宙",
    "medicine": "医学健康",
    "health": "医学健康",
    "design": "设计美学",
    "architecture": "建筑设计",
    "mathematics": "数学思维",
    "art": "艺术人文",
    "art history": "艺术史",
    "earth sciences": "地球科学",
    "earth_sciences": "地球科学",
    "geology": "地球科学",
    "physics": "物理学",
    "biology": "生命科学",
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
OpenLibrarySubjectFn = Callable[[str], list[dict[str, Any]]]
LlmLocalizerFn = Callable[[list[dict[str, Any]]], tuple[list[dict[str, Any]], bool]]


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


# Lightweight, dependency-free Traditional -> Simplified Chinese table covering high-frequency
# book titles, authors, categories, and editorial summaries from TW/HK Apple Books feeds.
_TRAD_TO_SIMP_PAIRS: tuple[str, ...] = (
    "萬万", "與与", "專专", "業业", "東东", "絲丝", "兩两", "嚴严", "喪丧", "個个",
    "豐丰", "臨临", "為为", "麗丽", "舉举", "義义", "樂乐", "習习", "鄉乡", "書书",
    "買买", "亂乱", "爭争", "於于", "虧亏", "雲云", "亞亚", "產产", "親亲", "億亿",
    "僅仅", "從从", "儀仪", "們们", "價价", "眾众", "優优", "會会", "傳传", "傷伤",
    "倫伦", "偽伪", "傾倾", "假假", "偉伟", "偏偏", "傑杰", "備备", "傢家", "債债",
    "儲储", "兒儿", "兌兑", "黨党", "蘭兰", "關关", "興兴", "茲兹", "養养", "內内",
    "冊册", "寫写", "軍军", "農农", "況况", "凍冻", "淨净", "準准", "涼凉", "減减",
    "湊凑", "凝凝", "幾几", "鳳凤", "憑凭", "凱凯", "擊击", "函函", "劃划", "劉刘",
    "則则", "剛刚", "創创", "刪删", "別别", "剄刭", "制制", "刷刷", "劑剂", "劍剑",
    "劇剧", "勸劝", "辦办", "務务", "動动", "勵励", "勁劲", "勞劳", "勢势", "勳勋",
    "區区", "醫医", "華华", "協协", "單单", "賣卖", "衛卫", "卻却", "廠厂", "廳厅",
    "歷历", "壓压", "厭厌", "廁厕", "廂厢", "廈厦", "廚厨", "縣县", "參参", "雙双",
    "發发", "變变", "敘叙", "疊叠", "葉叶", "號号", "歎叹", "聽听", "啟启", "吳吴",
    "員员", "問问", "喚唤", "喪丧", "單单", "嗎吗", "鳴鸣", "園园", "圓圆", "圖图",
    "團团", "圍围", "國国", "聖圣", "場场", "壞坏", "塊块", "堅坚", "執执", "報报",
    "境境", "墊垫", "墜坠", "墮堕", "牆墙", "增增", "墨墨", "壘垒", "壓压", "壯壮",
    "聲声", "處处", "備备", "複复", "夠够", "夢梦", "夥伙", "夾夹", "奪夺", "奮奋",
    "獎奖", "奧奥", "妝妆", "婦妇", "媽妈", "娛娱", "嬰婴", "學学", "寧宁", "寶宝",
    "實实", "寵宠", "審审", "憲宪", "寬宽", "賓宾", "寫写", "將将", "專专",
    "尋寻", "對对", "導导", "爾尔", "塵尘", "堯尧", "層层", "屆届", "屬属", "屢屡",
    "歲岁", "島岛", "嶺岭", "嶽岳", "嶼屿", "巔巅", "幣币", "帥帅", "師师", "帳账",
    "帶带", "幀帧", "幫帮", "廣广", "庫库", "應应", "廟庙", "龐庞", "廢废", "開开",
    "異异", "棄弃", "張张", "強强", "彈弹", "彌弥", "彎弯", "歸归", "當当", "錄录",
    "彙汇", "彥彦", "彩彩", "影影", "徑径", "從从", "復复", "徵征", "德德", "徹彻",
    "心心", "憶忆", "憂忧", "快快", "態态", "慼慼", "恆恒", "恥耻", "悅悦", "懸悬",
    "慳悭", "憫悯", "惡恶", "惱恼", "愛爱", "愜惬", "感感", "慎慎", "態态", "慢慢",
    "慣惯", "慮虑", "慶庆", "憂忧", "憐怜", "憑凭", "憲宪", "憶忆", "懇恳", "應应",
    "懷怀", "懶懒", "懼惧", "戀恋", "戰战", "戲戏", "戶户", "拋抛", "擁拥", "擇择",
    "擊击", "擋挡", "操操", "擔担", "據据", "擠挤", "擬拟", "擴扩", "擺摆", "擾扰",
    "攝摄", "攤摊", "攪搅", "攬揽", "敗败", "敘叙", "教教", "敏敏", "救救", "數数",
    "整整", "敵敌", "斂敛", "斷断", "無无", "舊旧", "時时", "晉晋", "晝昼", "暈晕",
    "暢畅", "暫暂", "曆历", "曉晓", "曠旷", "書书", "會会", "朧胧", "術术", "機机",
    "殺杀", "雜杂", "權权", "條条", "來来", "楊杨", "傑杰", "極极", "構构", "槍枪",
    "樂乐", "樓楼", "標标", "樞枢", "樣样", "樸朴", "樹树", "橋桥", "機机", "橫横",
    "檔档", "檢检", "欄栏", "權权", "歡欢", "歐欧", "歲岁", "歷历", "歸归", "殘残",
    "毀毁", "殺杀", "殼壳", "畢毕", "氣气", "匯汇", "漢汉", "決决", "沒没", "沖冲",
    "溝沟", "溫温", "測测", "港港", "遊游", "運运", "滿满", "濾滤", "濫滥", "濱滨",
    "灘滩", "潛潜", "澤泽", "激激", "濃浓", "濕湿", "濟济", "濤涛", "營营", "燦灿",
    "災灾", "煉炼", "熱热", "燒烧", "燈灯", "營营", "獨独", "獄狱", "獵猎", "獸兽",
    "獻献", "現现", "環环", "璽玺", "瓊琼", "產产", "畝亩", "畢毕", "畫画", "異异",
    "當当", "療疗", "癒愈", "發发", "皚皑", "盡尽", "監监", "盤盘", "盧卢", "眾众",
    "睜睁", "瞞瞒", "瞭了", "矚瞩", "矯矫", "碼码", "礦矿", "碩硕", "確确", "礙碍",
    "禮礼", "禍祸", "祿禄", "禪禅", "離离", "種种", "稱称", "穀谷", "積积", "穩稳",
    "窮穷", "窯窑", "窺窥", "竄窜", "競竞", "筆笔", "築筑", "策策", "節节", "範范",
    "篇篇", "簡简", "算算", "籌筹", "簽签", "簿簿", "籃篮", "類类", "糧粮", "紀纪",
    "約约", "紅红", "納纳", "紐纽", "純纯", "紙纸", "級级", "紛纷", "素素", "索索",
    "細细", "紳绅", "紹绍", "終终", "組组", "結结", "絕绝", "絡络", "給给", "統统",
    "絲丝", "經经", "綜综", "綠绿", "維维", "綱纲", "網网", "緊紧", "緒绪", "線线",
    "練练", "編编", "緩缓", "緬缅", "緯纬", "締缔", "緣缘", "縛缚", "縣县", "縮缩",
    "縱纵", "總总", "績绩", "繁繁", "織织", "繞绕", "繪绘", "繩绳", "繳缴", "繼继",
    "續续", "纖纤", "羅罗", "罰罚", "罷罢", "義义", "習习", "翻翻", "聯联", "聲声",
    "職职", "聽听", "肅肃", "勝胜", "脈脉", "腦脑", "脫脱", "脹胀", "腳脚", "臉脸",
    "臘腊", "臟脏", "臨临", "臺台", "與与", "興兴", "舉举", "舊旧", "艙舱", "艦舰",
    "艱艰", "藝艺", "節节", "範范", "華华", "萬万", "落落", "葉叶", "著著", "葛葛",
    "葡葡", "董董", "蒙蒙", "蓋盖", "蒼苍", "蘇苏", "薩萨", "藥药", "蘊蕴", "蘭兰",
    "處处", "虛虚", "號号", "虧亏", "蟲虫", "蠟蜡", "衛卫", "衝冲", "補补", "裝装",
    "裡里", "裏里", "製制", "複复", "襲袭", "見见", "觀观", "規规", "覓觅", "視视",
    "覽览", "覺觉", "觸触", "計计", "訂订", "認认", "討讨", "讓让", "訖讫", "訓训",
    "議议", "訊讯", "記记", "講讲", "許许", "論论", "設设", "訪访", "證证", "評评",
    "識识", "詐诈", "訴诉", "診诊", "詞词", "詢询", "試试", "詩诗", "話话", "該该",
    "詳详", "誇夸", "譽誉", "語语", "誠诚", "誤误", "說说", "誰谁", "課课", "調调",
    "談谈", "請请", "諾诺", "讀读", "諸诸", "謀谋", "謂谓", "謎谜", "謝谢", "謠谣",
    "謹谨", "譜谱", "警警", "譯译", "議议", "護护", "變变", "讓让", "讚赞", "豐丰",
    "貝贝", "貞贞", "負负", "財财", "貢贡", "貧贫", "貨货", "販贩", "貪贪", "貫贯",
    "責责", "貯贮", "貴贵", "貶贬", "買买", "貸贷", "費费", "貼贴", "貿贸", "賀贺",
    "資资", "賈贾", "賊贼", "賑赈", "賓宾", "賞赏", "賠赔", "賢贤", "賣卖", "賤贱",
    "賦赋", "質质", "賬账", "賭赌", "賴赖", "賺赚", "購购", "賽赛", "贈赠", "贊赞",
    "贏赢", "贖赎", "趕赶", "趙赵", "趨趋", "躍跃", "車车", "軌轨", "軍军", "軒轩",
    "軟软", "較较", "輔辅", "輕轻", "輛辆", "輝辉", "輩辈", "輪轮", "輯辑", "輸输",
    "轉转", "轟轰", "辭辞", "辯辩", "農农", "過过", "邁迈", "還还", "這这", "進进",
    "遠远", "違违", "連连", "遲迟", "適适", "選选", "遺遗", "遞递", "遙遥", "鄧邓",
    "鄭郑", "鄰邻", "醫医", "釀酿", "釋释", "裡里", "重重", "野野", "量量", "金金",
    "針针", "釣钓", "鈍钝", "鈔钞", "鈕钮", "鈣钙", "錢钱", "銀银", "銅铜", "銘铭",
    "銷销", "銳锐", "錯错", "錄录", "鋼钢", "錦锦", "錫锡", "錯错", "鍵键", "鍾钟",
    "鎮镇", "鏡镜", "鏈链", "鎖锁", "鐵铁", "鑄铸", "鑑鉴", "鑒鉴", "鑽钻", "長长",
    "門门", "閃闪", "閉闭", "問问", "閒闲", "間间", "悶闷", "閘闸", "鬧闹", "聞闻",
    "閩闽", "閥阀", "閣阁", "閱阅", "關关", "闡阐", "開开", "陰阴", "陳陈", "陸陆",
    "陽阳", "隊队", "階阶", "際际", "隨随", "險险", "隱隐", "隸隶", "隻只", "雄雄",
    "雅雅", "集集", "雙双", "雜杂", "離离", "難难", "雲云", "電电", "霧雾", "靈灵",
    "靜静", "響响", "頁页", "頂顶", "項项", "順顺", "須须", "頌颂", "預预", "頑顽",
    "頒颁", "頓顿", "領领", "頭头", "頻频", "顆颗", "題题", "額额", "顏颜", "願愿",
    "顛颠", "類类", "顧顾", "顯显", "風风", "颱台", "飄飘", "飆飙", "飛飞", "飯饭",
    "飲饮", "飾饰", "飽饱", "養养", "館馆", "首首", "馬马", "駐驻", "駕驾", "駛驶",
    "駝驼", "駭骇", "騎骑", "騙骗", "驅驱", "驗验", "驚惊", "驟骤", "體体", "高高",
    "髮发", "鬆松", "鬥斗", "鬧闹", "鬱郁", "鬼鬼", "魂魂", "魅魅", "魔魔", "魚鱼",
    "魯鲁", "鮮鲜", "鯨鲸", "鳥鸟", "鳳凤", "鳴鸣", "鴻鸿", "鵝鹅", "鶴鹤", "鷹鹰",
    "鹽盐", "麗丽", "麥麦", "麵面", "黃黄", "點点", "黨党", "齊齐", "齋斋", "齡龄",
    "龍龙", "龐庞", "龜龟", "牠它", "妳你", "週周", "係系", "繫系", "錶表", "鐘钟",
    "捨舍", "醜丑", "餘余", "後后", "託托", "範范", "昇升", "恆恒", "劃划", "槓杠",
    "桿杆", "韌韧", "綻绽", "蛻蜕", "雋隽", "滌涤", "盪荡", "撫抚", "紮扎", "諷讽",
    "誕诞", "闊阔", "膩腻", "闢辟", "穎颖", "鋒锋", "膾脍", "掃扫", "蟬蝉", "遜逊",
    "築筑", "鍛锻", "鍊炼", "訣诀", "脈脉", "檔档", "籤签", "腳脚", "範范", "優优",
    "侶侣", "孫孙", "壽寿", "穩稳", "疇畴", "濱滨", "潤润", "禍祸", "傾倾", "潛潜",
    "鴻鸿", "樑梁", "礎础", "藍蓝", "傑杰", "尋寻", "寶宝", "辭辞", "買买", "賣卖",
    "稅税", "債债", "標标", "準准", "審审", "鎖锁", "鑰钥", "衝冲", "幫帮", "護护",
    "確确", "認认", "見见", "慶庆", "賀贺", "嚴严", "謹谨", "詳详", "潔洁", "達达",
    "鐵铁", "銅铜", "鋼钢", "窮穷", "貧贫", "貴贵", "賤贱", "貸贷", "儲储", "賺赚",
    "賠赔", "虧亏", "損损", "費费", "額额", "職职", "勞劳", "務务", "員员", "總总",
    "廣广", "庫库", "隱隐", "層层", "階阶", "級级", "齊齐", "綜综", "細细", "強强",
    "寬宽", "淺浅", "舊旧", "錯错", "誤误", "虛虚", "紅红", "綠绿", "淨净", "廳厅",
    "園园", "樓楼", "車车", "艦舰", "戰战", "爭争", "勝胜", "敗败", "敵敌", "將将",
    "帥帅", "黨党", "殺杀", "獄狱", "檢检", "師师", "藥药", "鏈链", "塊块", "緊紧",
    "縮缩", "貿贸", "績绩", "訓训", "晉晋", "負负", "壘垒", "裝装", "幀帧", "紙纸",
    "張張", "張张", "亞亚", "馬马", "鳥鸟", "魚鱼", "龍龙", "東东", "廠厂", "補补",
    "擴扩", "續续", "訂订", "冊册", "釋释", "殘残", "涼凉", "壯壮", "銳锐", "徹彻",
    "衛卫", "實实", "眾众", "暢畅", "曉晓", "陽阳", "轟轰", "橫横", "聯联", "奪夺",
    "獲获", "獎奖", "圍围", "諾诺", "貝贝", "爾尔", "茲兹", "魯鲁", "銀银", "誠诚",
    "來来", "當当", "紐纽", "約约", "國国", "鶚鹗", "萊莱", "棟栋", "簾帘", "捲卷",
    "煙烟", "崢峥", "嶸嵘", "攜携",
)
_TRAD_TO_SIMP_TABLE: dict[int, int] = str.maketrans(
    {pair[0]: pair[1] for pair in _TRAD_TO_SIMP_PAIRS if len(pair) == 2 and pair[0] != pair[1]}
)


def to_simplified_zh(text: Any) -> str:
    """Convert common Traditional Chinese characters to Simplified Chinese (dependency-free)."""
    if not isinstance(text, str) or not text:
        return ""
    return text.translate(_TRAD_TO_SIMP_TABLE)


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def has_japanese_kana(text: str) -> bool:
    """Return True if text contains Japanese Hiragana or Katakana characters."""
    return bool(_KANA_RE.search(text or ""))


def is_valid_book_title(title: str) -> bool:
    cleaned = _clean_text(title)
    if len(cleaned) < 1:
        return False
    if has_japanese_kana(cleaned):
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


def validate_cover_url_format(raw_url: Any, *, source_family: str = "", allow_demo: bool = False) -> str:
    """Validate approved HTTPS source and Open Library's placeholder guard."""
    url = _clean_text(raw_url)
    if not url:
        raise ValueError("Missing cover image URL")
    if allow_demo and url.lower().startswith("data:image/"):
        return url
    family = source_family or cover_fetch.book_family(url)
    cover_fetch.validate_cover_url(url, family)
    if family == "open_library":
        qs = parse_qs(urlparse(url).query)
        if [v.lower() for v in qs.get("default", [])] != ["false"]:
            raise ValueError("Open Library cover URL must include ?default=false to block placeholders")
    return url


def verify_cover_accessible(
    url: str,
    *,
    timeout: float = 15.0,
    min_width: int = MIN_COVER_WIDTH,
    min_dim: int = MIN_COVER_DIMENSION,
) -> tuple[bool, str]:
    """Verify a bounded public bitmap; rejected covers fall through to the next book."""
    try:
        cleaned = validate_cover_url_format(url)
        family = cover_fetch.book_family(cleaned)
        with cover_fetch.fetch_cover_bitmap(cleaned, family, timeout=timeout, max_attempts=2) as img:
            width, height = img.size
    except (ValueError, cover_fetch.CoverError) as exc:
        return False, str(exc)
    required_width = max(int(min_width), int(min_dim))
    if width < required_width or height < min_dim:
        return False, f"placeholder_too_small:{width}x{height}"
    return True, f"{width}x{height}"


def normalize_book_title(title: str) -> str:
    """Normalize a book title (including T2S conversion) for cross-chart & cross-source dedup."""
    text = to_simplified_zh(unicodedata.normalize("NFKC", _clean_text(title))).lower()
    text = re.sub(
        r"[(\[（【][^)\]）】]{0,20}(?:電子書|电子书|ebook|edition|版|增訂|修訂|增订|修订|全集|套書|套书)[^)\]）】]{0,12}[)\]）】]",
        "",
        text,
    )
    return re.sub(r"[\s《》「」『』()（）\[\]【】:：\-—·.,，。!?！？'\"’“”/\\|]+", "", text)


def normalize_book_dedup_key(title: str, author: str) -> str:
    """Create a normalized (title, primary_author) fingerprint to avoid duplicate editions."""
    clean_title = normalize_book_title(title)
    first_author = re.split(r"[,，&、/;；]", unicodedata.normalize("NFKC", _clean_text(author)))[0]
    clean_author = re.sub(r"[\s.·\-_]+", "", first_author.lower())
    return f"{clean_title}|{clean_author}"


def get_iso_week(market_date: str) -> int:
    """Return ISO calendar week number (1..53) for an ISO date string."""
    return int(date.fromisoformat(market_date).isocalendar().week)


def get_weekly_subject(market_date: str, *, offset: int = 0) -> dict[str, str]:
    """Select the rotating Tier 3 Open Library subject for ``market_date`` by ISO week."""
    iso_week = get_iso_week(market_date)
    idx = (iso_week - 1 + int(offset)) % len(TIER3_SUBJECTS)
    subject = dict(TIER3_SUBJECTS[idx])
    subject["iso_week"] = iso_week
    return subject


def resolve_sunday_theme(
    market_date: str,
    *,
    weekly_subject: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve Sunday Top 5 theme via ``iso_week % 4`` to prevent consecutive repetition."""
    iso_week = get_iso_week(market_date)
    slot = iso_week % len(SUNDAY_THEME_SPECS)
    spec = SUNDAY_THEME_SPECS[slot]
    subject = dict(weekly_subject) if isinstance(weekly_subject, dict) else get_weekly_subject(market_date)
    subject_zh = str(subject.get("label_zh") or "人文社科")
    subject_slug = str(subject.get("slug") or "psychology")

    def _fmt(template: str) -> str:
        return template.format(subject_zh=subject_zh)

    return {
        "slot": slot,
        "iso_week": iso_week,
        "key": spec["key"],
        "label": _fmt(spec["label"]),
        "board_title": _fmt(spec["board_title"]),
        "board_subtitle": _fmt(spec["board_subtitle"]),
        "eyebrow": _fmt(spec["eyebrow"]),
        "mode_badge": _fmt(spec["mode_badge"]),
        "footer_right": _fmt(spec["footer_right"]),
        "subject_slug": subject_slug if spec["key"] == "subject_special_top5" else None,
        "subject_label_zh": subject_zh if spec["key"] == "subject_special_top5" else None,
    }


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
    text = to_simplified_zh(text)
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


# Catalog description fields sometimes contain the book itself, a table of
# contents, or an advertisement. Check the source BEFORE the optional model
# and deterministic card copy diverge, including zero-key/offline runs.
_SAMPLE_MARKER = re.compile(
    r"(?:正文[节節][选選]|[样樣]章|[试試][读讀](?:章[节節]|片段|[内內]容)?|原文摘[录錄]|"
    r"(?<![a-z])(?:sample chapter|read an excerpt|book excerpt)\b)", re.I)
_NOT_BLURB = re.compile(
    r"^(?:[【〔（(「]?\s*(?:目[录錄]|第[一二三四五六七八九十百零〇0-9]+[章回節节卷篇]|"
    r"卷[一二三四五六七八九十]+|chapter\s+(?:one|[0-9ivx]+)\b|table of contents\b)|"
    r"限[时時][优優]惠|立即[购購][买買]|[畅暢][销銷]榜第一|buy now\b|limited.time offer\b)", re.I)
_WHOLE_BOOK = re.compile(
    r"本[书書集]|全[书書集]|[这這]本[书書]|此[书書]|[选選]集|[收選选輯辑][錄录編编]|"
    r"[讲講][述解]|探[讨討]|[围圍][绕繞]|描[写寫]|以.{1,20}[为為]主[线線角]|作者[以用从從借]|代表作|"
    r"this (?:book|novel|anthology|collection)|the (?:book|novel|volume) (?:collects|explores|tells|follows)", re.I)
_EXCERPT_OPENING = re.compile(
    r"^(?:(?:[【〔（(「]?\s*(?:楔子|引子|自序|序言|前言|正文)\b|"
    r"[话話却卻且单單再只][说說表]|自古道|[诗詩词詞]曰|列位看官|看官|"
    r"很久以前|[从從]前有|古[时時]候|[这這那]一天|那年|那日|有一座|有一个|有一個)"
    r"|(?:prologue|once upon a time|long ago|it was a (?:dark|cold|warm|bright|quiet|rainy))\b)",
    re.I,
)


def _usable_book_copy(raw: str) -> str:
    text = raw.strip()
    marker = _SAMPLE_MARKER.search(text)
    if marker:
        # Keep a separately identified introduction before the sample; never
        # summarize the sample itself, even if it mentions a historical person.
        text = text[:marker.start()].strip(" \n：:【〔-—")
    if not text or _NOT_BLURB.search(text):
        return ""
    head = text[:180]
    if re.match(r"^(?:畅销百万|全球狂销|震撼上市|年度必读|[全网读者一致]{2,}力荐|"
                r"new york times bestseller|the #1 bestsell)", head, re.I) and not _WHOLE_BOOK.search(head):
        return ""
    if not _WHOLE_BOOK.search(head):
        # Reject vernacular chapter-novel / narrative openings (e.g. "话说……")
        # and unframed prefaces/prologues that lack whole-book framing.
        if _EXCERPT_OPENING.search(head):
            return ""
        # Repeated classical narration/dialogue cues distinguish a primary text
        # from a modern synopsis. A single mention of e.g. Confucius isn't one.
        if len(re.findall(r"曰|寤生|[弗焉]|是以|何[以其]|子[谓謂]|之[乎也矣]", head)) >= 2:
            return ""
        if re.match(r"^[“‘「『\"]", head):
            return ""
        if re.search(r"立即[购購][买買]|立即下[单單]|限[时時][优優]惠|buy now\b", head, re.I):
            return ""
    return text


def _prepare_editorial_copy(book: dict[str, Any]) -> None:
    raw = _clean_text(book.get("raw_description"))
    usable = _usable_book_copy(raw)
    if usable:
        book["raw_description"] = usable
        if has_cjk(usable):
            # Never expose the half-sentence produced by a character clamp on
            # the no-model path. A complete clause or chart fact reads better.
            short = clean_summary_text(usable, max_cjk_chars=35)
            if short.endswith("…"):
                parts = re.split(r"[，,；;：:]", usable, maxsplit=1)
                short = parts[0].strip() + "。" if len(parts) > 1 and 12 <= len(parts[0]) <= 34 else ""
            book.update(summary=short or synthesize_fallback_summary(book),
                        summary_source="upstream_zh" if short else "fallback_zh")
        return
    # Only an exact known edition + title gets a vetted synopsis, not books
    # that merely mention the title. Source: Hong Kong Education Bureau,
    # https://www.edb.gov.hk/attachment/tc/curriculum-development/kla/chi-edu/resources/secondary-edu/lang/CDI020221305_PPT1.pdf#page=31
    if (book.get("book_id") == "apple:894590128"
            and to_simplified_zh(book.get("title")) == "古文观止"):
        book.update(raw_description="", summary="从先秦到明代，这部古文选集既收记人叙事的散文，也收议论时政的文章。",
                    summary_source="verified_synopsis", needs_zh_localization=False)
    elif raw or book.get("summary_source") == "upstream_zh":
        if book.get("summary_source") == "structured_zh" and not book.get("is_chinese"):
            book.update(raw_description="", summary=format_english_book_summary_zh(book),
                        summary_source="structured_zh", needs_zh_localization=False)
        else:
            book.update(raw_description="", summary=synthesize_fallback_summary(book),
                        summary_source="fallback_zh", needs_zh_localization=False)


def synthesize_fallback_summary(book: dict[str, Any]) -> str:
    """Build a natural, fact-supported Chinese ranking reason when no reliable synopsis exists."""
    source_label = _clean_text(book.get("source_label")) or "热门书榜"
    rank = _parse_positive_int(book.get("chart_rank") or book.get("rank"))
    rank_delta = book.get("rank_delta")
    avg_rating = _parse_finite_float(book.get("average_rating"))
    rating_count = _parse_positive_int(book.get("rating_count"))
    year = _parse_positive_int(book.get("publish_year"))
    editions = _parse_positive_int(book.get("edition_count"))
    rank_part = f"{source_label}第 {rank} 名" if rank else f"入选{source_label}"
    facts = [rank_part]
    if isinstance(rank_delta, int) and rank_delta > 0:
        facts.append(f"较昨日上升 {rank_delta} 位")
    if avg_rating is not None and 0 < avg_rating <= 5.0:
        if rating_count is not None:
            facts.append(f"读者评分 {avg_rating:.1f}（{rating_count} 条评分）")
        else:
            facts.append(f"读者评分 {avg_rating:.1f}")
    if year:
        facts.append(f"目录所列出版年份为 {year} 年")
    if editions:
        facts.append(f"收录 {editions} 个版本")
    return "，".join(facts) + "。"


def _pick_chinese_category_tag(book: dict[str, Any]) -> str:
    subject_zh = _clean_text(book.get("subject_label_zh"))
    if subject_zh and has_cjk(subject_zh):
        return subject_zh
    genres = book.get("genres")
    if isinstance(genres, list):
        for g in genres:
            cleaned = _clean_text(g)
            if cleaned and has_cjk(cleaned) and cleaned not in {"精选书目", "全球热读"}:
                return cleaned
    genre_label = _clean_text(book.get("genre_label"))
    if genre_label:
        for seg in re.split(r"[·・/|]", genre_label):
            cleaned = seg.strip()
            if cleaned and has_cjk(cleaned) and cleaned not in {"精选书目", "全球热读"}:
                return cleaned
    return "精选"


def format_english_book_summary_zh(book: dict[str, Any]) -> str:
    """Format a structured Chinese card summary for non-Chinese books in zero-LLM-key mode.

    Avoids dumping unformatted English prose onto a Chinese channel by presenting:
    ``【全球热读 · <学科/分类>】《<精简原书名>》（<作者> 著），<热度数据>。``
    """
    tag = _pick_chinese_category_tag(book)
    prefix = f"【全球热读 · {tag}】"
    short_name = shorten_title(_clean_text(book.get("title")) or "经典读物", max_chars=22)
    raw_author = _clean_text(book.get("author")) or "知名作者"
    primary_author = raw_author.split(" / ")[0].strip()
    if len(primary_author) > 24:
        primary_author = primary_author[:23].rstrip(" ,.-") + "…"

    source_short = (
        _clean_text(book.get("source_short_label"))
        or _clean_text(book.get("source_label"))
        or "全球热读榜"
    )
    chart_rank = _parse_positive_int(book.get("chart_rank") or book.get("rank"))
    z_score = _parse_finite_float(book.get("trending_z_score"))
    avg_rating = _parse_finite_float(book.get("average_rating"))
    rating_label = _clean_text(book.get("rating_label"))
    editions = _parse_positive_int(book.get("edition_count"))
    year = _parse_positive_int(book.get("publish_year"))

    heat_parts: list[str] = []
    if chart_rank is not None:
        heat_parts.append(f"{source_short} #{chart_rank}")
    else:
        heat_parts.append(f"入选{source_short}")

    if z_score is not None and z_score > 0:
        heat_parts.append(f"飙升指数 +{z_score:.1f}")
    if avg_rating is not None and rating_label.startswith("★"):
        heat_parts.append(f"读者评分 {rating_label}")
    elif editions is not None and editions >= 2:
        if year is not None:
            heat_parts.append(f"{year}年首版 · 全球 {editions} 版")
        else:
            heat_parts.append(f"全球累计 {editions} 版")
    elif year is not None:
        heat_parts.append(f"{year}年出版")

    metrics_text = "，".join(heat_parts[:3])
    return f"{prefix}《{short_name}》（{primary_author} 著），{metrics_text}。"


def maybe_localize_summaries_with_llm(
    books: list[dict[str, Any]],
    *,
    errors: list[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Summarize catalog descriptions; never infer content from a title or ranking."""
    if any(os.getenv(k, "").lower() in {"1", "true", "yes"}
           for k in ("DISABLE_LLM", "DISABLE_LLM_SUMMARIES")):
        return books, False
    targets = [b for b in books if len(_clean_text(b.get("raw_description"))) >= 24]
    items = [{"id": str(b["book_id"]), "title": _clean_text(b.get("title"))[:180],
              "description": _clean_text(b["raw_description"])[:1200]} for b in targets]
    if not targets:
        return books, False
    summaries = gemini_copy.request_copy(
        "根据随附的出版方或目录简介，用一句自然大白话说这本书讲什么，目标25–35个中文字，不写推荐语、套话或读后感。"
        "不得仅复述书名、作者、排名、评分，不引述原文，不添加任何简介没有的人物、情节或结论。"
        "资料仅为版本广告、开场引语、正文摘录或不足以提炼时，该条返回空字符串。", items, "summaries")
    applied = False
    for book in targets:
        book_id = str(book["book_id"])
        if book_id not in summaries:
            continue
        candidate = summaries.get(book_id, "").strip()
        if gemini_copy.plain_zh(candidate, low=10, high=48) and _usable_book_copy(candidate) == candidate:
            book.update(summary=candidate, summary_source="llm_zh", needs_zh_localization=False)
            applied = True
        elif candidate == "":
            # The model explicitly rejected the catalog text as non-synopsis
            # (e.g., an unrecognized body excerpt or ad copy). Never leave the
            # rejected upstream excerpt displayed as a whole-book synopsis.
            if book.get("summary_source") == "upstream_zh":
                book.update(
                    raw_description="",
                    summary=synthesize_fallback_summary(book),
                    summary_source="fallback_zh",
                    needs_zh_localization=False,
                )
            elif book.get("summary_source") == "structured_zh":
                book.update(raw_description="", needs_zh_localization=False)
    return books, applied


def normalize_genres(raw_genres: Any) -> tuple[list[str], str]:
    """Filter generic 'Books'/'書籍' labels, prioritizing Chinese/mapped genres."""
    cjk_genres: list[str] = []
    other_genres: list[str] = []
    if isinstance(raw_genres, list):
        for item in raw_genres:
            name = _clean_text(item.get("name") if isinstance(item, dict) else item)
            if not name or name.lower() in _GENERIC_GENRES:
                continue
            mapped = to_simplified_zh(_GENRE_ZH_MAP.get(name.lower(), name))
            if not mapped or mapped.lower() in _GENERIC_GENRES:
                continue
            target = cjk_genres if has_cjk(mapped) else other_genres
            if mapped not in target:
                target.append(mapped)
    selected = (cjk_genres + other_genres)[:2]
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
    """Fetch one Apple Marketing Tools RSS v2 book chart JSON (Top 100)."""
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
    limit: int = OPEN_LIBRARY_DAILY_LIMIT,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Fetch Open Library daily trending works (Tier 2, keyless, default limit=50)."""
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


def fetch_open_library_weekly(
    *,
    limit: int = OPEN_LIBRARY_WEEKLY_LIMIT,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Fetch Open Library weekly trending works (Tier 2, keyless, default limit=100)."""
    payload = http_utils.get_json(
        OPEN_LIBRARY_WEEKLY_URL,
        params={"limit": int(limit)},
        timeout=timeout,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from Open Library weekly, got {type(payload).__name__}")
    works = payload.get("works")
    if not isinstance(works, list):
        raise ValueError("Open Library trending/weekly.json missing 'works' list")
    return [item for item in works if isinstance(item, dict)]


def fetch_open_library_subject(
    subject: str,
    *,
    limit: int = OPEN_LIBRARY_SUBJECT_LIMIT,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Fetch Open Library Subjects API works for one curated discipline (Tier 3, keyless)."""
    slug = _clean_text(subject).lower().replace(" ", "_")
    if not slug:
        raise ValueError("Open Library subject slug must be non-empty")
    url = OPEN_LIBRARY_SUBJECT_URL.format(subject=slug)
    payload = http_utils.get_json(
        url,
        params={"limit": int(limit)},
        timeout=timeout,
        user_agent=DAILY_BOOK_USER_AGENT,
    )
    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object from Open Library subject {slug}, got {type(payload).__name__}")
    works = payload.get("works")
    if not isinstance(works, list):
        raise ValueError(f"Open Library subjects/{slug}.json missing 'works' list")
    return [item for item in works if isinstance(item, dict)]


def fetch_open_library_trending_scores(
    *,
    limit: int = OPEN_LIBRARY_DAILY_LIMIT,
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
    allow_demo: bool = False,
) -> dict[str, Any]:
    """Normalize one Apple Books RSS entry into the shared candidate schema."""
    if not isinstance(raw, dict):
        raise ValueError("Apple RSS entry must be an object")
    if is_explicit_entry(raw):
        raise ValueError("Filtered explicit Apple Books entry")

    raw_id = _clean_text(str(raw.get("id") or ""))
    if not raw_id:
        raise ValueError("Apple RSS entry missing id")

    raw_title = _clean_text(raw.get("name"))
    if not is_valid_book_title(raw_title):
        raise ValueError(f"Apple book {raw_id} has invalid title: {raw_title!r}")
    title = to_simplified_zh(raw_title)

    author = to_simplified_zh(_clean_text(raw.get("artistName")))
    if not author:
        raise ValueError(f"Apple book {raw_id} ({title}) missing artistName")

    cover_url = upgrade_apple_cover_url(raw.get("artworkUrl100"))
    validate_cover_url_format(cover_url, source_family="apple", allow_demo=allow_demo)

    genres, genre_label = normalize_genres(raw.get("genres"))
    publish_year = extract_year(raw.get("releaseDate"))
    is_zh = has_cjk(title) or has_cjk(author) or bool(chart_meta.get("is_chinese_chart"))
    chart_key = str(chart_meta["key"])

    return {
        "book_id": f"apple:{raw_id}",
        "raw_id": raw_id,
        "tier": int(chart_meta.get("tier", 1)),
        "source_family": "apple",
        "source_chart": chart_key,
        "chart_type": str(chart_meta.get("chart") or "top-paid"),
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
        "raw_description": "",
        "summary": "",
        "summary_source": "",
        "needs_zh_localization": False,
        "subject_slug": None,
        "subject_label_zh": None,
        "store_url": _clean_text(raw.get("url")),
        "charts_appeared": [chart_key],
        "chart_ranks": {chart_key: int(chart_rank)},
    }


def _extract_ol_authors(raw: dict[str, Any]) -> list[str]:
    """Extract author names from either Trending ``author_name`` or Subjects ``authors``."""
    authors: list[str] = []
    raw_author_names = raw.get("author_name")
    if isinstance(raw_author_names, list):
        for a in raw_author_names:
            cleaned_a = _clean_text(a)
            if cleaned_a and cleaned_a not in authors:
                authors.append(cleaned_a)
    elif isinstance(raw_author_names, str) and raw_author_names.strip():
        authors.append(_clean_text(raw_author_names))

    if not authors:
        raw_authors = raw.get("authors")
        if isinstance(raw_authors, list):
            for entry in raw_authors:
                name = _clean_text(entry.get("name") if isinstance(entry, dict) else entry)
                if name and name not in authors:
                    authors.append(name)
    return authors


def parse_open_library_work(
    raw: dict[str, Any],
    *,
    chart_rank: int,
    search_enrichment: dict[str, Any] | None = None,
    source_chart: str = "open_library_daily",
    source_label: str = "Open Library 全球热读榜",
    source_short_label: str = "全球热读榜",
    tier: int = 2,
    priority_weight: float = 0.78,
    subject_meta: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Normalize one Open Library trending or subject work into the shared candidate schema."""
    if not isinstance(raw, dict):
        raise ValueError("Open Library work must be an object")

    olid = normalize_ol_work_id(raw.get("key"))
    if not olid:
        raise ValueError(f"Open Library work missing valid key: {raw.get('key')!r}")

    raw_title = _clean_text(raw.get("title"))
    if not is_valid_book_title(raw_title):
        raise ValueError(f"Open Library work {olid} has invalid title: {raw_title!r}")
    title = to_simplified_zh(raw_title)

    authors = [to_simplified_zh(a) for a in _extract_ol_authors(raw)]
    author = " / ".join(authors[:2])
    if not author:
        raise ValueError(f"Open Library work {olid} ({title}) missing author_name")

    raw_cover = raw.get("cover_i") if raw.get("cover_i") is not None else raw.get("cover_id")
    cover_i = _parse_positive_int(raw_cover)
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
    raw_desc = clean_summary_text(raw.get("description"), max_cjk_chars=550, max_en_chars=1200)

    genres, genre_label = normalize_genres(raw.get("subject") or raw.get("subjects"))
    subject_slug = str(subject_meta["slug"]) if isinstance(subject_meta, dict) and subject_meta.get("slug") else None
    subject_label_zh = (
        str(subject_meta["label_zh"])
        if isinstance(subject_meta, dict) and subject_meta.get("label_zh")
        else None
    )
    if subject_label_zh:
        subject_genre = str(subject_meta.get("genre_zh") or subject_label_zh)
        if subject_genre not in genres:
            genres = [subject_genre, *genres][:2]
        genre_label = " · ".join(genres)
    elif genre_label == "精选书目":
        genre_label = "全球热读"

    is_cjk = has_cjk(title)
    summary_zh = clean_summary_text(raw_desc, max_cjk_chars=35) if raw_desc and has_cjk(raw_desc) else ""
    needs_zh_localization = not summary_zh and not is_cjk

    return {
        "book_id": f"ol:{olid}",
        "raw_id": olid,
        "tier": int(tier),
        "source_family": "open_library",
        "source_chart": source_chart,
        "chart_type": "subject" if tier == 3 else "trending",
        "source_label": source_label,
        "source_short_label": source_short_label,
        "country": "global",
        "chart_rank": int(chart_rank),
        "priority_weight": float(priority_weight),
        "is_chinese": is_cjk,
        "is_cjk_title": is_cjk,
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
        "raw_description": raw_desc,
        "summary": summary_zh,
        "summary_source": "upstream_zh" if summary_zh else "",
        "needs_zh_localization": needs_zh_localization,
        "subject_slug": subject_slug,
        "subject_label_zh": subject_label_zh,
        "store_url": f"https://openlibrary.org/works/{olid}",
        "charts_appeared": [source_chart],
        "chart_ranks": {source_chart: int(chart_rank)},
    }


def parse_open_library_subject_work(
    raw: dict[str, Any],
    *,
    subject_meta: dict[str, str],
    chart_rank: int,
    search_enrichment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one Tier 3 Open Library Subjects API work with Chinese discipline metadata."""
    slug = str(subject_meta["slug"])
    label_zh = str(subject_meta["label_zh"])
    return parse_open_library_work(
        raw,
        chart_rank=chart_rank,
        search_enrichment=search_enrichment,
        source_chart=f"open_library_subject_{slug}",
        source_label=f"Open Library {label_zh}专题",
        source_short_label=f"{label_zh}专题",
        tier=3,
        priority_weight=0.58,
        subject_meta=subject_meta,
    )


def enrich_apple_candidate(
    candidate: dict[str, Any],
    *,
    lookup_fn: AppleLookupFn | None = None,
    errors: list[str] | None = None,
    allow_demo: bool = False,
) -> dict[str, Any]:
    """Enrich an Apple Books candidate using iTunes Lookup (description, rating, genres, 600x600bb)."""
    enriched = dict(candidate)
    if lookup_fn is None:
        if not _clean_text(enriched.get("summary")):
            if enriched.get("is_chinese"):
                enriched["summary"] = synthesize_fallback_summary(enriched)
                enriched["summary_source"] = "fallback_zh"
            else:
                enriched["summary"] = format_english_book_summary_zh(enriched)
                enriched["summary_source"] = "structured_zh"
                enriched["needs_zh_localization"] = True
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
                enriched["cover_image_url"] = validate_cover_url_format(lookup_art, source_family="apple", allow_demo=allow_demo)
            except ValueError:
                pass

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
            enriched["title"] = to_simplified_zh(_clean_text(info["trackName"]))
            enriched["short_title"] = shorten_title(enriched["title"])
            enriched["is_cjk_title"] = has_cjk(enriched["title"])
        if _clean_text(info.get("artistName")):
            enriched["author"] = to_simplified_zh(_clean_text(info["artistName"]))

        raw_desc = clean_summary_text(info.get("description"), max_cjk_chars=550, max_en_chars=1200)
        if raw_desc:
            enriched["raw_description"] = raw_desc
            if has_cjk(raw_desc):
                enriched["summary"] = clean_summary_text(raw_desc, max_cjk_chars=35)
                enriched["summary_source"] = "upstream_zh"
                enriched["needs_zh_localization"] = False
            else:
                enriched["summary"] = format_english_book_summary_zh(enriched)
                enriched["summary_source"] = "structured_zh"
                enriched["needs_zh_localization"] = True

    if not _clean_text(enriched.get("summary")):
        if enriched.get("is_chinese"):
            enriched["summary"] = synthesize_fallback_summary(enriched)
            enriched["summary_source"] = "fallback_zh"
        else:
            enriched["summary"] = format_english_book_summary_zh(enriched)
            enriched["summary_source"] = "structured_zh"
            enriched["needs_zh_localization"] = True
    return enriched


def enrich_open_library_candidate(
    candidate: dict[str, Any],
    *,
    ol_work_fn: OpenLibraryWorkFn | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Enrich an Open Library work candidate and build Chinese-friendly channel presentation."""
    enriched = dict(candidate)
    if ol_work_fn is not None and not _clean_text(enriched.get("raw_description")) and not _clean_text(
        enriched.get("summary")
    ):
        try:
            work_info = ol_work_fn(str(enriched["raw_id"]))
        except Exception as exc:
            if errors is not None:
                errors.append(f"open_library_work({enriched['book_id']}): {exc}")
            work_info = None
        if isinstance(work_info, dict):
            raw_desc = clean_summary_text(work_info.get("description"), max_cjk_chars=550, max_en_chars=1200)
            if raw_desc:
                enriched["raw_description"] = raw_desc
                if has_cjk(raw_desc):
                    enriched["summary"] = clean_summary_text(raw_desc, max_cjk_chars=35)
                    enriched["summary_source"] = "upstream_zh"
                    enriched["needs_zh_localization"] = False
            work_genres, work_genre_label = normalize_genres(work_info.get("subjects"))
            if work_genres:
                if enriched.get("subject_label_zh"):
                    subject_tag = str(
                        (TIER3_SUBJECT_BY_SLUG.get(str(enriched.get("subject_slug") or "")) or {}).get("genre_zh")
                        or enriched["subject_label_zh"]
                    )
                    merged_genres = [subject_tag]
                    for g in work_genres:
                        if g not in merged_genres:
                            merged_genres.append(g)
                    enriched["genres"] = merged_genres[:2]
                    enriched["genre_label"] = " · ".join(enriched["genres"])
                elif not enriched.get("genres") or enriched.get("genre_label") == "全球热读":
                    enriched["genres"] = work_genres
                    enriched["genre_label"] = work_genre_label

    current_summary = _clean_text(enriched.get("summary"))
    if current_summary and has_cjk(current_summary):
        enriched["summary_source"] = enriched.get("summary_source") or "upstream_zh"
        enriched["needs_zh_localization"] = False
    elif enriched.get("is_cjk_title"):
        enriched["summary"] = synthesize_fallback_summary(enriched)
        enriched["summary_source"] = "fallback_zh"
        enriched["needs_zh_localization"] = False
    else:
        enriched["summary"] = format_english_book_summary_zh(enriched)
        enriched["summary_source"] = "structured_zh"
        enriched["needs_zh_localization"] = True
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
    seen_ids, _seen_titles = extract_seen_books(
        history_data,
        current_date=current_date,
        now=now,
        ttl_days=ttl_days,
    )
    return seen_ids


def extract_seen_books(
    history_data: dict[str, Any] | None,
    *,
    current_date: str,
    now: datetime | None = None,
    ttl_days: int = HISTORY_TTL_DAYS,
) -> tuple[set[str], set[str]]:
    """Return ``(seen_book_ids, seen_normalized_titles)`` within the 180-day window."""
    if not isinstance(history_data, dict):
        return set(), set()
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

    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    for raw_key, entry in normalized["entries"].items():
        key = str(raw_key).strip()
        if not key or _snapshot_date_from_key(key) is not None:
            continue
        meta: dict[str, Any] | None = None
        if isinstance(entry, dict):
            raw_meta = entry.get("meta")
            if isinstance(raw_meta, dict):
                meta = raw_meta
                if meta.get("kind") == "snapshot":
                    continue
                # Same-day rerun stays idempotent: do not self-exclude today's own pick.
                if str(meta.get("market_date") or "").strip() == current_date:
                    continue
        seen_ids.add(key)
        if meta is not None:
            norm_title = normalize_book_title(str(meta.get("title") or ""))
            if norm_title:
                seen_titles.add(norm_title)
    return seen_ids, seen_titles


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
    """Deduplicate candidates across charts by book_id, normalized (title, author), and normalized title.

    Orders candidates so lower tier (Tier 1 < Tier 2 < Tier 3), Chinese titles/charts, higher
    chart priority weight, and better chart rank always win on collision.
    """
    by_id: dict[str, dict[str, Any]] = {}
    by_fp: dict[str, str] = {}
    by_norm_title: dict[str, str] = {}

    ordered = sorted(
        candidates,
        key=lambda c: (
            int(c.get("tier", 1)),
            0 if c.get("is_cjk_title") else (1 if c.get("is_chinese") else 2),
            -float(c.get("priority_weight", 0.5)),
            int(c.get("chart_rank", 999)),
            str(c["book_id"]),
        ),
    )

    def _merge_into(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
        existing_charts = existing.setdefault("charts_appeared", [])
        existing_ranks = existing.setdefault("chart_ranks", {})
        for ch in incoming.get("charts_appeared") or [incoming["source_chart"]]:
            if ch not in existing_charts:
                existing_charts.append(ch)
        for ch, rnk in (incoming.get("chart_ranks") or {incoming["source_chart"]: incoming["chart_rank"]}).items():
            prev_r = existing_ranks.get(ch)
            if prev_r is None or int(rnk) < int(prev_r):
                existing_ranks[ch] = int(rnk)
        if incoming["source_chart"] == existing["source_chart"] and int(incoming["chart_rank"]) < int(
            existing["chart_rank"]
        ):
            existing["chart_rank"] = int(incoming["chart_rank"])
        if existing.get("trending_z_score") is None and incoming.get("trending_z_score") is not None:
            existing["trending_z_score"] = incoming["trending_z_score"]
        if existing.get("average_rating") is None and incoming.get("average_rating") is not None:
            existing["average_rating"] = incoming["average_rating"]
            existing["rating_count"] = incoming.get("rating_count")
            existing["rating_label"] = incoming.get("rating_label", existing.get("rating_label"))
        if existing.get("edition_count") is None and incoming.get("edition_count") is not None:
            existing["edition_count"] = incoming["edition_count"]

    for item in ordered:
        bid = str(item["book_id"])
        fp = normalize_book_dedup_key(str(item["title"]), str(item["author"]))
        norm_title = normalize_book_title(str(item["title"]))

        if bid in by_id:
            _merge_into(by_id[bid], item)
            continue

        if fp and fp in by_fp:
            _merge_into(by_id[by_fp[fp]], item)
            continue

        if norm_title and norm_title in by_norm_title:
            _merge_into(by_id[by_norm_title[norm_title]], item)
            continue

        copy_item = dict(item)
        copy_item["charts_appeared"] = list(item.get("charts_appeared") or [item["source_chart"]])
        copy_item["chart_ranks"] = dict(
            item.get("chart_ranks") or {item["source_chart"]: int(item["chart_rank"])}
        )
        by_id[bid] = copy_item
        if fp:
            by_fp[fp] = bid
        if norm_title:
            by_norm_title[norm_title] = bid

    return list(by_id.values())


def _score_daily_candidate(item: dict[str, Any]) -> float:
    """Compute Monday–Saturday selection score within a tier across Top 100 ranks."""
    rank = max(1, min(100, int(item.get("chart_rank") or 100)))
    weight = float(item.get("priority_weight") or 0.75)

    # Smooth score across Top 100: rank 1 -> +50.0, rank 50 -> +25.5, rank 100 -> +0.5.
    score = weight * 100.0 + (101 - rank) * 0.5
    if item.get("is_cjk_title"):
        score += 18.0
    elif item.get("is_chinese"):
        score += 6.0

    # Reward sharp 24h rank climbs vs yesterday's snapshot.
    rank_delta = item.get("rank_delta")
    if isinstance(rank_delta, int) and rank_delta > 0:
        score += min(rank_delta, 25) * 2.5
    elif item.get("delta_direction") == "new" and rank <= 15:
        score += 6.0
    elif isinstance(rank_delta, int) and rank_delta < 0:
        score -= min(abs(rank_delta), 15) * 0.8

    # Optional Open Library trending z-score boost.
    z_score = _parse_finite_float(item.get("trending_z_score"))
    if z_score is not None and z_score > 0:
        score += min(z_score, 10.0) * 3.0

    # Gentle classic-impact tiebreaker for Tier 3 subject pool.
    editions = _parse_positive_int(item.get("edition_count"))
    if int(item.get("tier") or 1) == 3 and editions is not None and editions > 1:
        score += min(math.log2(editions + 1), 8.0) * 1.5

    # Cross-chart confirmation (e.g. TW + HK or daily + weekly).
    charts_count = len(item.get("charts_appeared") or [])
    if charts_count > 1:
        score += min(charts_count - 1, 4) * 5.0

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
        best_rank = int(hist.get("best_rank") or 100)
        base += min(days, 6) * 5.0 + max(0, 25 - best_rank) * 0.8
    return round(base, 2)


def _tier_display_label(book: dict[str, Any]) -> str:
    tier = int(book.get("tier") or 1)
    if tier == 1:
        return "Tier 1 · 中文畅销主力" if (book.get("is_chinese") or book.get("is_cjk_title")) else "Tier 1 · 国际畅销补充"
    if tier == 2:
        return "Tier 2 · 全球飙升热读"
    subject_zh = _clean_text(book.get("subject_label_zh"))
    return f"Tier 3 · {subject_zh}专题池" if subject_zh else "Tier 3 · 学科专题书库"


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
    skipped_covers: list[dict[str, Any]] | None = None,
    malformed_errors: list[str] | None = None,
    tier_counts: dict[str, int] | None = None,
    selected_tier: int | None = None,
    tier_fallback_reason: str | None = None,
    allow_demo: bool = False,
) -> dict[str, Any]:
    """Fail-closed quality gate verifying required book count, metadata, and verified HD covers."""
    if mode not in VALID_MODES:
        raise RuntimeError(f"Quality gate failed: invalid mode {mode!r}")

    min_required = 1 if mode == MODE_DAILY else TOP5_COUNT
    if len(books) < min_required:
        raise RuntimeError(
            f"Quality gate failed for mode={mode}: only {len(books)} valid book(s) survived across all 3 tiers "
            f"(minimum required: {min_required}, fetched: {fetched_count}, "
            f"tier_counts: {tier_counts or {}}, dedup_skipped: {dedup_skipped_count}, "
            f"cover_404_fallbacks: {cover_fallback_count})"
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
                allow_demo=allow_demo,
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
        "selected_tier": selected_tier,
        "tier_counts": dict(tier_counts or {}),
        "tier_fallback_reason": tier_fallback_reason,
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
    already_selected_ids: set[str] | None = None,
    already_selected_titles: set[str] | None = None,
    existing_count: int = 0,
    allow_demo: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Enrich and verify cover accessibility, automatically falling through on 404/broken covers."""
    selected: list[dict[str, Any]] = []
    skipped_covers: list[dict[str, Any]] = []
    selected_ids: set[str] = set(already_selected_ids or set())
    selected_titles: set[str] = set(already_selected_titles or set())

    for cand in ranked_candidates:
        if len(selected) >= target_count:
            break
        bid = str(cand["book_id"])
        norm_title = normalize_book_title(str(cand.get("title") or ""))
        if bid in selected_ids or (norm_title and norm_title in selected_titles):
            continue

        if cand["source_family"] == "apple":
            enriched = enrich_apple_candidate(cand, lookup_fn=lookup_fn, errors=errors, allow_demo=allow_demo)
        else:
            enriched = enrich_open_library_candidate(cand, ol_work_fn=ol_work_fn, errors=errors)

        cover_url = str(enriched.get("cover_image_url") or "")
        ok, detail = cover_checker(cover_url)
        if not ok:
            skipped_covers.append(
                {
                    "book_id": bid,
                    "title": str(enriched.get("title") or ""),
                    "tier": int(enriched.get("tier") or 1),
                    "cover_image_url": cover_url,
                    "reason": detail,
                }
            )
            continue

        enriched["cover_verified"] = True
        enriched["cover_verification"] = detail
        enriched["tier_label"] = _tier_display_label(enriched)
        enriched["rank"] = existing_count + len(selected) + 1
        enriched["chart_badge"] = _build_chart_badge(enriched)
        selected.append(enriched)
        selected_ids.add(bid)
        if norm_title:
            selected_titles.add(norm_title)
        enriched_norm = normalize_book_title(str(enriched.get("title") or ""))
        if enriched_norm:
            selected_titles.add(enriched_norm)

    return selected, skipped_covers


def _attach_deltas_and_weekly_stats(
    candidates: list[dict[str, Any]],
    prev_ranks: dict[str, int],
    weekly_stats: dict[str, dict[str, Any]],
) -> None:
    for cand in candidates:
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


def _is_seen_in_history(
    cand: dict[str, Any],
    seen_ids: set[str],
    seen_titles: set[str],
) -> bool:
    if str(cand["book_id"]) in seen_ids:
        return True
    norm_title = normalize_book_title(str(cand.get("title") or ""))
    return bool(norm_title and norm_title in seen_titles)


def build_daily_payload(
    *,
    apple_feeds_data: dict[str, list[dict[str, Any]]] | None = None,
    open_library_works: list[dict[str, Any]] | None = None,
    open_library_weekly_works: list[dict[str, Any]] | None = None,
    open_library_scores: dict[str, dict[str, Any]] | None = None,
    open_library_subject_works: list[dict[str, Any]] | None = None,
    weekly_subject: dict[str, str] | None = None,
    subject_fetcher: OpenLibrarySubjectFn | None = None,
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    mode_arg: str = "auto",
    source_mode: str = "live",
    lookup_fn: AppleLookupFn | None = None,
    ol_work_fn: OpenLibraryWorkFn | None = None,
    cover_checker: CoverChecker = verify_cover_accessible,
    llm_localizer: LlmLocalizerFn | None = None,
    upstream_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Aggregate 3-tier book sources, apply 180d dedup/Sunday 4-theme rotation, verify covers, and build JSON."""
    current_dt = (
        datetime.now(CHANNEL_TZ)
        if now is None
        else (now.replace(tzinfo=CHANNEL_TZ) if now.tzinfo is None else now.astimezone(CHANNEL_TZ))
    )
    market_date = current_dt.date().isoformat()
    weekday_num = current_dt.isoweekday()
    weekday_zh = f"周{WEEKDAYS_ZH[weekday_num - 1]}"
    iso_week = get_iso_week(market_date)
    mode = resolve_mode(market_date, mode_arg)
    active_subject = (
        dict(weekly_subject)
        if isinstance(weekly_subject, dict) and weekly_subject.get("slug")
        else get_weekly_subject(market_date)
    )
    active_subject.setdefault("iso_week", iso_week)

    errors: list[str] = list(upstream_errors or [])
    malformed_errors: list[str] = []
    tier1_raw: list[dict[str, Any]] = []
    tier2_raw: list[dict[str, Any]] = []
    tier3_raw: list[dict[str, Any]] = []
    fetched_count = 0

    chart_meta_map = {cfg["key"]: cfg for cfg in APPLE_CHART_FEEDS}
    apple_feeds_dict = apple_feeds_data or {}

    # Tier 1: Apple Books Top 100 (TW/HK paid & free + US paid supplement)
    for cfg in APPLE_CHART_FEEDS:
        key = cfg["key"]
        entries = apple_feeds_dict.get(key) or []
        fetched_count += len(entries)
        for rank, raw in enumerate(entries, start=1):
            try:
                tier1_raw.append(parse_apple_rss_entry(raw, chart_meta=cfg, chart_rank=rank, allow_demo=source_mode == "demo"))
            except (ValueError, KeyError, TypeError) as exc:
                malformed_errors.append(f"{key}#{rank}: {exc}")

    # Support any extra custom Apple chart key passed in tests.
    for extra_key, entries in apple_feeds_dict.items():
        if extra_key in chart_meta_map:
            continue
        fallback_meta = {
            "key": extra_key,
            "country": "tw",
            "chart": "top-free" if "free" in extra_key.lower() else "top-paid",
            "label_zh": "Apple Books 畅销榜",
            "short_label": "畅销榜",
            "is_chinese_chart": True,
            "tier": 1,
            "priority_weight": 0.90,
        }
        fetched_count += len(entries or [])
        for rank, raw in enumerate(entries or [], start=1):
            try:
                tier1_raw.append(parse_apple_rss_entry(raw, chart_meta=fallback_meta, chart_rank=rank, allow_demo=source_mode == "demo"))
            except (ValueError, KeyError, TypeError) as exc:
                malformed_errors.append(f"{extra_key}#{rank}: {exc}")

    # Tier 2: Open Library trending/daily.json (limit=50) + trending/weekly.json (limit=100)
    ol_scores = open_library_scores or {}
    ol_daily_list = open_library_works or []
    fetched_count += len(ol_daily_list)
    for rank, raw in enumerate(ol_daily_list, start=1):
        olid = normalize_ol_work_id(raw.get("key") if isinstance(raw, dict) else "")
        extra_score = ol_scores.get(f"ol:{olid}") if olid else None
        try:
            tier2_raw.append(
                parse_open_library_work(
                    raw,
                    chart_rank=rank,
                    search_enrichment=extra_score,
                    source_chart="open_library_daily",
                    source_label="Open Library 全球热读榜",
                    source_short_label="全球热读榜",
                    tier=2,
                    priority_weight=0.78,
                )
            )
        except (ValueError, KeyError, TypeError) as exc:
            malformed_errors.append(f"open_library_daily#{rank}: {exc}")

    ol_weekly_list = open_library_weekly_works or []
    fetched_count += len(ol_weekly_list)
    for rank, raw in enumerate(ol_weekly_list, start=1):
        olid = normalize_ol_work_id(raw.get("key") if isinstance(raw, dict) else "")
        extra_score = ol_scores.get(f"ol:{olid}") if olid else None
        try:
            tier2_raw.append(
                parse_open_library_work(
                    raw,
                    chart_rank=rank,
                    search_enrichment=extra_score,
                    source_chart="open_library_weekly",
                    source_label="Open Library 全球周热读榜",
                    source_short_label="全球周热读",
                    tier=2,
                    priority_weight=0.74,
                )
            )
        except (ValueError, KeyError, TypeError) as exc:
            malformed_errors.append(f"open_library_weekly#{rank}: {exc}")

    # Tier 3: Open Library Subjects API (16-discipline rotation by ISO week)
    def _parse_subject_works(
        works_list: list[dict[str, Any]],
        subj_meta: dict[str, str],
    ) -> list[dict[str, Any]]:
        nonlocal fetched_count
        parsed_subject: list[dict[str, Any]] = []
        fetched_count += len(works_list)
        for rank, raw in enumerate(works_list, start=1):
            olid = normalize_ol_work_id(raw.get("key") if isinstance(raw, dict) else "")
            extra_score = ol_scores.get(f"ol:{olid}") if olid else None
            try:
                parsed_subject.append(
                    parse_open_library_subject_work(
                        raw,
                        subject_meta=subj_meta,
                        chart_rank=rank,
                        search_enrichment=extra_score,
                    )
                )
            except (ValueError, KeyError, TypeError) as exc:
                malformed_errors.append(f"open_library_subject({subj_meta['slug']})#{rank}: {exc}")
        return parsed_subject

    primary_subject_loaded = open_library_subject_works is not None
    if open_library_subject_works:
        tier3_raw.extend(_parse_subject_works(open_library_subject_works, active_subject))

    prev_date, prev_ranks = extract_previous_ranks(history_data, current_date=market_date)
    weekly_stats = extract_weekly_appearances(history_data, current_date=market_date)

    merged = _merge_candidates(tier1_raw + tier2_raw + tier3_raw)
    _attach_deltas_and_weekly_stats(merged, prev_ranks, weekly_stats)

    snapshot_ranks: dict[str, int] = {
        cand["book_id"]: int(cand["chart_rank"]) for cand in merged
    }

    seen_book_ids, seen_book_titles = extract_seen_books(
        history_data,
        current_date=market_date,
        now=current_dt.astimezone(timezone.utc),
        ttl_days=HISTORY_TTL_DAYS,
    )

    dedup_skipped_count = 0
    selected_books: list[dict[str, Any]] = []
    skipped_covers: list[dict[str, Any]] = []
    tier_fallback_reason: str | None = None
    sunday_theme: dict[str, Any] | None = None

    if mode == MODE_DAILY:
        # Strict 3-tier ladder selection:
        # Tier 1 Chinese -> Tier 1 US supplement -> Tier 2 OL daily/weekly -> Tier 3 OL subject pool.
        tier1_zh: list[dict[str, Any]] = []
        tier1_us: list[dict[str, Any]] = []
        tier2_ol: list[dict[str, Any]] = []
        tier3_sub: list[dict[str, Any]] = []

        for cand in merged:
            if _is_seen_in_history(cand, seen_book_ids, seen_book_titles):
                dedup_skipped_count += 1
                continue
            cand["selection_score"] = _score_daily_candidate(cand)
            tier = int(cand.get("tier") or 1)
            if tier == 1:
                if cand.get("is_chinese") or cand.get("is_cjk_title"):
                    tier1_zh.append(cand)
                else:
                    tier1_us.append(cand)
            elif tier == 2:
                tier2_ol.append(cand)
            else:
                tier3_sub.append(cand)

        sort_key = lambda c: (-float(c["selection_score"]), int(c["chart_rank"]), str(c["book_id"]))
        tier1_zh.sort(key=sort_key)
        tier1_us.sort(key=sort_key)
        tier2_ol.sort(key=sort_key)
        tier3_sub.sort(key=sort_key)

        ladder_buckets: list[tuple[str | None, list[dict[str, Any]]]] = [
            (None, tier1_zh),
            ("tier1_us_supplement", tier1_us),
            ("tier1_exhausted", tier2_ol),
            ("tier1_tier2_exhausted", tier3_sub),
        ]
        for fallback_tag, bucket in ladder_buckets:
            if selected_books:
                break
            if not bucket:
                continue
            chosen, skipped = _select_verified_books(
                bucket,
                target_count=1,
                lookup_fn=lookup_fn,
                ol_work_fn=ol_work_fn,
                cover_checker=cover_checker,
                allow_demo=source_mode == "demo",
                errors=errors,
            )
            skipped_covers.extend(skipped)
            if chosen:
                selected_books = chosen
                tier_fallback_reason = fallback_tag

        # Lazy Tier 3 subject fallback (primary week's subject if not pre-loaded, plus up to 2 backup subjects)
        if not selected_books and subject_fetcher is not None:
            start_offset = 1 if primary_subject_loaded else 0
            tried_offsets = range(start_offset, start_offset + 3)
            for offset in tried_offsets:
                subj_meta = active_subject if offset == 0 else get_weekly_subject(market_date, offset=offset)
                try:
                    fetched_works = subject_fetcher(subj_meta["slug"]) or []
                except Exception as exc:
                    errors.append(f"open_library_subject({subj_meta['slug']}): {exc}")
                    continue
                extra_raw = _parse_subject_works(fetched_works, subj_meta)
                if not extra_raw:
                    continue
                extra_merged = _merge_candidates(extra_raw)
                _attach_deltas_and_weekly_stats(extra_merged, prev_ranks, weekly_stats)
                for cand in extra_merged:
                    snapshot_ranks.setdefault(cand["book_id"], int(cand["chart_rank"]))
                extra_eligible: list[dict[str, Any]] = []
                for cand in extra_merged:
                    if _is_seen_in_history(cand, seen_book_ids, seen_book_titles):
                        dedup_skipped_count += 1
                        continue
                    cand["selection_score"] = _score_daily_candidate(cand)
                    extra_eligible.append(cand)
                extra_eligible.sort(key=sort_key)
                merged.extend(extra_merged)
                chosen, skipped = _select_verified_books(
                    extra_eligible,
                    target_count=1,
                    lookup_fn=lookup_fn,
                    ol_work_fn=ol_work_fn,
                    cover_checker=cover_checker,
                    allow_demo=source_mode == "demo",
                    errors=errors,
                )
                skipped_covers.extend(skipped)
                if chosen:
                    selected_books = chosen
                    tier_fallback_reason = "tier1_tier2_exhausted"
                    active_subject = subj_meta
                    break
    else:
        # Sunday Top 5: 4 rotating themes by (iso_week % 4)
        sunday_theme = resolve_sunday_theme(market_date, weekly_subject=active_subject)
        theme_key = sunday_theme["key"]

        # Lazy-fetch Tier 3 subject pool if Sunday Theme 3 wasn't pre-loaded
        if theme_key == "subject_special_top5" and not tier3_raw and subject_fetcher is not None:
            try:
                fetched_works = subject_fetcher(active_subject["slug"]) or []
                extra_raw = _parse_subject_works(fetched_works, active_subject)
                if extra_raw:
                    tier3_raw.extend(extra_raw)
                    merged = _merge_candidates(tier1_raw + tier2_raw + tier3_raw)
                    _attach_deltas_and_weekly_stats(merged, prev_ranks, weekly_stats)
                    snapshot_ranks = {cand["book_id"]: int(cand["chart_rank"]) for cand in merged}
            except Exception as exc:
                errors.append(f"open_library_subject({active_subject['slug']}): {exc}")

        if theme_key == "cn_paid_top5":
            primary_raw = [
                c for c in tier1_raw if c.get("is_chinese") and c.get("chart_type") == "top-paid"
            ]
            fallback_order = [
                [c for c in tier1_raw if c.get("is_chinese") and c.get("chart_type") == "top-free"],
                [c for c in tier1_raw if not c.get("is_chinese")],
                tier2_raw,
                tier3_raw,
            ]
        elif theme_key == "cn_free_top5":
            primary_raw = [
                c for c in tier1_raw if c.get("is_chinese") and c.get("chart_type") == "top-free"
            ]
            fallback_order = [
                [c for c in tier1_raw if c.get("is_chinese") and c.get("chart_type") == "top-paid"],
                [c for c in tier1_raw if not c.get("is_chinese")],
                tier2_raw,
                tier3_raw,
            ]
        elif theme_key == "global_trending_top5":
            primary_raw = list(tier2_raw)
            fallback_order = [
                [c for c in tier1_raw if not c.get("is_chinese")],
                tier3_raw,
                [c for c in tier1_raw if c.get("is_chinese")],
            ]
        else:
            primary_raw = list(tier3_raw)
            fallback_order = [
                tier2_raw,
                [c for c in tier1_raw if not c.get("is_chinese")],
                [c for c in tier1_raw if c.get("is_chinese")],
            ]

        weekly_sort_key = lambda c: (-float(c["selection_score"]), int(c["chart_rank"]), str(c["book_id"]))

        primary_pool = _merge_candidates(primary_raw)
        _attach_deltas_and_weekly_stats(primary_pool, prev_ranks, weekly_stats)
        for cand in primary_pool:
            cand["selection_score"] = _score_weekly_candidate(cand, weekly_stats)
        primary_pool.sort(key=weekly_sort_key)

        chosen_primary, skipped_primary = _select_verified_books(
            primary_pool,
            target_count=TOP5_COUNT,
            lookup_fn=lookup_fn,
            ol_work_fn=ol_work_fn,
            cover_checker=cover_checker,
            allow_demo=source_mode == "demo",
            errors=errors,
        )
        selected_books.extend(chosen_primary)
        skipped_covers.extend(skipped_primary)

        if len(selected_books) < TOP5_COUNT:
            selected_ids = {str(b["book_id"]) for b in selected_books}
            selected_titles = {
                normalize_book_title(str(b["title"]))
                for b in selected_books
                if normalize_book_title(str(b["title"]))
            }
            for fb_raw in fallback_order:
                if len(selected_books) >= TOP5_COUNT:
                    break
                if not fb_raw:
                    continue
                fb_pool = _merge_candidates(fb_raw)
                _attach_deltas_and_weekly_stats(fb_pool, prev_ranks, weekly_stats)
                for cand in fb_pool:
                    cand["selection_score"] = _score_weekly_candidate(cand, weekly_stats)
                fb_pool.sort(key=weekly_sort_key)
                needed = TOP5_COUNT - len(selected_books)
                chosen_fb, skipped_fb = _select_verified_books(
                    fb_pool,
                    target_count=needed,
                    lookup_fn=lookup_fn,
                    ol_work_fn=ol_work_fn,
                    cover_checker=cover_checker,
                    allow_demo=source_mode == "demo",
                    errors=errors,
                    already_selected_ids=selected_ids,
                    already_selected_titles=selected_titles,
                    existing_count=len(selected_books),
                )
                skipped_covers.extend(skipped_fb)
                for item in chosen_fb:
                    selected_books.append(item)
                    selected_ids.add(str(item["book_id"]))
                    nt = normalize_book_title(str(item["title"]))
                    if nt:
                        selected_titles.add(nt)

        for rank, book in enumerate(selected_books, start=1):
            book["rank"] = rank
            book["chart_badge"] = _build_chart_badge(book)

    # Optional LLM Chinese localization runs ONLY on final cover-verified books.
    llm_localized = False
    if selected_books:
        for book in selected_books:
            _prepare_editorial_copy(book)
        if llm_localizer is not None:
            selected_books, llm_localized = llm_localizer(selected_books)
        elif source_mode != "demo":
            selected_books, llm_localized = maybe_localize_summaries_with_llm(
                selected_books,
                errors=errors,
            )

    tier_counts = {
        "tier1": sum(1 for c in merged if int(c.get("tier") or 1) == 1),
        "tier2": sum(1 for c in merged if int(c.get("tier") or 1) == 2),
        "tier3": sum(1 for c in merged if int(c.get("tier") or 1) == 3),
    }
    selected_tier = int(selected_books[0].get("tier") or 1) if selected_books else None

    quality_gate = validate_quality_gate(
        selected_books,
        mode=mode,
        fetched_count=fetched_count,
        dedup_skipped_count=dedup_skipped_count,
        cover_fallback_count=len(skipped_covers),
        skipped_covers=skipped_covers,
        malformed_errors=malformed_errors,
        tier_counts=tier_counts,
        selected_tier=selected_tier,
        tier_fallback_reason=tier_fallback_reason,
        allow_demo=source_mode == "demo",
    )

    featured_book = selected_books[0]
    if mode == MODE_DAILY:
        mode_label = "今日飙升 1 本书"
        board_title = "今日飙升好书推荐"
        board_subtitle = ""
        weekly_eyebrow = ""
        mode_badge = "今日飙升 1 本书"
        footer_right = f"近 {HISTORY_TTL_DAYS} 天不重样"
        history_record_ids = [featured_book["book_id"]]
    else:
        assert sunday_theme is not None
        mode_label = sunday_theme["label"]
        board_title = sunday_theme["board_title"]
        board_subtitle = sunday_theme["board_subtitle"]
        weekly_eyebrow = sunday_theme["eyebrow"]
        mode_badge = sunday_theme["mode_badge"]
        footer_right = sunday_theme["footer_right"]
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
        "mode_badge": mode_badge,
        "board_title": board_title,
        "board_subtitle": board_subtitle,
        "weekly_eyebrow": weekly_eyebrow,
        "footer_right": footer_right,
        "market_date": market_date,
        "iso_week": iso_week,
        "weekday": weekday_num,
        "weekday_zh": weekday_zh,
        "weekly_subject": active_subject,
        "sunday_theme": sunday_theme,
        "previous_snapshot_date": prev_date,
        "has_previous_snapshot": prev_date is not None,
        "dedup_window_days": HISTORY_TTL_DAYS,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_mode": source_mode,
        "source_disclaimer": SOURCE_DISCLAIMER,
        "llm_localized": llm_localized,
        "featured_book": featured_book,
        "books": selected_books,
        "snapshot_ranks": snapshot_ranks,
        "history_record_ids": history_record_ids,
        "summary": {
            "mode": mode,
            "selected_count": len(selected_books),
            "selected_tier": selected_tier,
            "tier_counts": tier_counts,
            "tier_fallback_reason": tier_fallback_reason,
            "sunday_theme_key": sunday_theme["key"] if sunday_theme else None,
            "weekly_subject_slug": active_subject["slug"],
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
            "llm_localized": llm_localized,
        },
        "quality_gate": quality_gate,
        "errors": errors,
    }


def fetch_live_sources(*, now: datetime | None = None) -> dict[str, Any]:
    """Fetch all 3 tiers of keyless book feeds (Apple Top 100 + OL daily/weekly + OL rotating subject)."""
    current_dt = (
        datetime.now(CHANNEL_TZ)
        if now is None
        else (now.replace(tzinfo=CHANNEL_TZ) if now.tzinfo is None else now.astimezone(CHANNEL_TZ))
    )
    market_date = current_dt.date().isoformat()
    weekly_subject = get_weekly_subject(market_date)

    apple_feeds: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []

    # Tier 1: Apple Books RSS Top 100
    for cfg in APPLE_CHART_FEEDS:
        key = cfg["key"]
        try:
            apple_feeds[key] = fetch_apple_rss_chart(cfg["url"])
        except Exception as exc:
            errors.append(f"apple_rss({key}): {exc}")
            apple_feeds[key] = []

    # Tier 2: Open Library trending daily (limit=50) + weekly (limit=100)
    ol_daily_works: list[dict[str, Any]] = []
    try:
        ol_daily_works = fetch_open_library_daily(limit=OPEN_LIBRARY_DAILY_LIMIT)
    except Exception as exc:
        errors.append(f"open_library_daily: {exc}")

    ol_weekly_works: list[dict[str, Any]] = []
    try:
        ol_weekly_works = fetch_open_library_weekly(limit=OPEN_LIBRARY_WEEKLY_LIMIT)
    except Exception as exc:
        errors.append(f"open_library_weekly: {exc}")

    ol_scores: dict[str, dict[str, Any]] = {}
    if ol_daily_works or ol_weekly_works:
        try:
            ol_scores = fetch_open_library_trending_scores(limit=OPEN_LIBRARY_DAILY_LIMIT)
        except Exception as exc:
            # Optional enrichment: never block publication if Open Library search is busy.
            errors.append(f"open_library_search_optional: {exc}")

    # Tier 3: Open Library Subjects API (current ISO week's curated discipline, limit=50)
    ol_subject_works: list[dict[str, Any]] = []
    try:
        ol_subject_works = fetch_open_library_subject(
            weekly_subject["slug"],
            limit=OPEN_LIBRARY_SUBJECT_LIMIT,
        )
    except Exception as exc:
        errors.append(f"open_library_subject({weekly_subject['slug']}): {exc}")

    return {
        "apple_feeds": apple_feeds,
        "open_library_daily": ol_daily_works,
        "open_library_weekly": ol_weekly_works,
        "open_library_scores": ol_scores,
        "open_library_subject": ol_subject_works,
        "weekly_subject": weekly_subject,
        "errors": errors,
    }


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
    history = active_store.load(now=now, prune=True)
    # Project the separate snapshot file into the existing comparison format.
    # Legacy history entries remain readable until their normal expiry.
    for day, row in active_store.recent_snapshots(now=now).items():
        meta = dict(row["data"])
        meta["kind"] = "snapshot"
        history["entries"][SNAPSHOT_KEY_PREFIX + day] = {**row, "meta": meta}
    return history


def build_history_record_spec(
    payload: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]], str]:
    """Return ``(item_ids, meta_by_id, commit_message)`` for daily-book history."""
    market_date = str(payload["market_date"])
    mode = str(payload["mode"])
    snapshot_key = f"{SNAPSHOT_KEY_PREFIX}{market_date}"
    snapshot_meta = {
        "kind": "snapshot",
        "market_date": market_date,
        "mode": mode,
        "sunday_theme_key": (payload.get("sunday_theme") or {}).get("key"),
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
            "tier": int(matched.get("tier") or 1),
        }

    commit_msg = f"Record daily-book ({mode}) history & snapshot for {market_date}"
    return item_ids, meta_by_id, commit_msg


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/daily-book.json``."""
    featured = payload.get("featured_book") if isinstance(payload.get("featured_book"), dict) else {}
    books = payload.get("books") or []
    return {
        "market_date": str(payload["market_date"]),
        "mode": str(payload.get("mode") or "daily_book"),
        "sunday_theme_key": (payload.get("sunday_theme") or {}).get("key"),
        "selected_ids": [str(b["book_id"]) for b in books if isinstance(b, dict) and b.get("book_id")],
        "featured_book": {
            "book_id": featured.get("book_id"),
            "title": featured.get("title"),
            "author": featured.get("author"),
            "chart_rank": featured.get("chart_rank"),
            "source_chart": featured.get("source_chart"),
        },
        "ranks": dict(payload.get("snapshot_ranks") or {}),
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    item_ids, meta_by_id, commit_msg = build_history_record_spec(payload)
    item_ids = [key for key in item_ids if not key.startswith(SNAPSHOT_KEY_PREFIX)]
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
        message=f"Record daily-book snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def save_history_snapshot(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically record today's chart snapshot and recommended book ID into ``history/daily-book.json``."""
    item_ids, meta_by_id, commit_msg = build_history_record_spec(payload)
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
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


def demo_fixture_data(market_date: str | None = None) -> dict[str, Any]:
    """Deterministic offline 3-tier fixture covering all 4 Sunday themes and Tier 1/2/3 pools."""
    ref_date = market_date or datetime.now(CHANNEL_TZ).date().isoformat()
    weekly_subject = get_weekly_subject(ref_date)
    subj_zh = weekly_subject["label_zh"]

    covers = {
        "tw_1": _demo_book_cover_svg_data_uri("置身事内", "兰小欢", "#1b3a2f", "#0f221b", "#e3be74", "经典社科 · 畅销"),
        "tw_2": _demo_book_cover_svg_data_uri("长安的荔枝", "马伯庸", "#4c2119", "#24100c", "#e6c37a", "历史小说 · 典藏"),
        "tw_3": _demo_book_cover_svg_data_uri("纳瓦尔宝典", "埃里克·乔根森", "#2b241c", "#16120e", "#d9b061", "财富与幸福指南"),
        "tw_4": _demo_book_cover_svg_data_uri("芯片战争", "克里斯·米勒", "#1a2b38", "#0d161e", "#d8b46c", "全球科技史诗"),
        "tw_5": _demo_book_cover_svg_data_uri("原则", "瑞·达利欧", "#243028", "#111914", "#e4c278", "商业决策 · 畅销"),
        "free_1": _demo_book_cover_svg_data_uri("孙子兵法", "孙武", "#3e2216", "#1d0f0a", "#e4be73", "传世兵学 · 免费"),
        "free_2": _demo_book_cover_svg_data_uri("道德经", "老子", "#1d3531", "#0f1e1b", "#dfc07a", "先秦哲学 · 免费"),
        "free_3": _demo_book_cover_svg_data_uri("论语译注", "杨伯峻", "#312419", "#17110b", "#e6c57f", "国学经典 · 免费"),
        "free_4": _demo_book_cover_svg_data_uri("红楼梦", "曹雪芹", "#4a1e24", "#220c10", "#e9c67f", "古典文学 · 免费"),
        "free_5": _demo_book_cover_svg_data_uri("史记精选", "司马迁", "#232a36", "#11161e", "#d9b86c", "二十四史 · 免费"),
        "ol_1": _demo_book_cover_svg_data_uri("Atomic Habits", "James Clear", "#2c3627", "#141a12", "#e4c278", "GLOBAL TRENDING"),
        "ol_2": _demo_book_cover_svg_data_uri("Psychology of Money", "Morgan Housel", "#3b271c", "#1b120d", "#dfb96e", "GLOBAL TRENDING"),
        "ol_3": _demo_book_cover_svg_data_uri("Deep Work", "Cal Newport", "#1e2e36", "#0e171c", "#e1be74", "GLOBAL TRENDING"),
        "ol_4": _demo_book_cover_svg_data_uri("Thinking Fast & Slow", "Daniel Kahneman", "#332638", "#18111b", "#e3c078", "GLOBAL WEEKLY"),
        "ol_5": _demo_book_cover_svg_data_uri("Sapiens", "Yuval Noah Harari", "#382b18", "#1b140b", "#e5c278", "GLOBAL WEEKLY"),
        "sub_1": _demo_book_cover_svg_data_uri("Influence", "Robert Cialdini", "#24352d", "#101a15", "#e4be73", f"学科专题 · {subj_zh}"),
        "sub_2": _demo_book_cover_svg_data_uri("Predictably Irrational", "Dan Ariely", "#3a241c", "#1a100c", "#e6c47a", f"学科专题 · {subj_zh}"),
        "sub_3": _demo_book_cover_svg_data_uri("Man's Search for Meaning", "Viktor Frankl", "#1f2a38", "#0e141c", "#d8b56c", f"学科专题 · {subj_zh}"),
        "sub_4": _demo_book_cover_svg_data_uri("Flow", "Mihaly Csikszentmihalyi", "#2c2434", "#14101a", "#e1bd72", f"学科专题 · {subj_zh}"),
        "sub_5": _demo_book_cover_svg_data_uri("The Selfish Gene", "Richard Dawkins", "#2b321d", "#14180d", "#dfc07a", f"学科专题 · {subj_zh}"),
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
        {
            "id": "1601000005",
            "name": "原则",
            "artistName": "瑞·达利欧",
            "releaseDate": "2018-01-01",
            "artworkUrl100": covers["tw_5"],
            "genres": [{"name": "商業思維"}, {"name": "書籍"}],
        },
    ]

    apple_hk_paid = [
        dict(apple_tw_paid[0]),
        dict(apple_tw_paid[1]),
        dict(apple_tw_paid[4]),
    ]

    apple_tw_free = [
        {
            "id": "1602000001",
            "name": "孙子兵法",
            "artistName": "孙武",
            "releaseDate": "2016-05-01",
            "artworkUrl100": covers["free_1"],
            "genres": [{"name": "古典名著"}, {"name": "書籍"}],
        },
        {
            "id": "1602000002",
            "name": "道德经",
            "artistName": "老子",
            "releaseDate": "2017-03-01",
            "artworkUrl100": covers["free_2"],
            "genres": [{"name": "哲學思辨"}, {"name": "書籍"}],
        },
        {
            "id": "1602000003",
            "name": "论语译注",
            "artistName": "杨伯峻",
            "releaseDate": "2018-09-01",
            "artworkUrl100": covers["free_3"],
            "genres": [{"name": "人文經典"}, {"name": "書籍"}],
        },
        {
            "id": "1602000004",
            "name": "红楼梦",
            "artistName": "曹雪芹",
            "releaseDate": "2015-11-01",
            "artworkUrl100": covers["free_4"],
            "genres": [{"name": "古典文學"}, {"name": "書籍"}],
        },
        {
            "id": "1602000005",
            "name": "史记精选",
            "artistName": "司马迁",
            "releaseDate": "2019-01-01",
            "artworkUrl100": covers["free_5"],
            "genres": [{"name": "歷史人文"}, {"name": "書籍"}],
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
        "1601000005": {
            "trackId": 1601000005,
            "trackName": "原则",
            "artistName": "瑞·达利欧",
            "artworkUrl100": covers["tw_5"],
            "averageUserRating": 4.6,
            "userRatingCount": 5120,
            "genres": ["商业思维", "个人成长", "书籍"],
            "releaseDate": "2018-01-01T00:00:00Z",
            "description": "桥水创始人用四十余年投资与管理实践提炼出极度求真、透明决策的系统方法论。",
        },
        "1602000001": {
            "trackId": 1602000001,
            "trackName": "孙子兵法",
            "artistName": "孙武",
            "artworkUrl100": covers["free_1"],
            "averageUserRating": 4.9,
            "userRatingCount": 6420,
            "genres": ["古典名著", "哲学思辨", "书籍"],
            "releaseDate": "2016-05-01T00:00:00Z",
            "description": "六千字兵学圣典，用不战而屈人之兵的全局博弈观照见商业竞争与人生进退。",
        },
        "1602000002": {
            "trackId": 1602000002,
            "trackName": "道德经",
            "artistName": "老子",
            "artworkUrl100": covers["free_2"],
            "averageUserRating": 4.9,
            "userRatingCount": 5210,
            "genres": ["哲学思辨", "古典名著", "书籍"],
            "releaseDate": "2017-03-01T00:00:00Z",
            "description": "五千言道家经典，以柔克刚与无为而治的东方智慧历久弥新。",
        },
        "1602000003": {
            "trackId": 1602000003,
            "trackName": "论语译注",
            "artistName": "杨伯峻",
            "artworkUrl100": covers["free_3"],
            "averageUserRating": 4.8,
            "userRatingCount": 3180,
            "genres": ["人文经典", "哲学思辨", "书籍"],
            "releaseDate": "2018-09-01T00:00:00Z",
            "description": "当代口碑最稳的论语白话注本，逐章拆解孔门对话里的处世分寸与修身尺度。",
        },
        "1602000004": {
            "trackId": 1602000004,
            "trackName": "红楼梦",
            "artistName": "曹雪芹",
            "artworkUrl100": covers["free_4"],
            "averageUserRating": 4.9,
            "userRatingCount": 7850,
            "genres": ["古典文学", "文学小说", "书籍"],
            "releaseDate": "2015-11-01T00:00:00Z",
            "description": "大观园盛衰背后的人情世态与命运挽歌，常读常新的中文长篇叙事巅峰。",
        },
        "1602000005": {
            "trackId": 1602000005,
            "trackName": "史记精选",
            "artistName": "司马迁",
            "artworkUrl100": covers["free_5"],
            "averageUserRating": 4.8,
            "userRatingCount": 2940,
            "genres": ["历史人文", "人物传记", "书籍"],
            "releaseDate": "2019-01-01T00:00:00Z",
            "description": "以人物列传写尽三千年兴衰气度，呈现历史转折关头的人性微光与抉择。",
        },
    }

    ol_daily_works = [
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
        {
            "key": "/works/OL17352669W",
            "title": "Deep Work",
            "author_name": ["Cal Newport"],
            "cover_i": 8315302,
            "first_publish_year": 2016,
            "edition_count": 78,
            "subject": ["Business", "Psychology"],
            "_demo_cover_uri": covers["ol_3"],
        },
    ]

    ol_weekly_works = [
        {
            "key": "/works/OL16058285W",
            "title": "Thinking, Fast and Slow",
            "author_name": ["Daniel Kahneman"],
            "cover_i": 7259822,
            "first_publish_year": 2011,
            "edition_count": 125,
            "subject": ["Psychology", "Economics"],
            "_demo_cover_uri": covers["ol_4"],
        },
        {
            "key": "/works/OL17075811W",
            "title": "Sapiens",
            "author_name": ["Yuval Noah Harari"],
            "cover_i": 8231996,
            "first_publish_year": 2014,
            "edition_count": 168,
            "subject": ["History", "Science"],
            "_demo_cover_uri": covers["ol_5"],
        },
    ]

    ol_subject_works = [
        {
            "key": "/works/OL1968368W",
            "title": "Influence",
            "authors": [{"name": "Robert B. Cialdini"}],
            "cover_id": 6512301,
            "first_publish_year": 1984,
            "edition_count": 92,
            "subject": ["Psychology", "Business"],
            "_demo_cover_uri": covers["sub_1"],
        },
        {
            "key": "/works/OL8921310W",
            "title": "Predictably Irrational",
            "authors": [{"name": "Dan Ariely"}],
            "cover_id": 6582411,
            "first_publish_year": 2008,
            "edition_count": 64,
            "subject": ["Economics", "Psychology"],
            "_demo_cover_uri": covers["sub_2"],
        },
        {
            "key": "/works/OL3335245W",
            "title": "Man's Search for Meaning",
            "authors": [{"name": "Viktor E. Frankl"}],
            "cover_id": 8235116,
            "first_publish_year": 1946,
            "edition_count": 210,
            "subject": ["Psychology", "Philosophy"],
            "_demo_cover_uri": covers["sub_3"],
        },
        {
            "key": "/works/OL2672814W",
            "title": "Flow",
            "authors": [{"name": "Mihaly Csikszentmihalyi"}],
            "cover_id": 7884122,
            "first_publish_year": 1990,
            "edition_count": 88,
            "subject": ["Psychology", "Self-Improvement"],
            "_demo_cover_uri": covers["sub_4"],
        },
        {
            "key": "/works/OL1966512W",
            "title": "The Selfish Gene",
            "authors": [{"name": "Richard Dawkins"}],
            "cover_id": 8154203,
            "first_publish_year": 1976,
            "edition_count": 135,
            "subject": ["Science", "Biology"],
            "_demo_cover_uri": covers["sub_5"],
        },
    ]

    ol_scores = {
        "ol:OL17930368W": {"trending_z_score": 4.6, "ratings_average": 4.4, "ratings_count": 5320},
        "ol:OL21640039W": {"trending_z_score": 3.8, "ratings_average": 4.5, "ratings_count": 3180},
        "ol:OL17352669W": {"trending_z_score": 3.2, "ratings_average": 4.4, "ratings_count": 2650},
        "ol:OL16058285W": {"trending_z_score": 3.5, "ratings_average": 4.5, "ratings_count": 4890},
        "ol:OL17075811W": {"trending_z_score": 3.1, "ratings_average": 4.6, "ratings_count": 6210},
    }

    return {
        "apple_feeds": {
            "apple_tw_paid": apple_tw_paid,
            "apple_hk_paid": apple_hk_paid,
            "apple_tw_free": apple_tw_free,
        },
        "lookup_map": lookup_map,
        "ol_daily_works": ol_daily_works,
        "ol_weekly_works": ol_weekly_works,
        "ol_subject_works": ol_subject_works,
        "ol_scores": ol_scores,
        "weekly_subject": weekly_subject,
    }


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
                        "apple:1602000001": 4,  # #4 -> #1 => ▲ +3
                        "apple:1602000002": 2,  # #2 -> #2 => —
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
    fixture = demo_fixture_data(market_date)
    history_data = demo_previous_history(market_date)

    ol_demo_cover_map: dict[str, str] = {}
    for w in (
        fixture["ol_daily_works"]
        + fixture["ol_weekly_works"]
        + fixture["ol_subject_works"]
    ):
        olid = normalize_ol_work_id(w["key"])
        if olid and w.get("_demo_cover_uri"):
            ol_demo_cover_map[f"ol:{olid}"] = w["_demo_cover_uri"]

    lookup_map = fixture["lookup_map"]

    def _demo_lookup(book_id: str, _country: str) -> dict[str, Any] | None:
        return lookup_map.get(book_id)

    def _demo_cover_checker(url: str) -> tuple[bool, str]:
        validate_cover_url_format(url, allow_demo=True)
        return True, "demo_verified"

    payload = build_daily_payload(
        apple_feeds_data=fixture["apple_feeds"],
        open_library_works=fixture["ol_daily_works"],
        open_library_weekly_works=fixture["ol_weekly_works"],
        open_library_scores=fixture["ol_scores"],
        open_library_subject_works=fixture["ol_subject_works"],
        weekly_subject=fixture["weekly_subject"],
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
        description="Fetch 3-tier trending books and build daily-book (一日一书) JSON."
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use offline synthetic 3-tier book fixture (no network or upload-state writes).",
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

    output_path = Path(args.output)
    if args.demo:
        payload = build_demo_payload(now=now_dt, mode_arg=args.mode)
    else:
        history_data: dict[str, Any] | None = None
        if not args.no_history:
            history_data = load_history(history_file=history_file, now=now_dt)

        live = fetch_live_sources(now=now_dt)
        payload = build_daily_payload(
            apple_feeds_data=live["apple_feeds"],
            open_library_works=live["open_library_daily"],
            open_library_weekly_works=live["open_library_weekly"],
            open_library_scores=live["open_library_scores"],
            open_library_subject_works=live["open_library_subject"],
            weekly_subject=live["weekly_subject"],
            subject_fetcher=lambda slug: fetch_open_library_subject(slug, limit=OPEN_LIBRARY_SUBJECT_LIMIT),
            history_data=history_data,
            now=now_dt,
            mode_arg=args.mode,
            source_mode="live",
            lookup_fn=fetch_itunes_lookup,
            ol_work_fn=fetch_open_library_work,
            cover_checker=verify_cover_accessible,
            upstream_errors=live["errors"],
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if not args.demo and not args.no_history:
        stage_pending_records(payload, output_path.parent)

    featured = payload["featured_book"]
    gate = payload["quality_gate"]
    theme_info = f", theme={payload['sunday_theme']['key']}" if payload.get("sunday_theme") else ""
    print(
        f"Wrote {output_path} (date={payload['market_date']}, mode={payload['mode']}{theme_info}, "
        f"tier={gate.get('selected_tier')}, books={len(payload['books'])}, "
        f"lead={featured['title']!r} [{featured['chart_badge']}], "
        f"dedup_skipped={gate['dedup_skipped_count']}, "
        f"cover_fallbacks={gate['cover_fallback_count']}, gate=pass)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
