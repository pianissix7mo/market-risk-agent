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
) -> dict:
    item = {
        "key": f"/works/{olid}",
        "title": title,
        "author_name": authors,
        "first_publish_year": year,
        "edition_count": edition_count,
    }
    if cover_i is not None:
        item["cover_i"] = cover_i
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


class DualSourceFetchAndParsingTests(unittest.TestCase):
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

        # Explicit item must raise in parse_apple_rss_entry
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
        self.assertEqual(enriched["genre_label"], "經濟與商業 · 社會科學")

    def test_open_library_fetch_enforces_default_false_and_filters_bogus_titles(self) -> None:
        daily_payload = {
            "works": [
                _make_ol_work("OL111W", "No, original English-language work", ["Some Author"], cover_i=12345),
                _make_ol_work("OL222W", "Atomic Habits", ["James Clear"], cover_i=12539702, year=2018),
                _make_ol_work("OL333W", "No Cover Book", ["Anon"], cover_i=None),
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
                return daily_payload
            if "search.json" in url:
                return search_payload
            if "/works/OL222W.json" in url:
                return work_payload
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            works = fetch_data.fetch_open_library_daily(limit=25)
            scores = fetch_data.fetch_open_library_trending_scores(limit=25)
            work_info = fetch_data.fetch_open_library_work("OL222W")

        self.assertEqual(len(works), 3)
        self.assertIn("ol:OL222W", scores)
        self.assertEqual(scores["ol:OL222W"]["trending_z_score"], 4.25)

        # Bogus title and missing cover_i must be rejected cleanly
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

        enriched = fetch_data.enrich_open_library_candidate(parsed, ol_work_fn=lambda _id: work_info)
        self.assertIn("Tiny changes deliver remarkable compounding results", enriched["summary"])
        self.assertEqual(enriched["genre_label"], "个人成长 · 心理洞察")

        # Open Library cover URL WITHOUT ?default=false must fail validation
        with self.assertRaisesRegex(ValueError, "default=false"):
            fetch_data.validate_cover_url_format(
                "https://covers.openlibrary.org/b/id/12539702-L.jpg",
                source_family="open_library",
            )

    def test_fetch_live_sources_degrades_gracefully_when_optional_endpoints_fail(self) -> None:
        def fake_get_json(url: str, **kwargs):
            if "tw/books/top-paid" in url:
                return {"feed": {"results": []}}
            if "tw/books/top-free" in url:
                return {"feed": {"results": [_make_apple_rss_item("881082488", "孫子兵法", "孫武")]}}
            if "rss.marketingtools.apple.com" in url:
                raise requests.ConnectionError("regional feed timeout")
            if "trending/daily.json" in url:
                return {"works": [_make_ol_work("OL82563W", "Harry Potter", ["J. K. Rowling"], cover_i=15155833)]}
            if "search.json" in url:
                raise requests.HTTPError("503 Service Unavailable")
            raise AssertionError(url)

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            apple_feeds, ol_works, ol_scores, errors = fetch_data.fetch_live_sources()

        self.assertEqual(len(apple_feeds["apple_tw_paid"]), 0)
        self.assertEqual(len(apple_feeds["apple_tw_free"]), 1)
        self.assertEqual(len(ol_works), 1)
        self.assertEqual(ol_scores, {})
        self.assertTrue(any("open_library_search_optional" in err for err in errors))


class DedupModeAndCoverFallbackTests(unittest.TestCase):
    def _sample_dual_feeds(self) -> tuple[dict, dict, list, dict]:
        apple_tw_paid = [
            _make_apple_rss_item("2001", "置身事内", "兰小欢"),
            _make_apple_rss_item("2002", "长安的荔枝", "马伯庸"),
            _make_apple_rss_item("2003", "纳瓦尔宝典", "埃里克·乔根森"),
            _make_apple_rss_item("2004", "芯片战争", "克里斯·米勒"),
            _make_apple_rss_item("2005", "人类简史", "尤瓦尔·赫拉利"),
        ]
        lookup = {
            "2001": _make_itunes_lookup_item("2001", "置身事内", "兰小欢", rating=4.8, rating_count=4000),
            "2002": _make_itunes_lookup_item("2002", "长安的荔枝", "马伯庸", rating=4.7, rating_count=3500),
            "2003": _make_itunes_lookup_item("2003", "纳瓦尔宝典", "埃里克·乔根森", rating=4.6, rating_count=2800),
            "2004": _make_itunes_lookup_item("2004", "芯片战争", "克里斯·米勒", rating=4.7, rating_count=2100),
            "2005": _make_itunes_lookup_item("2005", "人类简史", "尤瓦尔·赫拉利", rating=4.9, rating_count=6200),
        }
        ol_works = [
            _make_ol_work("OL1001W", "Atomic Habits", ["James Clear"], cover_i=12539702),
            _make_ol_work("OL1002W", "The Psychology of Money", ["Morgan Housel"], cover_i=10389354),
            _make_ol_work("OL1003W", "Deep Work", ["Cal Newport"], cover_i=8315302),
        ]
        ol_scores = {
            "ol:OL1001W": {"trending_z_score": 4.5, "ratings_average": 4.4, "ratings_count": 5000},
            "ol:OL1002W": {"trending_z_score": 3.6, "ratings_average": 4.5, "ratings_count": 3200},
            "ol:OL1003W": {"trending_z_score": 2.9, "ratings_average": 4.3, "ratings_count": 2100},
        }
        return {"apple_tw_paid": apple_tw_paid}, lookup, ol_works, ol_scores

    def test_180_day_dedup_skips_recent_books_allows_expired_and_keeps_same_day_idempotent(self) -> None:
        feeds, lookup, ol_works, ol_scores = self._sample_dual_feeds()
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)  # Wednesday -> daily_book
        utc_now = now.astimezone(timezone.utc)

        history = _make_history(
            {
                # Yesterday's snapshot for delta computation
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
                # Book #1 recommended 15 days ago -> MUST skip
                "apple:2001": {
                    "recorded_at": (utc_now - timedelta(days=15)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-12-15"},
                },
                # Book #2 recommended 179 days ago -> still inside 180d -> MUST skip
                "apple:2002": {
                    "recorded_at": (utc_now - timedelta(days=179)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-07-04"},
                },
                # Book #3 recommended 181 days ago -> EXPIRED beyond 180d -> ELIGIBLE!
                "apple:2003": {
                    "recorded_at": (utc_now - timedelta(days=181)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-07-02"},
                },
            }
        )

        payload = fetch_data.build_daily_payload(
            apple_feeds_data=feeds,
            open_library_works=ol_works,
            open_library_scores=ol_scores,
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
            "meta": {"kind": "recommended", "market_date": "2026-12-30"},
        }
        rerun = fetch_data.build_daily_payload(
            apple_feeds_data=feeds,
            open_library_works=ol_works,
            open_library_scores=ol_scores,
            history_data=history,
            now=now,
            lookup_fn=lambda bid, _cc: lookup.get(bid),
            cover_checker=lambda _url: (True, "600x600"),
        )
        self.assertEqual(rerun["featured_book"]["book_id"], "apple:2003")

    def test_sunday_mode_switches_to_weekly_top5_and_ignores_180d_single_book_exclusion(self) -> None:
        feeds, lookup, ol_works, ol_scores = self._sample_dual_feeds()
        # 2027-01-03 is a Sunday; 2027-01-02 is a Saturday
        sat_now = datetime(2027, 1, 2, 19, 0, tzinfo=TORONTO_TZ)
        sun_now = datetime(2027, 1, 3, 19, 0, tzinfo=TORONTO_TZ)
        utc_sun = sun_now.astimezone(timezone.utc)

        history = _make_history(
            {
                "snapshot:2027-01-02": {
                    "recorded_at": (utc_sun - timedelta(days=1)).isoformat(timespec="seconds"),
                    "meta": {
                        "kind": "snapshot",
                        "market_date": "2027-01-02",
                        "ranks": {
                            "apple:2001": 4,
                            "apple:2002": 2,
                            "apple:2003": 1,
                            "ol:OL1001W": 3,
                        },
                    },
                },
                # Even though 2001 & 2002 were recommended earlier this week, Sunday Top 5 includes them!
                "apple:2001": {
                    "recorded_at": (utc_sun - timedelta(days=2)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2027-01-01"},
                },
                "apple:2002": {
                    "recorded_at": (utc_sun - timedelta(days=3)).isoformat(timespec="seconds"),
                    "meta": {"kind": "recommended", "market_date": "2026-12-31"},
                },
            }
        )

        sat_payload = fetch_data.build_daily_payload(
            apple_feeds_data=feeds,
            open_library_works=ol_works,
            open_library_scores=ol_scores,
            history_data=history,
            now=sat_now,
            lookup_fn=lambda bid, _cc: lookup.get(bid),
            cover_checker=lambda _url: (True, "600x600"),
        )
        self.assertEqual(sat_payload["mode"], "daily_book")
        self.assertEqual(len(sat_payload["books"]), 1)
        self.assertNotIn(sat_payload["featured_book"]["book_id"], {"apple:2001", "apple:2002"})

        sun_payload = fetch_data.build_daily_payload(
            apple_feeds_data=feeds,
            open_library_works=ol_works,
            open_library_scores=ol_scores,
            history_data=history,
            now=sun_now,
            lookup_fn=lambda bid, _cc: lookup.get(bid),
            cover_checker=lambda _url: (True, "600x600"),
        )
        self.assertEqual(sun_payload["mode"], "weekly_top5")
        self.assertEqual(sun_payload["mode_label"], "本周热门书单 Top 5")
        self.assertEqual(len(sun_payload["books"]), 5)
        self.assertEqual(sun_payload["history_record_ids"], [])
        # Should include both Chinese Apple Books and Open Library global books
        families = {b["source_family"] for b in sun_payload["books"]}
        self.assertEqual(families, {"apple", "open_library"})
        top5_ids = {b["book_id"] for b in sun_payload["books"]}
        self.assertIn("apple:2001", top5_ids)
        self.assertEqual(len(top5_ids), 5)

    def test_cover_404_and_1x1_placeholder_fallback_to_next_candidate_and_fail_closed(self) -> None:
        feeds, lookup, ol_works, ol_scores = self._sample_dual_feeds()
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        good_png = _png_bytes(400, 600)
        tiny_placeholder = _png_bytes(1, 1)

        calls_for_404: list[str] = []

        def fake_requests_request(method: str, url: str, **kwargs):
            if "/2001/" in url:
                calls_for_404.append(url)
                return _http_response(404)
            if "/2002/" in url:
                return _http_response(200, tiny_placeholder)
            return _http_response(200, good_png)

        with mock.patch.object(
            fetch_data.http_utils.requests, "request", side_effect=fake_requests_request
        ):
            payload = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=ol_works,
                open_library_scores=ol_scores,
                history_data=None,
                now=now,
                lookup_fn=lambda bid, _cc: lookup.get(bid),
                cover_checker=fetch_data.verify_cover_accessible,
            )

        # Book 2001 (404, never retried by http_utils) and 2002 (1x1 placeholder) must be skipped -> 2003 selected!
        self.assertEqual(len(calls_for_404), 1)
        self.assertEqual(payload["featured_book"]["book_id"], "apple:2003")
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["cover_fallback_count"], 2)
        reasons = {item["book_id"]: item["reason"] for item in payload["quality_gate"]["skipped_covers"]}
        self.assertEqual(reasons["apple:2001"], "http_404")
        self.assertIn("placeholder_too_small", reasons["apple:2002"])

        # Sunday Top 5 must also skip 404 covers and backfill to 5 valid books
        sun_now = datetime(2027, 1, 3, 19, 0, tzinfo=TORONTO_TZ)
        with mock.patch.object(
            fetch_data.http_utils.requests, "request", side_effect=fake_requests_request
        ):
            sun_payload = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=ol_works,
                open_library_scores=ol_scores,
                history_data=None,
                now=sun_now,
                lookup_fn=lambda bid, _cc: lookup.get(bid),
                cover_checker=fetch_data.verify_cover_accessible,
            )
        self.assertEqual(len(sun_payload["books"]), 5)
        sun_ids = {b["book_id"] for b in sun_payload["books"]}
        self.assertNotIn("apple:2001", sun_ids)
        self.assertNotIn("apple:2002", sun_ids)
        self.assertEqual(sun_payload["quality_gate"]["cover_fallback_count"], 2)

        # Fail-closed: if ALL covers 404, must raise RuntimeError
        with mock.patch.object(
            fetch_data.http_utils.requests, "request", return_value=_http_response(404)
        ):
            with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
                fetch_data.build_daily_payload(
                    apple_feeds_data=feeds,
                    open_library_works=ol_works,
                    open_library_scores=ol_scores,
                    history_data=None,
                    now=now,
                    lookup_fn=lambda bid, _cc: lookup.get(bid),
                    cover_checker=fetch_data.verify_cover_accessible,
                )

    def test_history_store_roundtrip_on_bare_git_repo_persists_180d_dedup_and_snapshots(self) -> None:
        feeds, lookup, ol_works, ol_scores = self._sample_dual_feeds()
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

            # Day 1 (Wednesday 2026-12-30): picks apple:2001 and saves snapshot + recommendation
            day1 = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
            hist1 = fetch_data.load_history(store=store, now=day1)
            payload1 = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=ol_works,
                open_library_scores=ol_scores,
                history_data=hist1,
                now=day1,
                lookup_fn=lambda bid, _cc: lookup.get(bid),
                cover_checker=lambda _url: (True, "600x600"),
            )
            self.assertEqual(payload1["featured_book"]["book_id"], "apple:2001")
            fetch_data.save_history_snapshot(payload1, store=store, now=day1)

            # Day 2 (Thursday 2026-12-31): apple:2001 MUST be skipped, picks apple:2002
            day2 = datetime(2026, 12, 31, 19, 0, tzinfo=TORONTO_TZ)
            hist2 = fetch_data.load_history(store=store, now=day2)
            self.assertIn("apple:2001", hist2["entries"])
            self.assertIn("snapshot:2026-12-30", hist2["entries"])

            payload2 = fetch_data.build_daily_payload(
                apple_feeds_data=feeds,
                open_library_works=ol_works,
                open_library_scores=ol_scores,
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

    def _demo_sunday(self) -> dict:
        return fetch_data.build_demo_payload(now=datetime(2027, 1, 3, 19, 0, tzinfo=TORONTO_TZ))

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
        self.assertEqual(generate_short.prepare_cover_data_uri(inline), inline)

        ok_resp = mock.Mock(content=_png_bytes(300, 450))
        with mock.patch.object(generate_short.http_utils, "get", return_value=ok_resp):
            uri = generate_short.prepare_cover_data_uri("https://example.com/book.png")
        self.assertTrue(uri.startswith("data:image/jpeg;base64,"))

        tiny_resp = mock.Mock(content=_png_bytes(1, 1))
        with mock.patch.object(generate_short.http_utils, "get", return_value=tiny_resp):
            with self.assertRaisesRegex(RuntimeError, "too small"):
                generate_short.prepare_cover_data_uri("https://example.com/tiny.png")

        bad_resp = mock.Mock(content=b"not-an-image")
        with mock.patch.object(generate_short.http_utils, "get", return_value=bad_resp):
            with self.assertRaisesRegex(RuntimeError, "Invalid cover image"):
                generate_short.prepare_cover_data_uri("https://example.com/broken.jpg")

    def test_render_cards_passes_font_cover_and_safe_area_checks_for_both_modes(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            daily_cards = generate_short.render(self._demo_daily(), Path(tmp) / "daily")
            generate_short.validate_cards(daily_cards)
            self.assertEqual([c.name for c in daily_cards], list(generate_short.CARD_NAMES))

            sunday_cards = generate_short.render(self._demo_sunday(), Path(tmp) / "sunday")
            generate_short.validate_cards(sunday_cards)
            self.assertEqual([c.name for c in sunday_cards], list(generate_short.CARD_NAMES))

    def test_render_rejects_underfilled_sunday_payload(self) -> None:
        broken = self._demo_sunday()
        broken["books"] = broken["books"][:3]
        with self.assertRaisesRegex(ValueError, "at least 5"):
            generate_short.view_model(broken)

    def test_title_description_roundtrips_with_youtube_upload_for_both_modes_and_truncates(self) -> None:
        for payload, expected_phrase in (
            (self._demo_daily(), "今日飙升 1 本书"),
            (self._demo_sunday(), "本周热门书单 TOP 5"),
        ):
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
                                youtube_upload, "save_upload_state", return_value="sha-ok"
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
