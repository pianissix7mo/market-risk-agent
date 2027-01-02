from __future__ import annotations

from contextlib import redirect_stderr
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from PIL import Image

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
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _make_media(
    *,
    anime_id: int,
    english: str | None = None,
    romaji: str | None = None,
    average_score: int | None = 85,
    trending: int = 1200,
    popularity: int = 150_000,
    episodes: int | None = 12,
    season_year: int | None = 2026,
    media_format: str | None = "TV",
    next_episode: int | None = 8,
    cover_large: str | None = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/bx1.jpg",
    cover_color: str | None = "#7c3aed",
    genres: list[str] | None = None,
    is_adult: object = False,
    media_type: str = "ANIME",
    relations: list[dict] | None = None,
) -> dict:
    record = {
        "id": anime_id,
        "type": media_type,
        "isAdult": is_adult,
        "title": {
            "english": english,
            "romaji": romaji,
        },
        "averageScore": average_score,
        "trending": trending,
        "popularity": popularity,
        "episodes": episodes,
        "seasonYear": season_year,
        "format": media_format,
        "nextAiringEpisode": {"episode": next_episode} if next_episode is not None else None,
        "coverImage": {
            "large": cover_large,
            "color": cover_color,
        },
        "genres": genres if genres is not None else ["Action", "Fantasy"],
    }
    if relations is not None:
        record["relations"] = {"edges": relations}
    return record


def _sample_graphql_response() -> dict:
    return {
        "data": {
            "Page": {
                "media": [
                    # NSFW entries that MUST be filtered out despite high trending/score
                    _make_media(
                        anime_id=9001,
                        english="Adult Flagged Show",
                        average_score=96,
                        trending=9500,
                        is_adult=True,
                        genres=["Drama"],
                    ),
                    _make_media(
                        anime_id=9002,
                        english="Hentai Genre Show",
                        average_score=95,
                        trending=9100,
                        is_adult=False,
                        genres=["Romance", "Hentai"],
                    ),
                    _make_media(
                        anime_id=9003,
                        english="Erotica Genre Show",
                        average_score=94,
                        trending=8900,
                        is_adult=False,
                        genres=["Erotica"],
                    ),
                    # Valid currently airing anime (6 items -> Top 5 selected, all 6 saved in snapshot)
                    _make_media(
                        anime_id=101,
                        english="Solo Leveling Season 2",
                        romaji="Ore dake Level Up na Ken 2",
                        average_score=87,
                        trending=1900,
                        popularity=350_000,
                        episodes=13,
                        next_episode=8,
                        cover_color="#6366f1",
                        genres=["Action", "Adventure", "Fantasy"],
                    ),
                    _make_media(
                        anime_id=102,
                        english=None,  # Must fall back to romaji cleanly
                        romaji="Sousou no Frieren 2nd Season",
                        average_score=91,
                        trending=1650,
                        popularity=420_000,
                        episodes=24,
                        next_episode=15,
                        cover_color="#38bdf8",
                        genres=["Adventure", "Drama", "Fantasy"],
                    ),
                    _make_media(
                        anime_id=103,
                        english="DAN DA DAN Season 2",
                        romaji="Dandadan 2nd Season",
                        average_score=86,
                        trending=1400,
                        popularity=280_000,
                        episodes=12,
                        next_episode=1,  # Premiere not aired yet -> EP 01 (not EP 00)
                        cover_color="#ec4899",
                        genres=["Action", "Comedy", "Supernatural"],
                    ),
                    _make_media(
                        anime_id=104,
                        english="SAKAMOTO DAYS",
                        romaji="SAKAMOTO DAYS",
                        average_score=None,  # Unrated show -> NR
                        trending=1150,
                        popularity=210_000,
                        episodes=11,
                        next_episode=None,  # Fallback to "11 EPS"
                        cover_color="#f59e0b",
                        genres=["Action", "Comedy"],
                    ),
                    _make_media(
                        anime_id=105,
                        english="The Apothecary Diaries Season 2",
                        romaji="Kusuriya no Hitorigoto 2",
                        average_score=88,
                        trending=980,
                        popularity=240_000,
                        episodes=24,
                        next_episode=7,
                        cover_color="#10b981",
                        genres=["Drama", "Mystery"],
                    ),
                    _make_media(
                        anime_id=106,
                        english="ONE PIECE",
                        romaji="ONE PIECE",
                        average_score=88,
                        trending=820,
                        popularity=600_000,
                        episodes=None,
                        next_episode=1134,
                        cover_color="#ef4444",
                        genres=["Action", "Adventure"],
                    ),
                ]
            }
        }
    }


def _make_history_data(entries: dict) -> dict:
    return {
        "version": history_store.SCHEMA_VERSION,
        "channel": "anime-atlas",
        "updated_at": "2026-12-29T23:55:00+00:00",
        "entries": entries,
    }


class SlotRoutingAndPoolTests(unittest.TestCase):
    def test_auto_slot_routes_all_seven_america_toronto_weekdays_and_overrides(self) -> None:
        # 2026-12-28 is Monday through 2027-01-03 Sunday
        expected = [
            (datetime(2026, 12, 28, 19, 0, tzinfo=TORONTO_TZ), "mon"),
            (datetime(2026, 12, 29, 19, 0, tzinfo=TORONTO_TZ), "tue"),
            (datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ), "wed"),
            (datetime(2026, 12, 31, 19, 0, tzinfo=TORONTO_TZ), "thu"),
            (datetime(2027, 1, 1, 19, 0, tzinfo=TORONTO_TZ), "fri"),
            (datetime(2027, 1, 2, 19, 0, tzinfo=TORONTO_TZ), "sat"),
            (datetime(2027, 1, 3, 19, 0, tzinfo=TORONTO_TZ), "sun"),
        ]
        for dt, slot in expected:
            self.assertEqual(fetch_data.resolve_slot("auto", now=dt), slot)

        # UTC late night (01:00 UTC Tue = 20:00 EST Mon in America/Toronto) must route to Mon
        utc_tue_early = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(fetch_data.resolve_slot("auto", now=utc_tue_early), "mon")

        # Explicit --slot overrides work regardless of weekday
        wed_dt = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        for slot in fetch_data.VALID_SLOTS:
            self.assertEqual(fetch_data.resolve_slot(slot, now=wed_dt), slot)

        with self.assertRaisesRegex(ValueError, "Unsupported slot"):
            fetch_data.resolve_slot("funday", now=wed_dt)

    def test_friday_genre_pool_and_saturday_studio_year_pool_exceed_52_unique_safe_themes(self) -> None:
        fri_pool = fetch_data.GENRE_SPOTLIGHT_POOL
        self.assertGreaterEqual(len(fri_pool), 52)
        fri_keys = [item["key"] for item in fri_pool]
        self.assertEqual(len(fri_keys), len(set(fri_keys)))
        fri_labels = {item["label"] for item in fri_pool}
        for required in (
            "Sci-Fi · 2010s",
            "Psychological · All-Time",
            "Action · 2020s",
            "Romance · Top Rated",
        ):
            self.assertIn(required, fri_labels)
        for item in fri_pool:
            self.assertNotIn(item["genre"].lower(), {"hentai", "erotica", "ecchi"})

        sat_pool = fetch_data.STUDIO_YEAR_CLASSICS_POOL
        self.assertGreaterEqual(len(sat_pool), 52)
        sat_keys = [item["key"] for item in sat_pool]
        self.assertEqual(len(sat_keys), len(set(sat_keys)))
        studio_names = {item["studio_name"] for item in sat_pool if item["kind"] == "studio"}
        for required_studio in (
            "MAPPA",
            "Ufotable",
            "Kyoto Animation",
            "Madhouse",
            "Bones",
            "Wit Studio",
            "Sunrise",
            "Production I.G",
        ):
            self.assertIn(required_studio, studio_names)
        years = {item["year"] for item in sat_pool if item["kind"] == "year"}
        self.assertEqual(years, set(range(1995, 2026)))


class SevenSlotAniListFetchAndLogicTests(unittest.TestCase):
    def test_monday_trending_query_and_7day_delta_ignores_24h_and_same_day_snapshots(self) -> None:
        with mock.patch.object(
            fetch_data.http_utils, "post_json", return_value=_sample_graphql_response()
        ) as post_mock:
            media = fetch_data.fetch_trending_media()

        self.assertEqual(len(media), 9)
        post_mock.assert_called_once()
        self.assertEqual(post_mock.call_args.args[0], "https://graphql.anilist.co")
        body = post_mock.call_args.kwargs["json_body"]
        self.assertEqual(body["variables"], {"page": 1, "perPage": fetch_data.ANILIST_PER_PAGE})
        query = body["query"]
        for frag in (
            "type: ANIME",
            "status: RELEASING",
            "sort: [TRENDING_DESC]",
            "isAdult: false",
            'genre_not_in: ["Hentai", "Erotica"]',
        ):
            self.assertIn(frag, query)

        # GraphQL error payload must fail closed
        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            return_value={"data": None, "errors": [{"message": "Rate limited"}]},
        ):
            with self.assertRaisesRegex(RuntimeError, "AniList GraphQL errors.*Rate limited"):
                fetch_data.fetch_trending_media()

        # Monday 2026-12-28 must compare against last Monday 2026-12-21 (7 days ago),
        # strictly IGNORING yesterday (2026-12-27, 24h ago) and same-day (2026-12-28).
        mon_now = datetime(2026, 12, 28, 19, 0, tzinfo=TORONTO_TZ)
        history = _make_history_data(
            {
                "snapshot:mon:2026-12-21": {
                    "recorded_at": "2026-12-21T23:55:00+00:00",
                    "meta": {
                        "slot": "mon",
                        "market_date": "2026-12-21",
                        "ranks": {
                            "103": 1,  # #1 -> #3 => ▼ -2
                            "102": 2,  # #2 -> #2 => —
                            "101": 4,  # #4 -> #1 => ▲ +3
                            "105": 8,  # #8 -> #5 => ▲ +3
                            # 104 absent => NEW
                        },
                    },
                },
                # 24h ago snapshot MUST be ignored!
                "snapshot:mon:2026-12-27": {
                    "recorded_at": "2026-12-27T23:55:00+00:00",
                    "meta": {
                        "slot": "mon",
                        "market_date": "2026-12-27",
                        "ranks": {"101": 1, "102": 2, "103": 3, "104": 4, "105": 5},
                    },
                },
                # Same-day snapshot MUST be ignored!
                "snapshot:mon:2026-12-28": {
                    "recorded_at": "2026-12-28T19:00:00+00:00",
                    "meta": {
                        "slot": "mon",
                        "market_date": "2026-12-28",
                        "ranks": {"101": 1, "102": 2, "103": 3, "104": 4, "105": 5},
                    },
                },
            }
        )

        payload = fetch_data.build_monday_payload(media, history_data=history, now=mon_now)
        self.assertEqual(payload["slot"], "mon")
        self.assertEqual(payload["board_title"], "Weekly Top 5 Trending Airing")
        self.assertEqual(payload["previous_snapshot_date"], "2026-12-21")
        self.assertEqual(payload["quality_gate"]["nsfw_filtered_count"], 3)

        by_id = {item["id"]: item for item in payload["anime"]}
        self.assertEqual(by_id[101]["delta_label"], "▲ +3")
        self.assertEqual(by_id[101]["episode_label"], "EP 07")
        self.assertEqual(by_id[102]["title"], "Sousou no Frieren 2nd Season")
        self.assertEqual(by_id[102]["delta_label"], "—")
        self.assertEqual(by_id[103]["delta_label"], "▼ -2")
        self.assertEqual(by_id[103]["episode_label"], "EP 01")
        self.assertEqual(by_id[104]["delta_label"], "NEW")
        self.assertEqual(by_id[104]["score_label"], "NR")
        self.assertEqual(by_id[104]["episode_label"], "11 EPS")
        self.assertEqual(by_id[105]["delta_label"], "▲ +3")

        # When ONLY a 24h snapshot exists, weekly diff must treat all 5 as NEW (not diff 24h)
        only_24h = _make_history_data(
            {
                "snapshot:mon:2026-12-27": {
                    "recorded_at": "2026-12-27T23:55:00+00:00",
                    "meta": {"slot": "mon", "ranks": {"101": 1, "102": 2, "103": 3, "104": 4, "105": 5}},
                }
            }
        )
        no_weekly = fetch_data.build_monday_payload(media, history_data=only_24h, now=mon_now)
        self.assertIsNone(no_weekly["previous_snapshot_date"])
        self.assertEqual([a["delta_label"] for a in no_weekly["anime"]], ["NEW"] * 5)

    def test_tuesday_highest_rated_filters_score_gt_70_and_diffs_only_tuesday_snapshot(self) -> None:
        tue_now = datetime(2026, 12, 29, 19, 0, tzinfo=TORONTO_TZ)
        raw = [
            _make_media(anime_id=901, english="Adult 99", average_score=99, is_adult=True),
            _make_media(anime_id=902, english="Hentai 98", average_score=98, genres=["Hentai"]),
            _make_media(anime_id=200, english="Cutoff Score 70", average_score=70, popularity=900_000),
            _make_media(anime_id=201, english="Frieren S2", average_score=91, popularity=400_000, trending=0),
            _make_media(anime_id=202, english="Apothecary S2", average_score=88, popularity=250_000),
            _make_media(anime_id=203, english="Solo Leveling S2", average_score=87, popularity=350_000),
            _make_media(anime_id=204, english="DAN DA DAN S2", average_score=86, popularity=280_000),
            _make_media(anime_id=205, english="Medalist", average_score=84, popularity=40_000),
        ]
        # History has a Monday trending snapshot AND a last Tuesday score snapshot.
        # Tuesday MUST compare strictly against snapshot:tue:2026-12-22!
        history = _make_history_data(
            {
                "snapshot:mon:2026-12-21": {
                    "recorded_at": "2026-12-21T23:55:00+00:00",
                    "meta": {"slot": "mon", "ranks": {"201": 5, "202": 4, "203": 3, "204": 2, "205": 1}},
                },
                "snapshot:tue:2026-12-22": {
                    "recorded_at": "2026-12-22T23:55:00+00:00",
                    "meta": {
                        "slot": "tue",
                        "ranks": {"202": 1, "201": 2, "203": 3, "204": 6},
                    },
                },
            }
        )
        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            return_value={"data": {"Page": {"media": raw}}},
        ) as post_mock:
            payload = fetch_data.fetch_slot_data("tue", history_data=history, now=tue_now)

        body = post_mock.call_args.kwargs["json_body"]
        self.assertIn("averageScore_greater: $minScore", body["query"])
        self.assertIn("sort: [SCORE_DESC]", body["query"])
        self.assertIn("isAdult: false", body["query"])
        self.assertEqual(body["variables"]["minScore"], 70)

        self.assertEqual(payload["slot"], "tue")
        self.assertEqual(payload["board_title"], "Top 5 Highest Rated This Season")
        self.assertEqual(payload["previous_snapshot_date"], "2026-12-22")
        ids = [a["id"] for a in payload["anime"]]
        self.assertEqual(ids, [201, 202, 203, 204, 205])
        self.assertNotIn(200, ids)  # score == 70 excluded
        self.assertEqual(
            [a["delta_label"] for a in payload["anime"]],
            ["▲ +1", "▼ -1", "—", "▲ +2", "NEW"],
        )

    def test_wednesday_underrated_gems_allows_repeats_but_excludes_top10_popular_and_nsfw(self) -> None:
        wed_now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        # Top 10 most popular airing shows (ids 301..310)
        popular_raw = [
            {"id": 300 + i, "isAdult": False, "popularity": 600_000 - i * 20_000, "genres": ["Action"]}
            for i in range(1, 13)
        ]
        # High-score airing candidates including top-10 popular, score<=74, NSFW,
        # previously featured shows remain eligible at both ages.
        high_score_raw = [
            _make_media(anime_id=999, english="Adult Gem", average_score=95, popularity=5_000, is_adult=True),
            _make_media(anime_id=998, english="Hentai Gem", average_score=94, popularity=4_000, genres=["Hentai"]),
            _make_media(anime_id=301, english="Top Popular #1", average_score=92, popularity=580_000),
            _make_media(anime_id=310, english="Top Popular #10", average_score=90, popularity=400_000),
            _make_media(anime_id=400, english="Score 74 Border", average_score=74, popularity=10_000),
            _make_media(anime_id=401, english="Recent 10d Gem", average_score=89, popularity=15_000),
            _make_media(anime_id=402, english="Expired 30d Gem", average_score=88, popularity=18_000),
            _make_media(anime_id=403, english="Gem Alpha", average_score=86, popularity=12_000),
            _make_media(anime_id=404, english="Gem Beta", average_score=84, popularity=25_000),
            _make_media(anime_id=405, english="Gem Gamma", average_score=82, popularity=11_000),
            _make_media(anime_id=406, english="Gem Delta", average_score=79, popularity=9_000),
            _make_media(anime_id=407, english="Gem Epsilon", average_score=76, popularity=8_000),
        ]
        recent_ts = (wed_now - timedelta(days=10)).astimezone(timezone.utc).isoformat(timespec="seconds")
        expired_ts = (wed_now - timedelta(days=30)).astimezone(timezone.utc).isoformat(timespec="seconds")
        history = _make_history_data(
            {
                "wed:gem:401": {"recorded_at": recent_ts, "meta": {"slot": "wed", "anime_id": 401}},
                "wed:gem:402": {"recorded_at": expired_ts, "meta": {"slot": "wed", "anime_id": 402}},
            }
        )

        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            side_effect=[
                {"data": {"Page": {"media": popular_raw}}},
                {"data": {"Page": {"media": high_score_raw}}},
            ],
        ) as post_mock:
            payload = fetch_data.fetch_slot_data("wed", history_data=history, now=wed_now)

        self.assertEqual(post_mock.call_count, 2)
        self.assertEqual(post_mock.call_args_list[1].kwargs["json_body"]["variables"]["minScore"], 74)
        self.assertEqual(payload["slot"], "wed")
        self.assertEqual(payload["board_title"], "5 Underrated Airing Gems")
        selected_ids = [a["id"] for a in payload["anime"]]
        # 301 & 310 excluded (top-10 popular), 400 excluded (score=74), 401 and 402 remain eligible.
        self.assertEqual(selected_ids, [401, 402, 403, 404, 405])
        self.assertEqual(
            payload["history_keys_to_record"],
            ["wed:gem:401", "wed:gem:402", "wed:gem:403", "wed:gem:404", "wed:gem:405"],
        )
        self.assertFalse(payload["history_permanent"])

    def test_thursday_airing_schedules_formats_countdown_and_falls_back_24h_to_48h(self) -> None:
        thu_now = datetime(2026, 12, 31, 19, 0, tzinfo=TORONTO_TZ)
        now_ts = int(thu_now.astimezone(timezone.utc).timestamp())

        def _sched(sid: int, anime_id: int, ep: int, hours: int, **media_kw) -> dict:
            return {
                "id": sid,
                "airingAt": now_ts + hours * 3600,
                "timeUntilAiring": hours * 3600,
                "episode": ep,
                "media": _make_media(anime_id=anime_id, **media_kw),
            }

        # 24h response has ONLY 3 valid non-adult unique anime (+ 1 NSFW + 1 duplicate show) -> triggers 48h fallback!
        resp_24h = {
            "data": {
                "Page": {
                    "airingSchedules": [
                        _sched(1, 9001, 4, 2, english="Adult Airing", trending=9999, is_adult=True),
                        _sched(2, 9002, 2, 3, english="Hentai Airing", trending=9888, genres=["Hentai"]),
                        _sched(3, 501, 8, 5, english="Solo Leveling S2", trending=1900, average_score=87),
                        _sched(4, 501, 9, 10, english="Solo Leveling S2", trending=1900, average_score=87),  # dup anime
                        _sched(5, 502, 14, 12, english="Frieren S2", trending=1600, average_score=91),
                        _sched(6, 503, 6, 18, english="Medalist", trending=0, average_score=None),  # trending=0 & NR valid!
                    ]
                }
            }
        }
        # 48h fallback returns 6 valid non-adult unique anime
        resp_48h = {
            "data": {
                "Page": {
                    "airingSchedules": [
                        *resp_24h["data"]["Page"]["airingSchedules"],
                        _sched(7, 504, 10, 29, english="DAN DA DAN S2", trending=1400, average_score=86),
                        _sched(8, 505, 7, 36, english="Apothecary S2", trending=1100, average_score=88),
                        _sched(9, 506, 3, 42, english="Zenshu", trending=800, average_score=80),
                    ]
                }
            }
        }

        with mock.patch.object(
            fetch_data.http_utils, "post_json", side_effect=[resp_24h, resp_48h]
        ) as post_mock:
            payload = fetch_data.fetch_slot_data("thu", now=thu_now)

        self.assertEqual(post_mock.call_count, 2)
        first_vars = post_mock.call_args_list[0].kwargs["json_body"]["variables"]
        second_vars = post_mock.call_args_list[1].kwargs["json_body"]["variables"]
        self.assertEqual(first_vars["end"] - first_vars["start"], 86400)
        self.assertEqual(second_vars["end"] - second_vars["start"], 172800)
        self.assertIn("airingSchedules", post_mock.call_args_list[0].kwargs["json_body"]["query"])
        self.assertIn("sort: [TIME]", post_mock.call_args_list[0].kwargs["json_body"]["query"])

        self.assertEqual(payload["slot"], "thu")
        self.assertEqual(payload["slot_meta"]["window_hours"], 48)
        self.assertTrue(payload["slot_meta"]["fallback_48h_used"])
        self.assertEqual(payload["slot_badge"], "THU · NEXT 48H")
        self.assertEqual(payload["board_title"], "Dropping in the Next 48 Hours")
        # Ranked by heat/score: 501 (1900), 502 (1600), 504 (1400), 505 (1100), 506 (800)
        self.assertEqual([a["id"] for a in payload["anime"]], [501, 502, 504, 505, 506])
        self.assertEqual(payload["anime"][0]["episode_label"], "EP 08 · IN 5H")
        self.assertEqual(payload["anime"][0]["badge_label"], "IN 5H")
        self.assertEqual(payload["anime"][0]["badge_tone"], "countdown")
        self.assertEqual(payload["anime"][2]["episode_label"], "EP 10 · IN 29H")

        # When 24h already has >= 5 valid anime, MUST NOT make a 2nd 48h query!
        with mock.patch.object(
            fetch_data.http_utils, "post_json", return_value=resp_48h
        ) as single_mock:
            p24 = fetch_data.fetch_slot_data("thu", now=thu_now)
        single_mock.assert_called_once()
        self.assertEqual(p24["slot_meta"]["window_hours"], 24)
        self.assertFalse(p24["slot_meta"]["fallback_48h_used"])
        self.assertEqual(p24["board_title"], "Dropping in the Next 24 Hours")

    def test_friday_genre_spotlight_and_saturday_studio_year_permanent_dedup_survives_pruning(self) -> None:
        fri_now = datetime(2027, 1, 1, 19, 0, tzinfo=TORONTO_TZ)
        sat_now = datetime(2027, 1, 2, 19, 0, tzinfo=TORONTO_TZ)

        classic_media = [
            _make_media(anime_id=9901, english="Adult Classic", average_score=99, is_adult=True, trending=0),
            _make_media(anime_id=601, english="Steins;Gate", average_score=89, popularity=1_100_000, trending=0, season_year=2011),
            _make_media(anime_id=602, english="PSYCHO-PASS", average_score=83, popularity=620_000, trending=0, season_year=2012),
            _make_media(anime_id=603, english="Parasyte", average_score=82, popularity=740_000, trending=0, season_year=2014),
            _make_media(anime_id=604, english="Made in Abyss", average_score=86, popularity=540_000, trending=0, season_year=2017),
            _make_media(anime_id=605, english="Dr. STONE", average_score=81, popularity=590_000, trending=0, season_year=2019),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "anime-atlas.json"

            # Friday Run 1 -> selects pool[0] ("Sci-Fi · 2010s"), records permanently
            with mock.patch.object(
                fetch_data.http_utils,
                "post_json",
                return_value={"data": {"Page": {"media": classic_media}}},
            ) as post_fri1:
                p_fri1 = fetch_data.fetch_slot_data("fri", history_data=fetch_data.load_history(history_file=hist_file, now=fri_now), now=fri_now)
            self.assertIn("isAdult: false", post_fri1.call_args.kwargs["json_body"]["query"])
            self.assertEqual(p_fri1["slot_meta"]["theme_label"], "Sci-Fi · 2010s")
            self.assertTrue(p_fri1["history_permanent"])
            self.assertEqual(p_fri1["anime"][0]["badge_label"], "SCORE 89")
            self.assertEqual(p_fri1["anime"][0]["badge_tone"], "score")
            fetch_data.save_history_for_payload(p_fri1, history_file=hist_file, now=fri_now)

            # Fast-forward 180 days (well past HISTORY_TTL_DAYS=35) -> permanent Friday key MUST NOT be pruned!
            future_fri = fri_now + timedelta(days=180)
            loaded_future = fetch_data.load_history(history_file=hist_file, now=future_fri)
            self.assertIn(fetch_data.GENRE_SPOTLIGHT_POOL[0]["key"], loaded_future["entries"])
            self.assertTrue(loaded_future["entries"][fetch_data.GENRE_SPOTLIGHT_POOL[0]["key"]]["permanent"])

            with mock.patch.object(
                fetch_data.http_utils,
                "post_json",
                return_value={"data": {"Page": {"media": classic_media}}},
            ):
                p_fri2 = fetch_data.fetch_slot_data("fri", history_data=loaded_future, now=future_fri)
            self.assertEqual(p_fri2["slot_meta"]["theme_label"], "Psychological · All-Time")
            self.assertNotEqual(p_fri2["history_key"], p_fri1["history_key"])

            # Saturday Run 1 -> selects pool[0] (Studio: MAPPA via Studio(id: 569))
            with mock.patch.object(
                fetch_data.http_utils,
                "post_json",
                return_value={"data": {"Studio": {"id": 569, "name": "MAPPA", "media": {"nodes": classic_media}}}},
            ) as post_sat1:
                p_sat1 = fetch_data.fetch_slot_data("sat", history_data=fetch_data.load_history(history_file=hist_file, now=sat_now), now=sat_now)
            self.assertEqual(post_sat1.call_args.kwargs["json_body"]["variables"]["studioId"], 569)
            self.assertEqual(p_sat1["slot_meta"]["theme_kind"], "studio")
            self.assertEqual(p_sat1["board_title"], "MAPPA Classics Top 5")
            self.assertEqual(p_sat1["anime"][0]["badge_label"], "SCORE 89")
            self.assertTrue(p_sat1["history_permanent"])
            fetch_data.save_history_for_payload(p_sat1, history_file=hist_file, now=sat_now)

            # Saturday Run 2 (180 days later) -> selects pool[1] (Year: 2023 via Page.media startDate_greater/lesser)
            future_sat = sat_now + timedelta(days=180)
            loaded_sat = fetch_data.load_history(history_file=hist_file, now=future_sat)
            self.assertIn("sat:studio:mappa", loaded_sat["entries"])
            with mock.patch.object(
                fetch_data.http_utils,
                "post_json",
                return_value={"data": {"Page": {"media": classic_media}}},
            ) as post_sat2:
                p_sat2 = fetch_data.fetch_slot_data("sat", history_data=loaded_sat, now=future_sat)
            sat2_vars = post_sat2.call_args.kwargs["json_body"]["variables"]
            self.assertEqual(p_sat2["slot_meta"]["theme_kind"], "year")
            self.assertEqual(p_sat2["slot_meta"]["year"], 2023)
            self.assertEqual(sat2_vars["startGreater"], 20221231)
            self.assertEqual(sat2_vars["startLesser"], 20240101)
            self.assertEqual(p_sat2["board_title"], "Best Anime of 2023 Top 5")

    def test_friday_genre_spotlight_deduplicates_same_franchise_seasons_like_2027_01_01_gintama(self) -> None:
        """Reproduce 2027-01-01 Sci-Fi · 2010s where 4 Gintama seasons crowded Top 5."""
        fri_now = datetime(2027, 1, 1, 19, 0, tzinfo=TORONTO_TZ)

        def _edge(rel_type: str, node_id: int, media_type: str = "ANIME") -> dict:
            return {"relationType": rel_type, "node": {"id": node_id, "type": media_type}}

        scifi_2010s = [
            _make_media(
                anime_id=20996,
                english="Gintama Season 3",
                romaji="Gintama°",
                average_score=90,
                popularity=255_000,
                trending=0,
                season_year=2015,
                relations=[_edge("PREQUEL", 15417), _edge("SEQUEL", 97889)],
            ),
            _make_media(
                anime_id=9253,
                english="Steins;Gate",
                romaji="Steins;Gate",
                average_score=89,
                popularity=1_100_000,
                trending=0,
                season_year=2011,
                relations=[_edge("ALTERNATIVE", 21624)],
            ),
            _make_media(
                anime_id=9969,
                english="Gintama Season 2",
                romaji="Gintama'",
                average_score=89,
                popularity=220_000,
                trending=0,
                season_year=2011,
                relations=[_edge("SEQUEL", 15417)],
            ),
            _make_media(
                anime_id=15417,
                english="Gintama Season 2 Part 2",
                romaji="Gintama': Enchousen",
                average_score=89,
                popularity=175_000,
                trending=0,
                season_year=2012,
                relations=[_edge("PREQUEL", 9969), _edge("SEQUEL", 20996)],
            ),
            _make_media(
                anime_id=97889,
                english="Gintama Season 4",
                romaji="Gintama.",
                average_score=89,
                popularity=170_000,
                trending=0,
                season_year=2017,
                relations=[_edge("PREQUEL", 20996)],
            ),
            # Distant Gintama season without direct relations (tests title prefix dedup too)
            _make_media(
                anime_id=100784,
                english="Gintama.: Silver Soul Arc - Second Half War",
                romaji="Gintama.: Shirogane no Tamashii-hen - Kouhan-sen",
                average_score=87,
                popularity=130_000,
                trending=0,
                season_year=2018,
            ),
            _make_media(
                anime_id=7311,
                english="The Disappearance of Haruhi Suzumiya",
                romaji="Suzumiya Haruhi no Shoushitsu",
                average_score=86,
                popularity=320_000,
                trending=0,
                season_year=2010,
                media_format="MOVIE",
            ),
            _make_media(
                anime_id=21127,
                english="Steins;Gate 0",
                romaji="Steins;Gate 0",
                average_score=84,
                popularity=450_000,
                trending=0,
                season_year=2018,
                relations=[_edge("PREQUEL", 21624)],
            ),
            _make_media(
                anime_id=97986,
                english="Made in Abyss",
                romaji="Made in Abyss",
                average_score=84,
                popularity=620_000,
                trending=0,
                season_year=2017,
                relations=[_edge("SUMMARY", 101344)],
            ),
            _make_media(
                anime_id=101344,
                english="Made in Abyss: Wandering Twilight",
                romaji="Made in Abyss: Hourou Suru Tasogare",
                average_score=83,
                popularity=110_000,
                trending=0,
                season_year=2019,
                media_format="MOVIE",
                relations=[_edge("PARENT", 97986)],
            ),
            _make_media(
                anime_id=12431,
                english="Space Brothers",
                romaji="Uchuu Kyoudai",
                average_score=83,
                popularity=165_000,
                trending=0,
                season_year=2012,
            ),
        ]

        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            return_value={"data": {"Page": {"media": scifi_2010s}}},
        ) as post_mock:
            payload = fetch_data.fetch_slot_data("fri", history_data=None, now=fri_now)

        body = post_mock.call_args.kwargs["json_body"]
        self.assertEqual(body["variables"]["perPage"], fetch_data.ANILIST_CLASSICS_PER_PAGE)
        self.assertIn("relations {", body["query"])
        self.assertIn("relationType", body["query"])

        self.assertEqual([a["id"] for a in payload["anime"]], [20996, 9253, 7311, 97986, 12431])
        self.assertEqual(payload["anime"][0]["title"], "Gintama Season 3")
        self.assertEqual(payload["slot_meta"]["franchise_dedup_skipped"], 6)
        self.assertEqual(payload["summary"]["total_valid_fetched"], 11)
        for item in payload["anime"]:
            self.assertNotIn("related_anime_ids", item)

    def test_saturday_classics_franchise_dedup_ignores_non_franchise_relations_preserves_x_titles_and_backfills_narrow_pools(
        self,
    ) -> None:
        sat_now = datetime(2027, 1, 2, 19, 0, tzinfo=TORONTO_TZ)

        def _edge(rel_type: str, node_id: int, media_type: str = "ANIME") -> dict:
            return {"relationType": rel_type, "node": {"id": node_id, "type": media_type}}

        studio_pool = [
            _make_media(
                anime_id=142329,
                english="Demon Slayer: Kimetsu no Yaiba Entertainment District Arc",
                romaji="Kimetsu no Yaiba: Yuukaku-hen",
                average_score=87,
                popularity=550_000,
                trending=0,
                season_year=2021,
                relations=[_edge("PREQUEL", 101922)],
            ),
            _make_media(
                anime_id=101922,
                english="Demon Slayer: Kimetsu no Yaiba",
                romaji="Kimetsu no Yaiba",
                average_score=84,
                popularity=980_000,
                trending=0,
                season_year=2019,
                relations=[_edge("SEQUEL", 142329)],
            ),
            _make_media(
                anime_id=11741,
                english="Fate/Zero Season 2",
                romaji="Fate/Zero 2nd Season",
                average_score=85,
                popularity=480_000,
                trending=0,
                season_year=2012,
                relations=[_edge("PREQUEL", 10087)],
            ),
            _make_media(
                anime_id=20791,
                english="Fate/stay night [Unlimited Blade Works]",
                romaji="Fate/stay night: Unlimited Blade Works",
                average_score=84,
                popularity=520_000,
                trending=0,
                season_year=2014,
            ),
            _make_media(
                anime_id=4282,
                english="The Garden of Sinners: Paradox Spiral",
                romaji="Kara no Kyoukai: Mujun Rasen",
                average_score=84,
                popularity=160_000,
                trending=0,
                season_year=2008,
                media_format="MOVIE",
            ),
            _make_media(
                anime_id=5205,
                english="The Garden of Sinners: Murder Speculation Part B",
                romaji="Kara no Kyoukai: Satsujin Kousatsu (Kou)",
                average_score=83,
                popularity=140_000,
                trending=0,
                season_year=2009,
                media_format="MOVIE",
            ),
            # Unrelated shows sharing ONLY CHARACTER/OTHER/MANGA relations and containing " x " in titles
            _make_media(
                anime_id=11061,
                english="Hunter x Hunter (2011)",
                romaji="HUNTER×HUNTER (2011)",
                average_score=82,
                popularity=900_000,
                trending=0,
                season_year=2011,
                relations=[
                    _edge("CHARACTER", 140960),
                    _edge("OTHER", 88888),
                    _edge("ADAPTATION", 30026, media_type="MANGA"),
                ],
            ),
            _make_media(
                anime_id=140960,
                english="SPY x FAMILY",
                romaji="SPY×FAMILY",
                average_score=81,
                popularity=700_000,
                trending=0,
                season_year=2022,
                relations=[
                    _edge("CHARACTER", 11061),
                    _edge("OTHER", 88888),
                    _edge("ADAPTATION", 30026, media_type="MANGA"),
                ],
            ),
            _make_media(
                anime_id=99991,
                english="Hunter: Dark Tale",
                romaji="Hunter: Dark Tale",
                average_score=80,
                popularity=100_000,
                trending=0,
                season_year=2020,
            ),
        ]

        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            return_value={"data": {"Studio": {"id": 569, "name": "MAPPA", "media": {"nodes": studio_pool}}}},
        ) as post_mock:
            sat_payload = fetch_data.fetch_slot_data("sat", history_data=None, now=sat_now)

        self.assertEqual(
            post_mock.call_args.kwargs["json_body"]["variables"]["perPage"],
            fetch_data.ANILIST_CLASSICS_PER_PAGE,
        )
        # Expect 5 distinct franchises: Demon Slayer, Fate, Garden of Sinners, Hunter x Hunter, SPY x FAMILY
        self.assertEqual([a["id"] for a in sat_payload["anime"]], [142329, 11741, 4282, 11061, 140960])
        self.assertEqual(sat_payload["slot_meta"]["franchise_dedup_skipped"], 3)
        # Confirm "Hunter x Hunter" was NOT truncated to stem "hunter" and merged with "Hunter: Dark Tale"
        hxh_keys = fetch_data._franchise_title_keys({"title_english": "Hunter x Hunter (2011)"})
        self.assertIn("stem:hunterxhunter", hxh_keys)
        self.assertNotIn("stem:hunter", hxh_keys)
        for item in sat_payload["anime"]:
            self.assertNotIn("related_anime_ids", item)

        # Narrow pool with only 3 distinct franchises across 6 items must backfill in rank order to keep 5
        narrow_pool = [
            _make_media(anime_id=1, english="Gintama Season 3", average_score=90, popularity=200_000, trending=0),
            _make_media(anime_id=2, english="Gintama Season 2", average_score=89, popularity=190_000, trending=0),
            _make_media(anime_id=3, english="Gintama Season 4", average_score=88, popularity=180_000, trending=0),
            _make_media(anime_id=4, english="Steins;Gate", average_score=87, popularity=500_000, trending=0),
            _make_media(anime_id=5, english="Steins;Gate 0", average_score=85, popularity=300_000, trending=0),
            _make_media(anime_id=6, english="Space Brothers", average_score=84, popularity=150_000, trending=0),
        ]
        narrow_payload = fetch_data.build_saturday_payload(narrow_pool, now=sat_now)
        self.assertEqual(len(narrow_payload["anime"]), 5)
        self.assertEqual([a["id"] for a in narrow_payload["anime"]], [1, 4, 6, 2, 3])
        self.assertEqual(narrow_payload["slot_meta"]["franchise_dedup_skipped"], 1)

        # Franchise-dense studio hitting AniList's 25-node page cap with < 5 unique IPs fetches page 2 on demand
        page1_dense = [
            _make_media(anime_id=1000 + i, english=f"Demon Slayer: Arc {i}", average_score=86, trending=0)
            for i in range(1, 10)
        ] + [
            _make_media(anime_id=2000 + i, english=f"Fate/stay night: Part {i}", average_score=85, trending=0)
            for i in range(1, 10)
        ] + [
            _make_media(anime_id=3000 + i, english=f"Garden of Sinners: Chapter {i}", average_score=84, trending=0)
            for i in range(1, 7)
        ] + [
            _make_media(anime_id=4001, english="Witch on the Holy Night", average_score=78, trending=0),
        ]
        self.assertEqual(len(page1_dense), 25)
        page2_extra = [
            _make_media(anime_id=5001, english="Gakuen Utopia Manabi Straight!", average_score=71, trending=0),
        ]
        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            side_effect=[
                {"data": {"Studio": {"id": 569, "name": "MAPPA", "media": {"nodes": page1_dense}}}},
                {"data": {"Studio": {"id": 569, "name": "MAPPA", "media": {"nodes": page2_extra}}}},
            ],
        ) as page2_mock:
            paged_payload = fetch_data.fetch_slot_data("sat", history_data=None, now=sat_now)
        self.assertEqual(page2_mock.call_count, 2)
        self.assertEqual(page2_mock.call_args_list[1].kwargs["json_body"]["variables"]["page"], 2)
        self.assertEqual([a["id"] for a in paged_payload["anime"]], [1001, 2001, 3001, 4001, 5001])

    def test_sunday_biggest_movers_top25_diff_and_week1_weekly_launch_fallback(self) -> None:
        sun_now = datetime(2027, 1, 3, 19, 0, tzinfo=TORONTO_TZ)
        # Build 25 currently-airing anime ranked 1..25 by trending
        top25_raw = [
            _make_media(
                anime_id=700 + rank,
                english=f"Airing Show #{rank}",
                trending=3000 - rank * 80,
                popularity=300_000 - rank * 5000,
                average_score=75 + (rank % 15),
            )
            for rank in range(1, 26)
        ]

        # Week 1: NO 7-day history (or only a 24h snapshot) -> graceful WEEKLY LAUNCH fallback!
        only_24h = _make_history_data(
            {
                "snapshot:sun:2027-01-02": {
                    "recorded_at": "2027-01-02T23:55:00+00:00",
                    "meta": {"slot": "sun", "ranks": {str(700 + r): r for r in range(1, 26)}},
                }
            }
        )
        launch_payload = fetch_data.build_sunday_payload(top25_raw, history_data=only_24h, now=sun_now)
        self.assertEqual(launch_payload["slot"], "sun")
        self.assertTrue(launch_payload["is_weekly_launch"])
        self.assertEqual(launch_payload["slot_badge"], "SUN · WEEKLY LAUNCH")
        self.assertEqual(launch_payload["hero_badge_label"], "WEEKLY LAUNCH")
        self.assertEqual([a["id"] for a in launch_payload["anime"]], [701, 702, 703, 704, 705])
        self.assertEqual(len(launch_payload["snapshot_ranks"]), 25)

        # Week 2: 7-day-old snapshot exists -> picks Top 5 biggest climbers across the Top 25!
        prev_ranks = {str(700 + r): r for r in range(1, 26)}
        # Inject massive weekly climbs:
        prev_ranks["704"] = 18  # #18 -> #4 => ▲ +14
        prev_ranks["708"] = 20  # #20 -> #8 => ▲ +12
        prev_ranks["702"] = 11  # #11 -> #2 => ▲ +9
        prev_ranks["710"] = 17  # #17 -> #10 => ▲ +7
        prev_ranks["706"] = 12  # #12 -> #6 => ▲ +6
        prev_ranks["701"] = 4   # #4 -> #1 => ▲ +3 (6th biggest climber -> left out of Top 5)
        hist_7d = _make_history_data(
            {
                "snapshot:sun:2026-12-27": {
                    "recorded_at": "2026-12-27T23:55:00+00:00",
                    "meta": {"slot": "sun", "market_date": "2026-12-27", "ranks": prev_ranks},
                }
            }
        )
        movers_payload = fetch_data.build_sunday_payload(top25_raw, history_data=hist_7d, now=sun_now)
        self.assertFalse(movers_payload["is_weekly_launch"])
        self.assertEqual(movers_payload["previous_snapshot_date"], "2026-12-27")
        self.assertEqual([a["id"] for a in movers_payload["anime"]], [704, 708, 702, 710, 706])
        self.assertEqual(
            [a["badge_label"] for a in movers_payload["anime"]],
            ["▲ +14", "▲ +12", "▲ +9", "▲ +7", "▲ +6"],
        )
        self.assertEqual(movers_payload["anime"][0]["chart_rank"], 4)
        self.assertIn("NOW #04", movers_payload["anime"][0]["episode_label"])

    def test_quality_gate_fails_closed_for_underfilled_missing_title_trending_or_cover(self) -> None:
        now = datetime(2026, 12, 28, 19, 0, tzinfo=TORONTO_TZ)

        # 4 valid + 2 NSFW = only 4 valid -> MUST fail closed
        only_four = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="NSFW", trending=999, is_adult=True),
            _make_media(anime_id=6, english="Hentai", trending=888, genres=["Hentai"]),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_monday_payload(only_four, now=now)

        # Missing title -> fail closed
        missing_title = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="", romaji="", trending=100),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_monday_payload(missing_title, now=now)

        # Zero trending on Monday -> fail closed
        zero_trending = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="E", trending=0),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_monday_payload(zero_trending, now=now)

        # Missing cover image -> fail closed
        missing_cover = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="E", trending=100, cover_large=""),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_monday_payload(missing_cover, now=now)

        # Direct quality gate rejects bad cover URL even when len == 5
        valid_five = fetch_data.build_monday_payload(
            _sample_graphql_response()["data"]["Page"]["media"], now=now
        )["anime"]
        corrupted = [dict(x) for x in valid_five]
        corrupted[2]["cover_image_url"] = "ftp://invalid.example/cover.jpg"
        with self.assertRaisesRegex(RuntimeError, "cover image invalid"):
            fetch_data.validate_quality_gate(corrupted, slot="mon")

    def test_shared_history_store_end_to_end_on_real_bare_repo_weekly_wed_fri_sat(self) -> None:
        """End-to-end offline HistoryStore test across weeks on a real local bare git repo."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "origin.git"
            bare.mkdir()
            subprocess.run(["git", "init", "--bare"], cwd=str(bare), check=True, capture_output=True)

            store = history_store.HistoryStore(
                "anime-atlas",
                branch="upload-state",
                ttl_days=fetch_data.HISTORY_TTL_DAYS,
                remote_url=str(bare),
            )
            mon_w1 = datetime(2026, 12, 21, 19, 0, tzinfo=TORONTO_TZ)
            mon_w2 = datetime(2026, 12, 28, 19, 0, tzinfo=TORONTO_TZ)
            fri_w1 = datetime(2026, 12, 25, 19, 0, tzinfo=TORONTO_TZ)
            fri_later = datetime(2027, 4, 2, 19, 0, tzinfo=TORONTO_TZ)  # > 90 days later

            w1_media = [
                _make_media(anime_id=103, english="DAN DA DAN", trending=2000),
                _make_media(anime_id=102, english="Frieren S2", trending=1800),
                _make_media(anime_id=101, english="Solo Leveling S2", trending=1500),
                _make_media(anime_id=106, english="ONE PIECE", trending=1200),
                _make_media(anime_id=105, english="Apothecary S2", trending=900),
            ]
            w2_media = [
                _make_media(anime_id=101, english="Solo Leveling S2", trending=2100),  # #3 -> #1 (▲ +2)
                _make_media(anime_id=102, english="Frieren S2", trending=1700),        # #2 -> #2 (—)
                _make_media(anime_id=103, english="DAN DA DAN", trending=1400),        # #1 -> #3 (▼ -2)
                _make_media(anime_id=104, english="SAKAMOTO DAYS", trending=1100),     # NEW
                _make_media(anime_id=105, english="Apothecary S2", trending=950),      # #5 -> #5 (—)
            ]

            # Monday Week 1 -> all NEW, saved to snapshot:mon:2026-12-21
            h1 = fetch_data.load_history(store=store, now=mon_w1)
            p1 = fetch_data.build_monday_payload(w1_media, history_data=h1, now=mon_w1)
            self.assertEqual([a["delta_label"] for a in p1["anime"]], ["NEW"] * 5)
            publish_fixture(fetch_data, p1, store, mon_w1)

            # Friday Week 1 -> permanent genre key saved
            h_fri = fetch_data.load_history(store=store, now=fri_w1)
            p_fri = fetch_data.build_friday_payload(
                fetch_data._demo_classics_media("fri"), history_data=h_fri, now=fri_w1, source_mode="demo"
            )
            publish_fixture(fetch_data, p_fri, store, fri_w1)

            # Monday Week 2 (exact 7 days later) -> diffs against 2026-12-21
            h2 = fetch_data.load_history(store=store, now=mon_w2)
            p2 = fetch_data.build_monday_payload(w2_media, history_data=h2, now=mon_w2)
            self.assertEqual(p2["previous_snapshot_date"], "2026-12-21")
            self.assertEqual(
                [a["delta_label"] for a in p2["anime"]],
                ["▲ +2", "—", "▼ -2", "NEW", "—"],
            )
            publish_fixture(fetch_data, p2, store, mon_w2)

            # 3+ months later: old Monday snapshots pruned by TTL, permanent Friday key RETAINED!
            h_later = fetch_data.load_history(store=store, now=fri_later)
            self.assertNotIn("snapshot:mon:2026-12-21", h_later["entries"])
            self.assertIn(p_fri["history_key"], h_later["entries"])
            next_theme = fetch_data.select_next_genre_spotlight(h_later)
            self.assertNotEqual(next_theme["key"], p_fri["history_key"])

    def test_fetch_data_cli_demo_supports_all_7_slots_offline_without_network_or_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for slot in fetch_data.VALID_SLOTS:
                out_file = root / f"{slot}.json"
                with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                    with mock.patch.object(fetch_data.history_store, "HistoryStore") as store_cls:
                        rc = fetch_data.main(
                            ["--demo", "--slot", slot, "--date", "2026-12-30", "--output", str(out_file)]
                        )
                self.assertEqual(rc, 0)
                post_mock.assert_not_called()
                store_cls.assert_not_called()
                saved = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["channel"], "anime-atlas")
                self.assertEqual(saved["slot"], slot)
                self.assertEqual(saved["source_mode"], "demo")
                self.assertEqual(len(saved["anime"]), 5)
                self.assertEqual(saved["quality_gate"]["status"], "pass")


class RenderMetadataAndWorkflowTests(unittest.TestCase):
    def _demo_payload(self, slot: str = "mon") -> dict:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        return fetch_data.demo_slot_payload(slot, now=now)

    def test_wednesday_fan_metric_visible_only_once_in_compact_and_poster(self):
        import asyncio
        from playwright.async_api import async_playwright
        async def check():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(executable_path=generate_short.chrome_path())
                try:
                    for style in ("poster", "compact"):
                        model = generate_short.view_model(self._demo_payload("wed"), prefetch_covers=False, style_override=style)
                        self.assertEqual(model["stat2_label"],"FANS TRACKING")
                        page = await generate_short._open(browser,model)
                        text = await page.locator(".scene").first.text_content()
                        self.assertEqual(text.count("FANS TRACKING"),1)
                        await page.close()
                finally:
                    await browser.close()
        asyncio.run(check())

    def test_audio_fallback_warns_to_stderr_when_anime_atlas_bgm_missing_and_prefers_it_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "anime_atlas_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "anime_atlas_16s.mp3"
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

    def test_prepare_cover_file_handles_inline_http_and_corrupt_bytes(self) -> None:
        inline = "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.assertEqual(generate_short.prepare_cover_file(inline, root, allow_demo=True).read_bytes(), b"<svg></svg>")

        img_buf = io.BytesIO()
        Image.new("RGB", (1280, 1920), color=(110, 60, 220)).save(img_buf, format="PNG")
        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap",
                               return_value=generate_short.cover_fetch.decode_bitmap(img_buf.getvalue())) as fetch:
            path = generate_short.prepare_cover_file("https://s4.anilist.co/cover.png", root)
            fetch.assert_called_once_with("https://s4.anilist.co/cover.png", "anime", timeout=20.0, max_attempts=3)
        with Image.open(path) as cover:
            self.assertEqual(cover.format, "JPEG")
            self.assertLessEqual(cover.width, generate_short.COVER_MAX_SIZE[0])

        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap",
                               side_effect=generate_short.cover_fetch.CoverError("Invalid cover image")):
            with self.assertRaisesRegex(RuntimeError, "Invalid cover image"):
                generate_short.prepare_cover_file("https://s4.anilist.co/broken.jpg", root)

        local = root / "fixture.svg"
        local.write_bytes(b"<svg></svg>")
        self.assertEqual(generate_short.prepare_cover_file(local.as_uri(), root, allow_demo=True).read_bytes(), b"<svg></svg>")
        with self.assertRaises(ValueError):
            fetch_data.validate_cover_url(inline)
        with mock.patch.object(generate_short.cover_fetch, "fetch_cover_bitmap",
                               wraps=generate_short.cover_fetch.fetch_cover_bitmap) as real:
            for not_live in (inline, local.as_uri(), str(local), "https://not-anilist.example.test/cover.jpg"):
                with self.subTest(url=not_live), self.assertRaises(ValueError):
                    generate_short.prepare_cover_file(not_live, root)
            self.assertEqual(real.call_count, 4)

    def test_render_cards_passes_font_cover_and_layout_safe_area_for_all_7_slots_and_sun_launch(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for slot in fetch_data.VALID_SLOTS:
                payload = fetch_data.demo_slot_payload(slot, now=now)
                model = generate_short.view_model(payload, prefetch_covers=True, cover_dir=root / "covers")
                self.assertNotIn("data:image/", json.dumps(model))
                self.assertTrue(all(item["cover_src"].startswith("file:") for item in model["anime"]))
                cards = generate_short.render(payload, root / slot)
                generate_short.validate_cards(cards)
                self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

            # Also render Sunday WEEKLY LAUNCH variant
            launch_payload = fetch_data.build_sunday_payload(
                fetch_data.demo_raw_media(), history_data=None, now=now, source_mode="demo"
            )
            launch_cards = generate_short.render(launch_payload, root / "sun_launch")
            generate_short.validate_cards(launch_cards)

    def test_render_rejects_underfilled_or_adult_payload(self) -> None:
        broken = self._demo_payload("mon")
        broken["anime"] = broken["anime"][:4]
        with self.assertRaisesRegex(ValueError, "at least 5"):
            generate_short.view_model(broken)

        adult_payload = self._demo_payload("mon")
        adult_payload["anime"][0]["is_adult"] = True
        with self.assertRaisesRegex(ValueError, "adult"):
            generate_short.view_model(adult_payload)

        hentai_payload = self._demo_payload("fri")
        hentai_payload["anime"][1]["genres"] = ["Drama", "Hentai"]
        with self.assertRaisesRegex(ValueError, "NSFW"):
            generate_short.view_model(hentai_payload)

    def test_all_english_title_description_roundtrips_for_all_7_slots_and_truncates_safely(self) -> None:
        for slot in fetch_data.VALID_SLOTS:
            payload = self._demo_payload(slot)
            title, desc, content = generate_short.build_title_description(payload)
            self.assertLessEqual(len(title), 100, f"slot={slot}: {title}")
            self.assertIn("#Shorts", title)
            self.assertIn(payload["board_title"], desc)
            self.assertIn("Anime Lore Atlas Studio", desc)
            self.assertIsNone(CJK_RE.search(title), f"Title must be all-English: {title}")
            self.assertIsNone(CJK_RE.search(desc), f"Description must be all-English: {desc}")

            with tempfile.TemporaryDirectory() as tmp:
                meta = Path(tmp) / "title_description.txt"
                meta.write_text(content, encoding="utf-8")
                parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
            self.assertEqual(parsed_title, title)
            self.assertIn("#Shorts", parsed_desc)
            self.assertFalse(any(c in title + desc + parsed_title + parsed_desc for c in "<>"), slot)
            self.assertLessEqual(len(parsed_desc.encode("utf-8")), 5000)

        # Thursday description includes EP XX · IN XH
        thu_payload = self._demo_payload("thu")
        _t, thu_desc, _c = generate_short.build_title_description(thu_payload)
        self.assertIn("EP 08 · IN 5H", thu_desc)

        # Overlong lead anime title must truncate safely within 100 chars while keeping #Shorts
        long_payload = self._demo_payload("mon")
        long_payload["anime"][0]["short_title"] = (
            "That Time I Got Reincarnated Into Another World With An Absurdly Long Seasonal Light Novel Title Part 4"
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

    def test_youtube_upload_cli_contract_for_anime_atlas_channel(self) -> None:
        payload = self._demo_payload("mon")
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / "Anime Lore Atlas 2026-12-30.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_ANIME_ATLAS_12345"}]
            }
            captured_upload_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_upload_kwargs.update(kwargs)
                return "vid-anime-777"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_ANIME_ATLAS_12345"},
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
                                            "anime-atlas",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Anime Lore Atlas *.mp4",
                                            "--category-id",
                                            "1",
                                            "--tags",
                                            "Shorts,Anime,Trending Anime,AniList",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "anime-atlas")
            self.assertEqual(captured_upload_kwargs["category_id"], "1")
            self.assertEqual(captured_upload_kwargs["tags"], ["Shorts", "Anime", "Trending Anime", "AniList"])

    def test_workflows_and_control_plane_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        anime_wf = (wf_dir / "anime-atlas.yml").read_text(encoding="utf-8")
        self.assertIn("environment: anime-atlas", anime_wf)
        self.assertIn("group: anime-atlas-short", anime_wf)
        self.assertIn("demo:", anime_wf)
        self.assertIn("slot:", anime_wf)
        self.assertIn('--slot "$slot_arg"', anime_wf)
        self.assertIn("shared/youtube_upload.py", anime_wf)
        self.assertIn("--channel anime-atlas", anime_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", anime_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "anime-atlas.yml"', publish_all)
        self.assertIn("anime_atlas_demo", publish_all)
        weekday_end = publish_all.index("fi")
        anime_dispatch_pos = publish_all.index('dispatch_workflow "anime-atlas.yml"')
        self.assertGreater(anime_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/anime-atlas/**", validate_wf)
        self.assertIn(".github/workflows/anime-atlas.yml", validate_wf)
        self.assertIn("channels/anime-atlas/tests", validate_wf)


if __name__ == "__main__":
    unittest.main()
