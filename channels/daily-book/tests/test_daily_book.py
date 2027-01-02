from __future__ import annotations

from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from PIL import Image
import requests

CHANNEL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import fetch_data
import generate_short
from shared.tests.publication import publish_fixture
from shared import history_store, video_utils, youtube_upload

TORONTO_TZ = ZoneInfo("America/Toronto")


def _png_bytes(width: int = 400, height: int = 600, color: tuple[int, int, int] = (28, 62, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_apple_rss_item(
    book_id: str,
    name: str,
    artist: str,
    *,
    artwork_url: str | None = None,
    genres: list[dict[str, str]] | None = None,
    release_date: str = "2024-06-01",
    advisory: str | None = None,
) -> dict:
    item = {
        "id": book_id,
        "name": name,
        "artistName": artist,
        "releaseDate": release_date,
        "artworkUrl100": artwork_url
        or f"https://is1-ssl.mzstatic.com/image/thumb/Books/{book_id}/100x148bb.png",
        "genres": genres if genres is not None else [{"name": "經濟與商業"}, {"name": "書籍"}],
        "url": f"https://books.apple.com/tw/book/id{book_id}",
    }
    if advisory is not None:
        item["contentAdvisoryRating"] = advisory
    return item


def _make_itunes_lookup_item(
    book_id: str,
    name: str,
    artist: str,
    *,
    artwork_url: str | None = None,
    rating: float | None = 4.7,
    rating_count: int | None = 1850,
    description: str = "<p>一本深入浅出的年度口碑佳作。<br />适合每日精读。</p>",
    genres: list[str] | None = None,
) -> dict:
    return {
        "trackId": int(book_id),
        "trackName": name,
        "artistName": artist,
        "artworkUrl100": artwork_url
        or f"https://is1-ssl.mzstatic.com/image/thumb/Books/{book_id}/100x100bb.jpg",
        "averageUserRating": rating,
        "userRatingCount": rating_count,
        "description": description,
        "genres": genres if genres is not None else ["經濟與商業", "書籍", "歷史"],
        "releaseDate": "2024-06-01T00:00:00Z",
    }


def _make_ol_work(
    olid: str,
    title: str,
    authors: list[str],
    *,
    cover_i: int | None = 12539702,
    year: int = 2019,
    edition_count: int = 64,
    subjects: list[str] | None = None,
) -> dict:
    item: dict = {
        "key": f"/works/{olid}",
        "title": title,
        "author_name": authors,
        "first_publish_year": year,
        "edition_count": edition_count,
    }
    if cover_i is not None:
        item["cover_i"] = cover_i
    if subjects is not None:
        item["subject"] = subjects
    return item


def _make_ol_subject_work(
    olid: str,
    title: str,
    authors: list[str],
    *,
    cover_id: int | None = 7259822,
    year: int = 2011,
    edition_count: int = 85,
    subjects: list[str] | None = None,
) -> dict:
    """Build a realistic Open Library Subjects API work (``authors`` dicts + ``cover_id``)."""
    item: dict = {
        "key": f"/works/{olid}",
        "title": title,
        "authors": [{"key": f"/authors/OL{idx}A", "name": name} for idx, name in enumerate(authors, start=1)],
        "first_publish_year": year,
        "edition_count": edition_count,
        "subject": subjects if subjects is not None else ["Psychology", "Decision making"],
    }
    if cover_id is not None:
        item["cover_id"] = cover_id
    return item


def _make_history(entries: dict) -> dict:
    return {
        "version": history_store.SCHEMA_VERSION,
        "channel": "daily-book",
        "updated_at": "2026-12-29T23:55:00+00:00",
        "entries": entries,
    }


def _http_response(status_code: int, content: bytes = b"") -> mock.Mock:
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.content = content
    resp.headers = {}

    def _raise() -> None:
        if status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}", response=resp)

    resp.raise_for_status.side_effect = _raise
    return resp


def _clean_llm_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "LLM_API_KEY",
            "OPENAI_API_KEY",
            "LLM_BASE_URL",
            "OPENAI_BASE_URL",
            "LLM_MODEL",
            "OPENAI_MODEL",
            "DISABLE_LLM",
            "DISABLE_LLM_SUMMARIES",
        }
    }


class ThreeTierFetchAndParsingTests(unittest.TestCase):
    def test_apple_rss_top100_urls_parse_100_items_dedup_and_prioritize_chinese(self) -> None:
        # Every Apple RSS feed must be expanded to /100/books.json
        self.assertEqual(fetch_data.APPLE_RSS_LIMIT, 100)
        feed_keys = {cfg["key"]: cfg["url"] for cfg in fetch_data.APPLE_CHART_FEEDS}
        for key in ("apple_tw_paid", "apple_tw_free", "apple_hk_paid", "apple_hk_free", "apple_us_paid"):
            self.assertIn(key, feed_keys)
            self.assertIn("/100/books.json", feed_keys[key])

        # Build 100-item TW paid chart + overlapping HK paid + US paid supplement
        tw_paid_100 = [
            _make_apple_rss_item(f"500{i:03d}", f"中文畅销书第{i}号", f"作者{i}")
            for i in range(1, 101)
        ]
        # Duplicate by book_id (#1) and duplicate by normalized title with edition tag (#2)
        hk_paid = [
            _make_apple_rss_item("500001", "中文畅销书第1号", "作者1"),
            _make_apple_rss_item("999002", "中文畅销书第2号（电子书）", "作者2"),
            _make_apple_rss_item("600001", "香港独有好书", "港版作者"),
        ]
        us_paid = [
            _make_apple_rss_item("700001", "English Bestseller #1", "US Author"),
        ]

        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            payload = fetch_data.build_daily_payload(
                apple_feeds_data={
                    "apple_tw_paid": tw_paid_100,
                    "apple_hk_paid": hk_paid,
                    "apple_us_paid": us_paid,
                },
                history_data=None,
                now=now,
                lookup_fn=lambda bid, _cc: _make_itunes_lookup_item(bid, f"书目{bid}", "作者"),
                cover_checker=lambda _url: (True, "600x600"),
            )

        # 100 TW + 1 unique HK + 1 unique US = 102 merged Tier 1 candidates (2 duplicates collapsed)
        self.assertEqual(payload["summary"]["tier_counts"]["tier1"], 102)
        self.assertEqual(payload["summary"]["selected_tier"], 1)
        self.assertEqual(payload["featured_book"]["book_id"], "apple:500001")
        self.assertTrue(payload["featured_book"]["is_chinese"])
        # Rank differentiation across Top 100 (rank 40 must strictly outscore rank 95)
        c40 = fetch_data.parse_apple_rss_entry(
            tw_paid_100[39], chart_meta=fetch_data.APPLE_CHART_FEEDS[0], chart_rank=40
        )
        c95 = fetch_data.parse_apple_rss_entry(
            tw_paid_100[94], chart_meta=fetch_data.APPLE_CHART_FEEDS[0], chart_rank=95
        )
        self.assertGreater(
            fetch_data._score_daily_candidate(c40),
            fetch_data._score_daily_candidate(c95),
        )

    def test_apple_rss_and_itunes_lookup_upgrade_cover_clean_html_and_filter_explicit(self) -> None:
        rss_payload = {
            "feed": {
                "results": [
                    _make_apple_rss_item(
                        "999001",
                        "Explicit Blocked Book",
                        "Bad Author",
                        advisory="Explict",
                    ),
                    _make_apple_rss_item(
                        "1001",
                        "置身事内：中国政府与经济发展",
                        "兰小欢",
                        artwork_url="https://is1-ssl.mzstatic.com/image/thumb/a/100x148bb.png",
                    ),
                ]
            }
        }
        lookup_payload = {
            "resultCount": 1,
            "results": [
                _make_itunes_lookup_item(
                    "1001",
                    "置身事内：中国政府与经济发展",
                    "兰小欢",
                    artwork_url="https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                    rating=4.8,
                    rating_count=3200,
                    description="<p>用最通俗的实证视角拆解地方政府运作逻辑。<br />这是一段很长很长的补充宣传文案 &amp; 推广信息。</p>",
                    genres=["經濟與商業", "書籍", "社會科學"],
                )
            ],
        }

        def fake_get_json(url: str, **kwargs):
            if "rss.marketingtools.apple.com" in url:
                self.assertIn("/100/books.json", url)
                return rss_payload
            if "itunes.apple.com/lookup" in url:
                self.assertEqual(kwargs["params"], {"id": "1001", "country": "tw"})
                return lookup_payload
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            rss_items = fetch_data.fetch_apple_rss_chart(fetch_data.APPLE_CHART_FEEDS[0]["url"])
            lookup_info = fetch_data.fetch_itunes_lookup("1001", "tw")

        self.assertEqual(len(rss_items), 2)
        self.assertIsNotNone(lookup_info)

        with self.assertRaisesRegex(ValueError, "explicit"):
            fetch_data.parse_apple_rss_entry(
                rss_items[0], chart_meta=fetch_data.APPLE_CHART_FEEDS[0], chart_rank=1
            )

        parsed = fetch_data.parse_apple_rss_entry(
            rss_items[1], chart_meta=fetch_data.APPLE_CHART_FEEDS[0], chart_rank=2
        )
        self.assertEqual(parsed["book_id"], "apple:1001")
        self.assertTrue(parsed["cover_image_url"].endswith("/600x600bb.png"))

        enriched = fetch_data.enrich_apple_candidate(parsed, lookup_fn=lambda _id, _cc: lookup_info)
        self.assertEqual(
            enriched["cover_image_url"],
            "https://is1-ssl.mzstatic.com/image/thumb/a/600x600bb.jpg",
        )
        self.assertNotIn("<p>", enriched["summary"])
        self.assertNotIn("<br", enriched["summary"])
        self.assertIn("用最通俗的实证视角拆解地方政府运作逻辑", enriched["summary"])
        self.assertEqual(enriched["rating_label"], "★ 4.8 (3.2K)")
        self.assertNotIn("書籍", enriched["genres"])
        self.assertNotIn("书籍", enriched["genres"])
        self.assertEqual(enriched["genre_label"], "经济与商业 · 社会科学")

    def test_open_library_trending_and_subjects_enforce_default_false_and_structured_zh_summary(self) -> None:
        daily_payload = {
            "works": [
                _make_ol_work("OL111W", "No, original English-language work", ["Some Author"], cover_i=12345),
                _make_ol_work("OL222W", "Atomic Habits", ["James Clear"], cover_i=12539702, year=2018),
                _make_ol_work("OL333W", "No Cover Book", ["Anon"], cover_i=None),
            ]
        }
        weekly_payload = {
            "works": [
                _make_ol_work("OL444W", "Thinking, Fast and Slow", ["Daniel Kahneman"], cover_i=7259822, year=2011),
            ]
        }
        subject_payload = {
            "works": [
                _make_ol_subject_work("OL555W", "Influence", ["Robert B. Cialdini"], cover_id=6512301, year=1984),
            ]
        }
        search_payload = {
            "docs": [
                {
                    "key": "/works/OL222W",
                    "trending_z_score": 4.25,
                    "ratings_average": 4.5,
                    "ratings_count": 4100,
                }
            ]
        }
        work_payload = {
            "description": {
                "type": "/type/text",
                "value": "Tiny changes deliver remarkable compounding results over time. Build systems that last.",
            },
            "subjects": ["Self-Improvement", "Psychology", "Books"],
        }

        def fake_get_json(url: str, **kwargs):
            if "trending/daily.json" in url:
                self.assertEqual(kwargs["params"]["limit"], 50)
                return daily_payload
            if "trending/weekly.json" in url:
                self.assertEqual(kwargs["params"]["limit"], 100)
                return weekly_payload
            if "/subjects/psychology.json" in url:
                self.assertEqual(kwargs["params"]["limit"], 50)
                return subject_payload
            if "search.json" in url:
                return search_payload
            if "/works/OL222W.json" in url:
                return work_payload
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            works = fetch_data.fetch_open_library_daily()
            weekly = fetch_data.fetch_open_library_weekly()
            subject_works = fetch_data.fetch_open_library_subject("psychology")
            scores = fetch_data.fetch_open_library_trending_scores()
            work_info = fetch_data.fetch_open_library_work("OL222W")

        self.assertEqual(len(works), 3)
        self.assertEqual(len(weekly), 1)
        self.assertEqual(len(subject_works), 1)
        self.assertIn("ol:OL222W", scores)
        self.assertEqual(scores["ol:OL222W"]["trending_z_score"], 4.25)

        with self.assertRaisesRegex(ValueError, "invalid title"):
            fetch_data.parse_open_library_work(works[0], chart_rank=1)
        with self.assertRaisesRegex(ValueError, "missing cover_i"):
            fetch_data.parse_open_library_work(works[2], chart_rank=3)

        parsed = fetch_data.parse_open_library_work(
            works[1], chart_rank=2, search_enrichment=scores["ol:OL222W"]
        )
        self.assertEqual(
            parsed["cover_image_url"],
            "https://covers.openlibrary.org/b/id/12539702-L.jpg?default=false",
        )
        self.assertEqual(parsed["trending_z_score"], 4.25)
        self.assertEqual(parsed["rating_label"], "★ 4.5 (4.1K)")

        # Zero-LLM enrichment keeps raw English blurb for optional LLM while formatting clean Chinese card summary
        enriched = fetch_data.enrich_open_library_candidate(parsed, ol_work_fn=lambda _id: work_info)
        self.assertIn("Tiny changes deliver remarkable compounding results", enriched["raw_description"])
        self.assertTrue(enriched["summary"].startswith("【全球热读 · 个人成长】"))
        self.assertIn("Atomic Habits", enriched["summary"])
        self.assertIn("James Clear", enriched["summary"])
        self.assertIn("飙升指数 +4.2", enriched["summary"])
        self.assertNotIn("Build systems that last", enriched["summary"])
        self.assertEqual(enriched["genre_label"], "个人成长 · 心理洞察")

        # Tier 3 Subjects API parser handles authors=[{"name": ...}] and cover_id with ?default=false
        subj_parsed = fetch_data.parse_open_library_subject_work(
            subject_works[0],
            subject_meta=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
            chart_rank=1,
        )
        self.assertEqual(subj_parsed["tier"], 3)
        self.assertEqual(subj_parsed["author"], "Robert B. Cialdini")
        self.assertEqual(
            subj_parsed["cover_image_url"],
            "https://covers.openlibrary.org/b/id/6512301-L.jpg?default=false",
        )
        subj_enriched = fetch_data.enrich_open_library_candidate(subj_parsed, ol_work_fn=None)
        self.assertTrue(subj_enriched["summary"].startswith("【全球热读 · 心理学】"))
        self.assertIn("Influence", subj_enriched["summary"])
        self.assertIn("Robert B. Cialdini", subj_enriched["summary"])

        # Open Library cover URL WITHOUT ?default=false must fail validation
        with self.assertRaisesRegex(ValueError, "default=false"):
            fetch_data.validate_cover_url_format(
                "https://covers.openlibrary.org/b/id/12539702-L.jpg",
                source_family="open_library",
            )

    def test_16_tier3_subjects_rotate_across_16_iso_weeks(self) -> None:
        expected_slugs = (
            "psychology",
            "history",
            "science",
            "economics",
            "philosophy",
            "biography",
            "sociology",
            "business",
            "technology",
            "astronomy",
            "medicine",
            "design",
            "literature",
            "mathematics",
            "art",
            "earth_sciences",
        )
        self.assertEqual(tuple(s["slug"] for s in fetch_data.TIER3_SUBJECTS), expected_slugs)

        # 16 consecutive Mondays in 2026 hit all 16 distinct subjects in order
        start = datetime(2026, 1, 5, 19, 0, tzinfo=TORONTO_TZ)  # ISO week 2
        seen_slugs = [
            fetch_data.get_weekly_subject((start + timedelta(weeks=w)).date().isoformat())["slug"]
            for w in range(16)
        ]
        self.assertEqual(len(set(seen_slugs)), 16)

    def test_fetch_live_sources_degrades_gracefully_when_optional_endpoints_fail(self) -> None:
        def fake_get_json(url: str, **kwargs):
            if "tw/books/top-paid/100/books.json" in url:
                return {"feed": {"results": []}}
            if "tw/books/top-free/100/books.json" in url:
                return {"feed": {"results": [_make_apple_rss_item("881082488", "孫子兵法", "孫武")]}}
            if "rss.marketingtools.apple.com" in url:
                raise requests.ConnectionError("regional feed timeout")
            if "trending/daily.json" in url:
                return {"works": [_make_ol_work("OL82563W", "Harry Potter", ["J. K. Rowling"], cover_i=15155833)]}
            if "trending/weekly.json" in url:
                return {"works": [_make_ol_work("OL82564W", "Dune", ["Frank Herbert"], cover_i=10580435)]}
            if "/subjects/" in url:
                return {"works": [_make_ol_subject_work("OL82565W", "Meditations", ["Marcus Aurelius"], cover_id=8231111)]}
            if "search.json" in url:
                raise requests.HTTPError("503 Service Unavailable")
            raise AssertionError(url)

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            live = fetch_data.fetch_live_sources(now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ))

        self.assertEqual(len(live["apple_feeds"]["apple_tw_paid"]), 0)
        self.assertEqual(len(live["apple_feeds"]["apple_tw_free"]), 1)
        self.assertEqual(len(live["open_library_daily"]), 1)
        self.assertEqual(len(live["open_library_weekly"]), 1)
        self.assertEqual(len(live["open_library_subject"]), 1)
        self.assertEqual(live["open_library_scores"], {})
        self.assertTrue(any("open_library_search_optional" in err for err in live["errors"]))


class ThreeTierCascadeDedupSundayThemesAndLlmTests(unittest.TestCase):
    def test_excerpts_are_not_sent_or_presented_as_whole_book_descriptions(self):
        excerpt = "初,郑武公娶于申,曰武姜,生庄公及共叔段。庄公寤生,惊姜氏,故名曰寤生。"
        laocan_excerpt = (
            "話說山東登州府東門外有一座大山,名叫蓬萊山。山上有個閣子,名叫蓬萊閣。"
            "這閣造得畫棟飛雲,珠簾捲雨,十分壯麗。西面看城中人戶,煙雨萬家;東面看海上波濤,崢嶸萬里。"
        )
        for bid, title, author, desc, expected in [
            ("894590128", "古文观止", "吴乘权", excerpt, "verified_synopsis"),
            ("880959145", "老殘遊記", "劉鶚", laocan_excerpt, "fallback_zh"),
            ("197", "另一部文集", "作者", excerpt, "fallback_zh"),
            ("198", "现代小说", "作者", "第一章 河边。我捡起了一块亮晶晶的石头。", "fallback_zh"),
            ("199", "小说", "作者", "立即购买，限时优惠，错过不再有！", "fallback_zh"),
            ("200", "章回小说", "作者", "却说那日清晨，街市初开，众商贾云集于城南渡口。", "fallback_zh"),
        ]:
            with self.subTest(title=title), mock.patch.object(fetch_data.gemini_copy, "request_copy") as api:
                payload = fetch_data.build_daily_payload(
                    apple_feeds_data={"apple_tw_free": [_make_apple_rss_item(bid, title, author)]},
                    open_library_works=[], now=datetime(2026, 12, 31, 19, tzinfo=TORONTO_TZ),
                    cover_checker=lambda url: (True, "400x600"),
                    lookup_fn=lambda *_, _b=bid, _t=title, _a=author, _d=desc: _make_itunes_lookup_item(
                        _b, _t, _a, rating=4.0, rating_count=210, description=_d
                    ))
                book = payload["featured_book"]
                self.assertEqual(book["summary_source"], expected)
                self.assertEqual(book["raw_description"], "")
                self.assertNotIn(fetch_data.to_simplified_zh(desc[:3]), book["summary"])
                vm = generate_short._normalize_book_for_view(book, default_rank=1, prefetch_covers=False)
                self.assertEqual(vm["has_synopsis"], expected == "verified_synopsis")
                if expected == "verified_synopsis":
                    self.assertIn("先秦到明代", book["summary"])
                else:
                    self.assertIn("第 1 名", book["summary"])
                if bid == "880959145":
                    self.assertEqual(book["title"], "老残游记")
                    self.assertEqual(book["author"], "刘鹗")
                    self.assertNotIn("话说", book["summary"])
                    self.assertNotIn("蓬莱", book["summary"])
                    self.assertIn("读者评分 4.0（210 条评分）", book["summary"])
                api.assert_not_called()

    def test_laocan_rank_surge_fallback_and_llm_empty_string_rejection(self) -> None:
        laocan_desc = (
            "話說山東登州府東門外有一座大山,名叫蓬萊山。山上有個閣子,名叫蓬萊閣。"
            "這閣造得畫棟飛雲,珠簾捲雨,十分壯麗。"
        )
        now = datetime(2027, 1, 1, 19, 0, tzinfo=TORONTO_TZ)
        history = _make_history(
            {
                "snapshot:2026-12-31": {
                    "recorded_at": "2027-01-01T00:00:00+00:00",
                    "meta": {"kind": "snapshot", "market_date": "2026-12-31", "ranks": {"apple:880959145": 82}},
                }
            }
        )
        with mock.patch.object(fetch_data.gemini_copy, "request_copy") as api:
            payload = fetch_data.build_daily_payload(
                apple_feeds_data={
                    "apple_tw_free": [_make_apple_rss_item("880959145", "老殘遊記", "劉鶚")]
                },
                open_library_works=[],
                history_data=history,
                now=now,
                cover_checker=lambda _url: (True, "406x600"),
                lookup_fn=lambda *_: _make_itunes_lookup_item(
                    "880959145", "老殘遊記", "劉鶚", rating=4.0, rating_count=210, description=laocan_desc
                ),
            )
        api.assert_not_called()
        book = payload["featured_book"]
        self.assertEqual(book["summary_source"], "fallback_zh")
        self.assertIn("较昨日上升 81 位", book["summary"])
        self.assertNotIn("话说", book["summary"])
        self.assertFalse(generate_short._normalize_book_for_view(book, default_rank=1, prefetch_covers=False)["has_synopsis"])

        # Defense in depth: if an unrecognized excerpt reaches Gemini and the model
        # obeys the prompt by returning "", downgrade upstream_zh to fallback_zh.
        unrecognized = {
            "book_id": "apple:555",
            "title": "某部散文集",
            "source_label": "Apple Books 台湾热读榜",
            "chart_rank": 5,
            "raw_description": "山风拂过青石板路，远处的钟声在暮色中缓缓回荡，行人纷纷归家。",
            "summary": "山风拂过青石板路，远处的钟声在暮色中缓缓回荡。",
            "summary_source": "upstream_zh",
            "needs_zh_localization": False,
        }
        with mock.patch.object(fetch_data.gemini_copy, "request_copy", return_value={"apple:555": ""}):
            books, applied = fetch_data.maybe_localize_summaries_with_llm([dict(unrecognized)])
        self.assertFalse(applied)
        self.assertEqual(books[0]["summary_source"], "fallback_zh")
        self.assertEqual(books[0]["raw_description"], "")
        self.assertIn("第 5 名", books[0]["summary"])
        self.assertNotIn("山风拂过", books[0]["summary"])

        # Provider failure ({}) must keep a usable upstream_zh blurb intact.
        valid_blurb = {
            "book_id": "apple:556",
            "title": "经济学通识",
            "source_label": "Apple Books 台湾畅销榜",
            "chart_rank": 2,
            "raw_description": "本书通过日常案例拆解价格机制与激励结构，帮助读者理解现实经济运行逻辑。",
            "summary": "本书通过日常案例拆解价格机制与激励结构。",
            "summary_source": "upstream_zh",
            "needs_zh_localization": False,
        }
        with mock.patch.object(fetch_data.gemini_copy, "request_copy", return_value={}):
            kept, applied_err = fetch_data.maybe_localize_summaries_with_llm([dict(valid_blurb)])
        self.assertFalse(applied_err)
        self.assertEqual(kept[0]["summary_source"], "upstream_zh")
        self.assertEqual(kept[0]["summary"], valid_blurb["summary"])

        # Decorative outer filigree frame must enclose the bottom ticker bar (y=1506..1574) cleanly.
        template_html = generate_short.TEMPLATE.read_text(encoding="utf-8")
        self.assertIn('height="1514"', template_html)
        self.assertIn("1598", template_html)

    def test_intro_before_sample_is_kept_without_sample_or_new_calls(self):
        intro = "本书讲述一位博物馆馆员追查藏品来源的经历。"
        book = {"raw_description": intro + "【试读章节】第一章 我看着天空。", "summary_source": "upstream_zh"}
        fetch_data._prepare_editorial_copy(book)
        self.assertEqual(book["raw_description"], intro)
        self.assertEqual(book["summary"], intro)
        self.assertEqual(fetch_data._usable_book_copy("本书收录《左传》中的多篇名文，讨论古人如何叙事。"), "本书收录《左传》中的多篇名文，讨论古人如何叙事。")

    def test_title_alone_is_never_used_to_invent_plot(self):
        with mock.patch.dict(os.environ, {"LLM_API_KEY":"fake", "LLM_MODEL":"gemini-helium",
                              "LLM_BASE_URL":fetch_data.gemini_copy.BASE},clear=True), mock.patch.object(fetch_data.http_utils,'post_json') as post:
            row = {"book_id":"apple:123","title":"Pride and Prejudice","summary":"台湾热读榜第七位",
                   "raw_description":"","summary_source":"structured_zh", "needs_zh_localization":True}
            books, used=fetch_data.maybe_localize_summaries_with_llm([row])
            self.assertFalse(used)
            self.assertEqual(books[0]['summary'], "台湾热读榜第七位")
            post.assert_not_called()

    def test_rate_limit_does_not_retry_or_log_payload_or_key(self):
        import copy
        config={"LLM_API_KEY":"private-value","LLM_MODEL":"gemini-helium","LLM_BASE_URL":fetch_data.gemini_copy.BASE}
        book={"book_id":"a","title":"A","raw_description":"Two strangers meet at their hometown and start a lifelong friendship.",
              "summary":"入选热读榜","summary_source":"structured_zh"}
        for err in [requests.HTTPError("429 private-value"),requests.Timeout("private-value")]:
            out=io.StringIO()
            with mock.patch.dict(os.environ,config,clear=True), redirect_stderr(out), mock.patch.object(fetch_data.http_utils,'post_json',side_effect=err) as post:
                books,used=fetch_data.maybe_localize_summaries_with_llm([copy.deepcopy(book)])
                self.assertFalse(used)
                self.assertEqual(books,[book])
                self.assertNotIn('private-value',out.getvalue())
                post.assert_called_once()
                self.assertEqual(post.call_args.kwargs['max_attempts'],1)


    def _sample_three_tier_feeds(self) -> dict:
        apple_tw_paid = [
            _make_apple_rss_item("2001", "置身事内", "兰小欢"),
            _make_apple_rss_item("2002", "长安的荔枝", "马伯庸"),
            _make_apple_rss_item("2003", "纳瓦尔宝典", "埃里克·乔根森"),
            _make_apple_rss_item("2004", "芯片战争", "克里斯·米勒"),
            _make_apple_rss_item("2005", "人类简史", "尤瓦尔·赫拉利"),
        ]
        apple_tw_free = [
            _make_apple_rss_item("3001", "孙子兵法", "孙武"),
            _make_apple_rss_item("3002", "道德经", "老子"),
            _make_apple_rss_item("3003", "论语译注", "杨伯峻"),
            _make_apple_rss_item("3004", "红楼梦", "曹雪芹"),
            _make_apple_rss_item("3005", "史记精选", "司马迁"),
        ]
        lookup = {
            "2001": _make_itunes_lookup_item("2001", "置身事内", "兰小欢", rating=4.8, rating_count=4000),
            "2002": _make_itunes_lookup_item("2002", "长安的荔枝", "马伯庸", rating=4.7, rating_count=3500),
            "2003": _make_itunes_lookup_item("2003", "纳瓦尔宝典", "埃里克·乔根森", rating=4.6, rating_count=2800),
            "2004": _make_itunes_lookup_item("2004", "芯片战争", "克里斯·米勒", rating=4.7, rating_count=2100),
            "2005": _make_itunes_lookup_item("2005", "人类简史", "尤瓦尔·赫拉利", rating=4.9, rating_count=6200),
            "3001": _make_itunes_lookup_item("3001", "孙子兵法", "孙武", rating=4.9, rating_count=6000),
            "3002": _make_itunes_lookup_item("3002", "道德经", "老子", rating=4.9, rating_count=5100),
            "3003": _make_itunes_lookup_item("3003", "论语译注", "杨伯峻", rating=4.8, rating_count=3000),
            "3004": _make_itunes_lookup_item("3004", "红楼梦", "曹雪芹", rating=4.9, rating_count=7500),
            "3005": _make_itunes_lookup_item("3005", "史记精选", "司马迁", rating=4.8, rating_count=2700),
        }
        ol_daily = [
            _make_ol_work("OL1001W", "Atomic Habits", ["James Clear"], cover_i=12539702, subjects=["Self-Improvement"]),
            _make_ol_work("OL1002W", "The Psychology of Money", ["Morgan Housel"], cover_i=10389354, subjects=["Finance"]),
            _make_ol_work("OL1003W", "Deep Work", ["Cal Newport"], cover_i=8315302, subjects=["Business"]),
        ]
        ol_weekly = [
            _make_ol_work("OL1004W", "Thinking, Fast and Slow", ["Daniel Kahneman"], cover_i=7259822, subjects=["Psychology"]),
            _make_ol_work("OL1005W", "Sapiens", ["Yuval Noah Harari"], cover_i=8231996, subjects=["History"]),
        ]
        ol_subject = [
            _make_ol_subject_work("OL2001W", "Influence", ["Robert B. Cialdini"], cover_id=6512301),
            _make_ol_subject_work("OL2002W", "Predictably Irrational", ["Dan Ariely"], cover_id=6582411),
            _make_ol_subject_work("OL2003W", "Man's Search for Meaning", ["Viktor E. Frankl"], cover_id=8235116),
            _make_ol_subject_work("OL2004W", "Flow", ["Mihaly Csikszentmihalyi"], cover_id=7884122),
            _make_ol_subject_work("OL2005W", "The Selfish Gene", ["Richard Dawkins"], cover_id=8154203),
        ]
        ol_scores = {
            "ol:OL1001W": {"trending_z_score": 4.5, "ratings_average": 4.4, "ratings_count": 5000},
            "ol:OL1002W": {"trending_z_score": 3.6, "ratings_average": 4.5, "ratings_count": 3200},
            "ol:OL1003W": {"trending_z_score": 2.9, "ratings_average": 4.3, "ratings_count": 2100},
            "ol:OL1004W": {"trending_z_score": 3.4, "ratings_average": 4.5, "ratings_count": 4100},
            "ol:OL1005W": {"trending_z_score": 3.1, "ratings_average": 4.6, "ratings_count": 6200},
        }
        return {
            "apple_feeds": {"apple_tw_paid": apple_tw_paid, "apple_tw_free": apple_tw_free},
            "lookup": lookup,
            "ol_daily": ol_daily,
            "ol_weekly": ol_weekly,
            "ol_subject": ol_subject,
            "ol_scores": ol_scores,
        }

    def test_180_day_dedup_skips_recent_books_allows_expired_and_keeps_same_day_idempotent(self) -> None:
        sample = self._sample_three_tier_feeds()
        feeds = {"apple_tw_paid": sample["apple_feeds"]["apple_tw_paid"]}
        lookup = sample["lookup"]
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)  # Wednesday -> daily_book
        utc_now = now.astimezone(timezone.utc)

        history = _make_history(
            {
                "snapshot:2026-12-29": {
                    "recorded_at": (utc_now - timedelta(days=1)).isoformat(timespec="seconds"),
                    "meta": {
                        "kind": "snapshot",
                        "market_date": "2026-12-29",
                        "ranks": {
                            "apple:2001": 1,
                            "apple:2002": 5,
                            "apple:2003": 8,  # #8 -> #3 => ▲ +5!
                        },
                    },
                },
                "apple:2001": {
                    "recorded_at": (utc_now - timedelta(days=15)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-12-15"},
                },
                "apple:2002": {
                    "recorded_at": (utc_now - timedelta(days=179)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-07-04"},
                },
                "apple:2003": {
                    "recorded_at": (utc_now - timedelta(days=181)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-07-02"},
                },
            }
        )

        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            payload = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=sample["ol_daily"],
                open_library_scores=sample["ol_scores"],
                history_data=history,
                now=now,
                lookup_fn=lambda bid, _cc: lookup.get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )

        self.assertEqual(payload["mode"], "daily_book")
        self.assertEqual(len(payload["books"]), 1)
        self.assertEqual(payload["featured_book"]["book_id"], "apple:2003")
        self.assertEqual(payload["featured_book"]["delta_label"], "▲ +5")
        self.assertEqual(payload["featured_book"]["delta_direction"], "up")
        self.assertEqual(payload["quality_gate"]["dedup_skipped_count"], 2)
        self.assertEqual(payload["history_record_ids"], ["apple:2003"])

        # Same-day rerun with apple:2003 already recorded for 2026-12-30 remains idempotent
        history["entries"]["apple:2003"] = {
            "recorded_at": utc_now.isoformat(timespec="seconds"),
            "meta": {"kind": "recommended", "market_date": "2026-12-30", "title": "纳瓦尔宝典"},
        }
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            rerun = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=sample["ol_daily"],
                open_library_scores=sample["ol_scores"],
                history_data=history,
                now=now,
                lookup_fn=lambda bid, _cc: lookup.get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )
        self.assertEqual(rerun["featured_book"]["book_id"], "apple:2003")

    def test_tier1_and_tier2_exhausted_by_180d_dedup_automatically_cascades_to_tier3_subject(self) -> None:
        sample = self._sample_three_tier_feeds()
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)  # Wednesday
        utc_now = now.astimezone(timezone.utc)
        recent_ts = (utc_now - timedelta(days=10)).isoformat(timespec="seconds")

        # Mark ALL Tier 1 Apple books (2001..2005, 3001..3005) as seen -> must cascade to Tier 2
        tier1_seen_entries = {
            f"apple:{bid}": {
                "recorded_at": recent_ts,
                "meta": {"kind": "recommended", "market_date": "2026-12-20"},
            }
            for bid in ("2001", "2002", "2003", "2004", "2005", "3001", "3002", "3003", "3004", "3005")
        }
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            tier2_payload = fetch_data.build_daily_payload(
                apple_feeds_data=sample["apple_feeds"],
                open_library_works=sample["ol_daily"],
                open_library_weekly_works=sample["ol_weekly"],
                open_library_scores=sample["ol_scores"],
                open_library_subject_works=sample["ol_subject"],
                weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                history_data=_make_history(tier1_seen_entries),
                now=now,
                lookup_fn=lambda bid, _cc: sample["lookup"].get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )

        self.assertEqual(tier2_payload["summary"]["selected_tier"], 2)
        self.assertEqual(tier2_payload["quality_gate"]["tier_fallback_reason"], "tier1_exhausted")
        self.assertEqual(tier2_payload["featured_book"]["source_family"], "open_library")
        self.assertEqual(tier2_payload["featured_book"]["tier"], 2)
        self.assertTrue(tier2_payload["featured_book"]["summary"].startswith("【全球热读 · "))

        # Now ALSO mark ALL Tier 2 books (OL1001W..OL1005W) as seen -> MUST cascade to Tier 3!
        tier1_and_tier2_seen = dict(tier1_seen_entries)
        for olid in ("OL1001W", "OL1002W", "OL1003W", "OL1004W", "OL1005W"):
            tier1_and_tier2_seen[f"ol:{olid}"] = {
                "recorded_at": recent_ts,
                "meta": {"kind": "recommended", "market_date": "2026-12-21"},
            }
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            tier3_payload = fetch_data.build_daily_payload(
                apple_feeds_data=sample["apple_feeds"],
                open_library_works=sample["ol_daily"],
                open_library_weekly_works=sample["ol_weekly"],
                open_library_scores=sample["ol_scores"],
                open_library_subject_works=sample["ol_subject"],
                weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                history_data=_make_history(tier1_and_tier2_seen),
                now=now,
                lookup_fn=lambda bid, _cc: sample["lookup"].get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )

        self.assertEqual(tier3_payload["summary"]["selected_tier"], 3)
        self.assertEqual(tier3_payload["quality_gate"]["tier_fallback_reason"], "tier1_tier2_exhausted")
        self.assertEqual(tier3_payload["featured_book"]["tier"], 3)
        self.assertEqual(tier3_payload["featured_book"]["subject_slug"], "psychology")
        self.assertIn("default=false", tier3_payload["featured_book"]["cover_image_url"])
        self.assertTrue(tier3_payload["featured_book"]["summary"].startswith("【全球热读 · 心理学】"))
        self.assertEqual(tier3_payload["quality_gate"]["dedup_skipped_count"], 15)

        # Even if primary week's Tier 3 subject is ALSO exhausted, lazy subject_fetcher rotates to next subject
        all_primary_seen = dict(tier1_and_tier2_seen)
        for olid in ("OL2001W", "OL2002W", "OL2003W", "OL2004W", "OL2005W"):
            all_primary_seen[f"ol:{olid}"] = {
                "recorded_at": recent_ts,
                "meta": {"kind": "recommended", "market_date": "2026-12-22"},
            }
        fetched_backup_slugs: list[str] = []

        def fake_subject_fetcher(slug: str) -> list[dict]:
            fetched_backup_slugs.append(slug)
            return [_make_ol_subject_work("OL3001W", "The Guns of August", ["Barbara Tuchman"], cover_id=9112233, year=1962)]

        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            backup_payload = fetch_data.build_daily_payload(
                apple_feeds_data=sample["apple_feeds"],
                open_library_works=sample["ol_daily"],
                open_library_weekly_works=sample["ol_weekly"],
                open_library_scores=sample["ol_scores"],
                open_library_subject_works=sample["ol_subject"],
                weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                subject_fetcher=fake_subject_fetcher,
                history_data=_make_history(all_primary_seen),
                now=now,
                lookup_fn=lambda bid, _cc: sample["lookup"].get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )
        self.assertEqual(len(fetched_backup_slugs), 1)
        self.assertEqual(backup_payload["featured_book"]["book_id"], "ol:OL3001W")
        self.assertEqual(backup_payload["summary"]["selected_tier"], 3)

    def test_sunday_4_theme_rotation_by_iso_week_mod_4(self) -> None:
        sample = self._sample_three_tier_feeds()
        # 4 consecutive Sundays in Jan 2027 cover ISO weeks 1, 2, 3, 4 -> slots 1, 2, 3, 0!
        # Let's map each Sunday explicitly:
        # 2027-01-31 -> ISO week 4 (4 % 4 == 0) -> cn_paid_top5
        # 2027-01-10 -> ISO week 1 (1 % 4 == 1) -> cn_free_top5
        # 2027-01-17 -> ISO week 2 (2 % 4 == 2) -> global_trending_top5
        # 2027-01-24 -> ISO week 3 (3 % 4 == 3) -> subject_special_top5
        cases = [
            (datetime(2027, 1, 31, 19, 0, tzinfo=TORONTO_TZ), 0, "cn_paid_top5", "中文付费畅销 TOP 5", {"apple:2001", "apple:2002", "apple:2003", "apple:2004", "apple:2005"}),
            (datetime(2027, 1, 10, 19, 0, tzinfo=TORONTO_TZ), 1, "cn_free_top5", "中文热门免费 TOP 5", {"apple:3001", "apple:3002", "apple:3003", "apple:3004", "apple:3005"}),
            (datetime(2027, 1, 17, 19, 0, tzinfo=TORONTO_TZ), 2, "global_trending_top5", "全球飙升热读 TOP 5", {"ol:OL1001W", "ol:OL1002W", "ol:OL1003W", "ol:OL1004W", "ol:OL1005W"}),
            (datetime(2027, 1, 24, 19, 0, tzinfo=TORONTO_TZ), 3, "subject_special_top5", "自然科学专题书单 TOP 5", {"ol:OL2001W", "ol:OL2002W", "ol:OL2003W", "ol:OL2004W", "ol:OL2005W"}),
        ]

        seen_theme_keys: set[str] = set()
        for sun_dt, expected_slot, expected_key, expected_board_title, expected_ids in cases:
            utc_sun = sun_dt.astimezone(timezone.utc)
            # Even if books were recommended earlier this week, Sunday Top 5 ignores 180d exclusion!
            history = _make_history(
                {
                    "apple:2001": {
                        "recorded_at": (utc_sun - timedelta(days=2)).isoformat(timespec="seconds"),
                        "meta": {"kind": "recommended", "market_date": (sun_dt.date() - timedelta(days=2)).isoformat()},
                    },
                    "apple:3001": {
                        "recorded_at": (utc_sun - timedelta(days=3)).isoformat(timespec="seconds"),
                        "meta": {"kind": "recommended", "market_date": (sun_dt.date() - timedelta(days=3)).isoformat()},
                    },
                }
            )
            with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
                payload = fetch_data.build_daily_payload(
                    apple_feeds_data=sample["apple_feeds"],
                    open_library_works=sample["ol_daily"],
                    open_library_weekly_works=sample["ol_weekly"],
                    open_library_scores=sample["ol_scores"],
                    open_library_subject_works=sample["ol_subject"],
                    history_data=history,
                    now=sun_dt,
                    lookup_fn=lambda bid, _cc: sample["lookup"].get(bid),
                    cover_checker=lambda _url: (True, "600x600"),
                )

            self.assertEqual(payload["mode"], "weekly_top5")
            self.assertEqual(payload["history_record_ids"], [])
            self.assertEqual(len(payload["books"]), 5)
            theme = payload["sunday_theme"]
            self.assertIsNotNone(theme)
            self.assertEqual(theme["slot"], expected_slot)
            self.assertEqual(theme["key"], expected_key)
            self.assertEqual(payload["board_title"], expected_board_title)
            self.assertEqual({b["book_id"] for b in payload["books"]}, expected_ids)
            seen_theme_keys.add(theme["key"])

        self.assertEqual(len(seen_theme_keys), 4)

    def test_cover_404_and_1x1_placeholder_fallthrough_across_3_tiers_and_fail_closed(self) -> None:
        sample = self._sample_three_tier_feeds()
        feeds = {"apple_tw_paid": sample["apple_feeds"]["apple_tw_paid"]}
        lookup = sample["lookup"]
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        good_png = _png_bytes(400, 600)
        tiny_placeholder = _png_bytes(1, 1)

        calls_for_404: list[str] = []

        def fake_cover(url: str, family: str, **kwargs):
            if "/2001/" in url:
                calls_for_404.append(url)
                raise fetch_data.cover_fetch.CoverError("http_404")
            return fetch_data.cover_fetch.decode_bitmap(tiny_placeholder if "/2002/" in url else good_png)

        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            with mock.patch.object(
                fetch_data.cover_fetch, "fetch_cover_bitmap", side_effect=fake_cover
            ):
                payload = fetch_data.build_daily_payload(
                    apple_feeds_data=feeds,
                    open_library_works=sample["ol_daily"],
                    open_library_weekly_works=sample["ol_weekly"],
                    open_library_scores=sample["ol_scores"],
                    open_library_subject_works=sample["ol_subject"],
                    history_data=None,
                    now=now,
                    lookup_fn=lambda bid, _cc: lookup.get(bid),
                    cover_checker=fetch_data.verify_cover_accessible,
                )

        # Book 2001 (404) and 2002 (1x1) skipped -> 2003 selected!
        self.assertEqual(len(calls_for_404), 1)
        self.assertEqual(payload["featured_book"]["book_id"], "apple:2003")
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["cover_fallback_count"], 2)
        reasons = {item["book_id"]: item["reason"] for item in payload["quality_gate"]["skipped_covers"]}
        self.assertEqual(reasons["apple:2001"], "http_404")
        self.assertIn("placeholder_too_small", reasons["apple:2002"])

        # Cross-tier cover 404 fallthrough: if ALL Tier 1 & Tier 2 covers 404, automatically select Tier 3!
        def only_tier3_cover_ok(url: str, family: str, **kwargs):
            if "/6512301-L.jpg" in url:
                return fetch_data.cover_fetch.decode_bitmap(good_png)
            raise fetch_data.cover_fetch.CoverError("http_404")

        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            with mock.patch.object(
                fetch_data.cover_fetch, "fetch_cover_bitmap", side_effect=only_tier3_cover_ok
            ):
                cross_tier = fetch_data.build_daily_payload(
                    apple_feeds_data=feeds,
                    open_library_works=sample["ol_daily"],
                    open_library_weekly_works=sample["ol_weekly"],
                    open_library_scores=sample["ol_scores"],
                    open_library_subject_works=sample["ol_subject"],
                    history_data=None,
                    now=now,
                    lookup_fn=lambda bid, _cc: lookup.get(bid),
                    cover_checker=fetch_data.verify_cover_accessible,
                )
        self.assertEqual(cross_tier["featured_book"]["book_id"], "ol:OL2001W")
        self.assertEqual(cross_tier["summary"]["selected_tier"], 3)
        self.assertEqual(cross_tier["quality_gate"]["cover_fallback_count"], 10)

        # Fail-closed #1: ALL 3 tiers have 404 covers -> raises RuntimeError
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            with mock.patch.object(
                fetch_data.cover_fetch, "fetch_cover_bitmap", side_effect=fetch_data.cover_fetch.CoverError("http_404")
            ):
                with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
                    fetch_data.build_daily_payload(
                        apple_feeds_data=feeds,
                        open_library_works=sample["ol_daily"],
                        open_library_weekly_works=sample["ol_weekly"],
                        open_library_subject_works=sample["ol_subject"],
                        history_data=None,
                        now=now,
                        lookup_fn=lambda bid, _cc: lookup.get(bid),
                        cover_checker=fetch_data.verify_cover_accessible,
                    )

        # Fail-closed #2: ALL 3 tiers completely empty -> raises RuntimeError
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
                fetch_data.build_daily_payload(
                    apple_feeds_data={},
                    open_library_works=[],
                    open_library_weekly_works=[],
                    open_library_subject_works=[],
                    history_data=None,
                    now=now,
                    cover_checker=lambda _url: (True, "600x600"),
                )

    def test_english_book_llm_optional_localization_and_zero_key_fallback(self) -> None:
        ol_subject = [
            _make_ol_subject_work("OL2001W", "Influence", ["Robert B. Cialdini"], cover_id=6512301, year=1984)
        ]
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)

        # Zero-key mode: must make ZERO post_json LLM calls and format structured Chinese card summary
        with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
            with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                zero_key_payload = fetch_data.build_daily_payload(
                    apple_feeds_data={},
                    open_library_works=[],
                    open_library_subject_works=ol_subject,
                    weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                    now=now,
                    ol_work_fn=lambda _id: {
                        "description": "This classic psychology book explains six universal principles of persuasion in lengthy unformatted English prose."
                    },
                    cover_checker=lambda _url: (True, "600x600"),
                )
        post_mock.assert_not_called()
        self.assertFalse(zero_key_payload["llm_localized"])
        self.assertEqual(zero_key_payload["featured_book"]["summary_source"], "structured_zh")
        self.assertTrue(zero_key_payload["featured_book"]["summary"].startswith("【全球热读 · 心理学】"))
        self.assertIn("Influence", zero_key_payload["featured_book"]["summary"])
        self.assertNotIn("lengthy unformatted English prose", zero_key_payload["featured_book"]["summary"])

        # With LLM_API_KEY configured: smoothly generates concise Chinese one-sentence summary
        fake_llm_resp = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summaries": {
                                    "ol:OL2001W": "社会心理学经典之作，用六大说服原则揭开人类在日常决策中不自觉顺从的底层机制。"
                                }
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        llm_env = _clean_llm_env()
        llm_env["LLM_API_KEY"] = "sk-test-key"
        llm_env["LLM_BASE_URL"] = "https://generativelanguage.googleapis.com/v1beta/openai"
        llm_env["LLM_MODEL"] = "gemini-helium"
        ol_subject[0]["description"] = "The psychology of persuasion, explored through six principles and how they shape everyday decisions."
        with mock.patch.dict(os.environ, llm_env, clear=True):
            with mock.patch.object(
                fetch_data.http_utils, "post_json", return_value=fake_llm_resp
            ) as post_ok:
                llm_payload = fetch_data.build_daily_payload(
                    apple_feeds_data={},
                    open_library_works=[],
                    open_library_subject_works=ol_subject,
                    weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                    now=now,
                    cover_checker=lambda _url: (True, "600x600"),
                )
        post_ok.assert_called_once()
        self.assertTrue(llm_payload["llm_localized"])
        self.assertEqual(llm_payload["featured_book"]["summary_source"], "llm_zh")
        self.assertIn("六大说服原则", llm_payload["featured_book"]["summary"])

        # If LLM errors out, silently keeps structured Chinese summary
        with mock.patch.dict(os.environ, llm_env, clear=True):
            with mock.patch.object(
                fetch_data.http_utils, "post_json", side_effect=requests.Timeout("llm timeout")
            ):
                stderr_buf = io.StringIO()
                with redirect_stderr(stderr_buf):
                    fallback_payload = fetch_data.build_daily_payload(
                        apple_feeds_data={},
                        open_library_works=[],
                        open_library_subject_works=ol_subject,
                        weekly_subject=fetch_data.TIER3_SUBJECT_BY_SLUG["psychology"],
                        now=now,
                        cover_checker=lambda _url: (True, "600x600"),
                    )
        self.assertFalse(fallback_payload["llm_localized"])
        self.assertEqual(fallback_payload["featured_book"]["summary_source"], "structured_zh")
        self.assertTrue(fallback_payload["featured_book"]["summary"].startswith("【全球热读 · 心理学】"))
        self.assertIn("WARNING", stderr_buf.getvalue())

    def test_history_store_roundtrip_on_bare_git_repo_persists_180d_dedup_and_snapshots(self) -> None:
        sample = self._sample_three_tier_feeds()
        feeds = {"apple_tw_paid": sample["apple_feeds"]["apple_tw_paid"]}
        lookup = sample["lookup"]
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "remote.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            store = history_store.HistoryStore(
                "daily-book",
                branch="upload-state",
                ttl_days=180,
                remote_url=str(bare),
            )
            self.assertEqual(store.path, "history/daily-book.json")

            day1 = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
            hist1 = fetch_data.load_history(store=store, now=day1)
            with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
                payload1 = fetch_data.build_daily_payload(
                    apple_feeds_data=feeds,
                    open_library_works=sample["ol_daily"],
                    open_library_scores=sample["ol_scores"],
                    history_data=hist1,
                    now=day1,
                    lookup_fn=lambda bid, _cc: lookup.get(bid),
                    cover_checker=lambda _url: (True, "600x600"),
                )
            self.assertEqual(payload1["featured_book"]["book_id"], "apple:2001")
            publish_fixture(fetch_data, payload1, store, day1)

            day2 = datetime(2026, 12, 31, 19, 0, tzinfo=TORONTO_TZ)
            hist2 = fetch_data.load_history(store=store, now=day2)
            self.assertIn("apple:2001", hist2["entries"])
            self.assertIn("snapshot:2026-12-30", hist2["entries"])

            with mock.patch.dict(os.environ, _clean_llm_env(), clear=True):
                payload2 = fetch_data.build_daily_payload(
                    apple_feeds_data=feeds,
                    open_library_works=sample["ol_daily"],
                    open_library_scores=sample["ol_scores"],
                    history_data=hist2,
                    now=day2,
                    lookup_fn=lambda bid, _cc: lookup.get(bid),
                    cover_checker=lambda _url: (True, "600x600"),
                )
            self.assertEqual(payload2["featured_book"]["book_id"], "apple:2002")
            self.assertEqual(payload2["previous_snapshot_date"], "2026-12-30")
            self.assertEqual(payload2["featured_book"]["delta_label"], "—")


class RenderAudioMetadataAndWorkflowTests(unittest.TestCase):
    def _demo_daily(self) -> dict:
        return fetch_data.build_demo_payload(now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ))

    def _demo_sunday(self, dt: datetime | None = None) -> dict:
        target = dt or datetime(2027, 1, 31, 19, 0, tzinfo=TORONTO_TZ)  # ISO week 4 -> cn_paid_top5
        return fetch_data.build_demo_payload(now=target)

    def test_audio_fallback_warns_when_daily_book_bgm_missing_and_prefers_it_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "daily_book_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "daily_book_16s.mp3"
            present_pref.write_bytes(b"stub-mp3")
            with mock.patch.object(
                generate_short.video_utils, "ensure_music", return_value=present_pref
            ) as ensure_mock:
                stderr_ok = io.StringIO()
                with redirect_stderr(stderr_ok):
                    chosen = generate_short.resolve_music_file(
                        preferred=present_pref,
                        fallback=video_utils.DEFAULT_MUSIC_FILE,
                    )
            self.assertEqual(chosen, present_pref)
            self.assertEqual(stderr_ok.getvalue(), "")
            ensure_mock.assert_called_once_with(present_pref)

    def test_prepare_cover_data_uri_validates_inline_http_small_and_corrupt(self) -> None:
        inline = "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="
        self.assertEqual(generate_short.prepare_cover_data_uri(inline, allow_demo=True), inline)

        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap", return_value=Image.new("RGB", (400, 600))) as fetch:
            uri = generate_short.prepare_cover_data_uri("https://is1-ssl.mzstatic.com/book.png")
        fetch.assert_called_once()
        self.assertTrue(uri.startswith("data:image/jpeg;base64,"))

        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap", return_value=Image.new("RGB", (300, 450))):
            with self.assertRaisesRegex(RuntimeError, "too small"):
                generate_short.prepare_cover_data_uri("https://is1-ssl.mzstatic.com/narrow.png")

        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap", return_value=Image.new("RGB", (1, 1))):
            with self.assertRaisesRegex(RuntimeError, "too small"):
                generate_short.prepare_cover_data_uri("https://is1-ssl.mzstatic.com/tiny.png")

        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap",
                               side_effect=generate_short.cover_fetch.CoverError("Invalid cover image")):
            with self.assertRaisesRegex(RuntimeError, "Invalid cover image"):
                generate_short.prepare_cover_data_uri("https://is1-ssl.mzstatic.com/broken.jpg")
        self.assertFalse(fetch_data.verify_cover_accessible(inline)[0])
        with self.assertRaises(ValueError):
            generate_short.prepare_cover_data_uri(inline)
        with self.assertRaises(ValueError):
            generate_short.prepare_cover_data_uri("https://unapproved.example.test/book.png")

    def test_pr3_t2s_kana_filter_min_cover_width_and_three_styles(self) -> None:
        # 1. Lightweight Traditional -> Simplified conversion
        self.assertEqual(
            fetch_data.to_simplified_zh("原子習慣：細微改變帶來巨大成就的實證法則"),
            "原子习惯：细微改变带来巨大成就的实证法则",
        )
        # Traditional & Simplified editions produce identical dedup fingerprints
        self.assertEqual(
            fetch_data.normalize_book_title("晶片戰爭（電子書）"),
            fetch_data.normalize_book_title("晶片战争(电子书)"),
        )

        # 2. Japanese kana title blocking
        self.assertFalse(fetch_data.is_valid_book_title("ノルウェイの森"))
        self.assertFalse(fetch_data.is_valid_book_title("コンビニ人間"))
        self.assertTrue(fetch_data.is_valid_book_title("挪威的森林"))
        kana_entry = _make_apple_rss_item("9999", "君の名は。", "新海誠")
        with self.assertRaisesRegex(ValueError, "invalid title"):
            fetch_data.parse_apple_rss_entry(
                kana_entry,
                chart_meta=fetch_data.APPLE_CHART_FEEDS[0],
                chart_rank=1,
            )

        # 3. Minimum cover width >= 360px
        with mock.patch.object(fetch_data.cover_fetch, "fetch_cover_bitmap", return_value=Image.new("RGB", (359, 540))):
            ok, reason = fetch_data.verify_cover_accessible("https://is1-ssl.mzstatic.com/blurry.jpg")
        self.assertFalse(ok)
        self.assertIn("placeholder_too_small:359x540", reason)

        with mock.patch.object(fetch_data.cover_fetch, "fetch_cover_bitmap", return_value=Image.new("RGB", (360, 540))):
            ok, reason = fetch_data.verify_cover_accessible("https://is1-ssl.mzstatic.com/sharp.jpg")
        self.assertTrue(ok)
        self.assertEqual(reason, "360x540")

        # 4. All 3 book-page magazine palettes render cleanly via STYLE_OVERRIDE
        demo_daily = self._demo_daily()
        with tempfile.TemporaryDirectory() as tmp:
            for override_val, expected_style in (
                ("1", "cream"),
                ("2", "hardcover"),
                ("3", "midnight"),
            ):
                with mock.patch.dict(os.environ, {"STYLE_OVERRIDE": override_val}, clear=False):
                    vm = generate_short.view_model(demo_daily, prefetch_covers=False)
                    self.assertEqual(vm["style"], expected_style)
                    cards = generate_short.render(demo_daily, Path(tmp) / expected_style)
                    generate_short.validate_cards(cards)

    def test_render_cards_passes_font_cover_and_safe_area_checks_for_daily_and_sunday_themes(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            daily_cards = generate_short.render(self._demo_daily(), Path(tmp) / "daily")
            generate_short.validate_cards(daily_cards)
            self.assertEqual([c.name for c in daily_cards], list(generate_short.CARD_NAMES))

            # Render Sunday Theme 0 (Chinese Paid) and Theme 3 (Tier 3 Subject English books)
            sun_paid_cards = generate_short.render(
                self._demo_sunday(datetime(2027, 1, 31, 19, 0, tzinfo=TORONTO_TZ)),
                Path(tmp) / "sun_paid",
            )
            generate_short.validate_cards(sun_paid_cards)

            sun_subject_cards = generate_short.render(
                self._demo_sunday(datetime(2027, 1, 24, 19, 0, tzinfo=TORONTO_TZ)),
                Path(tmp) / "sun_subject",
            )
            generate_short.validate_cards(sun_subject_cards)

    def test_render_rejects_underfilled_sunday_payload(self) -> None:
        broken = self._demo_sunday()
        broken["books"] = broken["books"][:3]
        with self.assertRaisesRegex(ValueError, "at least 5"):
            generate_short.view_model(broken)

    def test_title_description_roundtrips_with_youtube_upload_for_daily_and_all_sunday_themes(self) -> None:
        payloads_and_phrases = [
            (self._demo_daily(), "今日飙升 1 本书"),
            (self._demo_sunday(datetime(2027, 1, 31, 19, 0, tzinfo=TORONTO_TZ)), "中文付费畅销 TOP 5"),
            (self._demo_sunday(datetime(2027, 1, 10, 19, 0, tzinfo=TORONTO_TZ)), "中文热门免费 TOP 5"),
            (self._demo_sunday(datetime(2027, 1, 17, 19, 0, tzinfo=TORONTO_TZ)), "全球飙升热读 TOP 5"),
            (self._demo_sunday(datetime(2027, 1, 24, 19, 0, tzinfo=TORONTO_TZ)), "自然科学专题书单 TOP 5"),
        ]
        for payload, expected_phrase in payloads_and_phrases:
            title, desc, content = generate_short.build_title_description(payload)
            self.assertLessEqual(len(title), 100)
            self.assertIn("#Shorts", title)
            self.assertIn("一日一书", title)
            self.assertIn(expected_phrase, desc)
            self.assertIn("Apple Books", desc)
            self.assertIn("Open Library", desc)

            with tempfile.TemporaryDirectory() as tmp:
                meta = Path(tmp) / "title_description.txt"
                meta.write_text(content, encoding="utf-8")
                parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
            self.assertEqual(parsed_title, title)
            self.assertIn("#Shorts", parsed_desc)

        # Overlong book title truncates safely <= 100 chars while keeping #Shorts
        long_payload = self._demo_daily()
        long_payload["books"][0]["short_title"] = (
            "一部名字极其冗长且包含超多副标题与年代考据注释的复古书房典藏研究全集增订精装版上下卷" * 2
        )
        long_title, _d, long_content = generate_short.build_title_description(long_payload)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    def test_youtube_upload_cli_contract_for_daily_book_channel(self) -> None:
        payload = self._demo_daily()
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / "Daily Book 2026-12-30.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_DAILY_BOOK_98765"}]
            }
            captured_upload_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_upload_kwargs.update(kwargs)
                return "vid-book-888"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_DAILY_BOOK_98765"},
                clear=False,
            ):
                with mock.patch.object(youtube_upload, "inspect_short_format"):
                    with mock.patch.object(youtube_upload, "build_youtube_client", return_value=yt):
                        with mock.patch.object(
                            youtube_upload,
                            "load_upload_state",
                            return_value=({"version": 1, "uploads": {}}, None),
                        ):
                            with mock.patch.object(
                                youtube_upload, "update_upload_state_entry", return_value=({}, "sha-ok")
                            ) as save_mock:
                                with mock.patch.object(
                                    youtube_upload, "upload_video", side_effect=fake_upload
                                ):
                                    youtube_upload.main(
                                        [
                                            "--channel",
                                            "daily-book",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Daily Book *.mp4",
                                            "--category-id",
                                            "27",
                                            "--tags",
                                            "Shorts,一日一书,每日好书,书单推荐",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "daily-book")
            self.assertEqual(captured_upload_kwargs["category_id"], "27")
            self.assertEqual(captured_upload_kwargs["tags"], ["Shorts", "一日一书", "每日好书", "书单推荐"])

    def test_workflows_and_control_plane_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        book_wf = (wf_dir / "daily-book.yml").read_text(encoding="utf-8")
        self.assertIn("environment: daily-book", book_wf)
        self.assertIn("group: daily-book-short", book_wf)
        self.assertIn("UPLOAD_STATE_BRANCH: upload-state", book_wf)
        self.assertIn("demo:", book_wf)
        self.assertIn("LLM_API_KEY:", book_wf)
        self.assertIn("shared/youtube_upload.py", book_wf)
        self.assertIn("--channel daily-book", book_wf)
        self.assertIn("Daily Book *.mp4", book_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", book_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "daily-book.yml"', publish_all)
        self.assertIn("daily_book_demo", publish_all)
        weekday_end = publish_all.index("fi")
        book_dispatch_pos = publish_all.index('dispatch_workflow "daily-book.yml"')
        self.assertGreater(book_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/daily-book/**", validate_wf)
        self.assertIn(".github/workflows/daily-book.yml", validate_wf)
        self.assertIn("channels/daily-book/fetch_data.py", validate_wf)
        self.assertIn("channels/daily-book/generate_short.py", validate_wf)
        self.assertIn("channels/daily-book/tests", validate_wf)


if __name__ == "__main__":
    unittest.main()
