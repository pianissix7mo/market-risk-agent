from __future__ import annotations

from contextlib import redirect_stderr
from datetime import datetime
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
    next_episode: int | None = 8,
    cover_large: str | None = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/bx1.jpg",
    cover_color: str | None = "#7c3aed",
    genres: list[str] | None = None,
    is_adult: object = False,
) -> dict:
    return {
        "id": anime_id,
        "isAdult": is_adult,
        "title": {
            "english": english,
            "romaji": romaji,
        },
        "averageScore": average_score,
        "trending": trending,
        "popularity": popularity,
        "episodes": episodes,
        "nextAiringEpisode": {"episode": next_episode} if next_episode is not None else None,
        "coverImage": {
            "large": cover_large,
            "color": cover_color,
        },
        "genres": genres if genres is not None else ["Action", "Fantasy"],
    }


def _sample_graphql_response() -> dict:
    return {
        "data": {
            "Page": {
                "media": [
                    # NSFW entries that MUST be filtered out despite high trending
                    _make_media(
                        anime_id=9001,
                        english="Adult Flagged Show",
                        trending=9500,
                        is_adult=True,
                        genres=["Drama"],
                    ),
                    _make_media(
                        anime_id=9002,
                        english="Hentai Genre Show",
                        trending=9100,
                        is_adult=False,
                        genres=["Romance", "Hentai"],
                    ),
                    _make_media(
                        anime_id=9003,
                        english="Erotica Genre Show",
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


class AniListFetchAndDeltaTests(unittest.TestCase):
    def test_fetch_trending_media_posts_exact_anilist_graphql_query_and_rejects_errors(self) -> None:
        with mock.patch.object(
            fetch_data.http_utils, "post_json", return_value=_sample_graphql_response()
        ) as post_mock:
            media = fetch_data.fetch_trending_media()

        self.assertEqual(len(media), 9)
        post_mock.assert_called_once()
        self.assertEqual(post_mock.call_args.args[0], "https://graphql.anilist.co")
        body = post_mock.call_args.kwargs["json_body"]
        self.assertEqual(body["variables"], {"page": 1, "perPage": 15})
        query = body["query"]
        for expected_fragment in (
            "type: ANIME",
            "status: RELEASING",
            "sort: [TRENDING_DESC]",
            "isAdult: false",
            "averageScore",
            "trending",
            "popularity",
            "episodes",
            "nextAiringEpisode",
            "coverImage",
            "genres",
        ):
            self.assertIn(expected_fragment, query)

        # GraphQL error payload must fail closed
        with mock.patch.object(
            fetch_data.http_utils,
            "post_json",
            return_value={"data": None, "errors": [{"message": "Rate limited"}]},
        ):
            with self.assertRaisesRegex(RuntimeError, "AniList GraphQL errors.*Rate limited"):
                fetch_data.fetch_trending_media()

    def test_nsfw_filtering_blocks_is_adult_and_adult_genres(self) -> None:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        media = _sample_graphql_response()["data"]["Page"]["media"]
        payload = fetch_data.build_daily_payload(media, history_data=None, now=now)

        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["nsfw_filtered_count"], 3)
        self.assertEqual(payload["summary"]["nsfw_filtered_count"], 3)
        returned_ids = {item["id"] for item in payload["anime"]}
        self.assertTrue(returned_ids.isdisjoint({9001, 9002, 9003}))
        self.assertEqual([item["id"] for item in payload["anime"]], [101, 102, 103, 104, 105])
        # All 6 non-adult anime are recorded in snapshot_ranks, excluding NSFW IDs
        self.assertEqual(set(payload["snapshot_ranks"].keys()), {"101", "102", "103", "104", "105", "106"})

        # String "true" for isAdult must also be filtered out
        nsfw, reason = fetch_data.is_nsfw_media({"isAdult": "true", "genres": ["Action"]})
        self.assertTrue(nsfw)
        self.assertEqual(reason, "is_adult_flag")

    def test_rank_delta_calculation_covers_climb_drop_flat_new_and_ignores_same_day_snapshot(self) -> None:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        media = _sample_graphql_response()["data"]["Page"]["media"]
        history = _make_history_data(
            {
                # Yesterday's snapshot (2026-12-29) MUST be selected
                "2026-12-29": {
                    "recorded_at": "2026-12-29T23:55:00+00:00",
                    "meta": {
                        "market_date": "2026-12-29",
                        "ranks": {
                            "103": 1,  # #1 -> #3 => ▼ -2
                            "102": 2,  # #2 -> #2 => —
                            "101": 4,  # #4 -> #1 => ▲ +3
                            "105": 8,  # #8 -> #5 => ▲ +3 (climb from outside Top 5)
                            # 104 absent => NEW
                        },
                    },
                },
                # Same-day snapshot (2026-12-30) MUST be ignored so re-runs still diff against yesterday
                "2026-12-30": {
                    "recorded_at": "2026-12-30T19:00:00+00:00",
                    "meta": {
                        "market_date": "2026-12-30",
                        "ranks": {"101": 1, "102": 2, "103": 3, "104": 4, "105": 5},
                    },
                },
            }
        )

        payload = fetch_data.build_daily_payload(media, history_data=history, now=now)
        self.assertEqual(payload["market_date"], "2026-12-30")
        self.assertEqual(payload["previous_snapshot_date"], "2026-12-29")
        self.assertTrue(payload["has_previous_snapshot"])

        by_id = {item["id"]: item for item in payload["anime"]}
        # #1 climbed 4 -> 1: ▲ +3
        self.assertEqual(by_id[101]["rank"], 1)
        self.assertEqual(by_id[101]["rank_delta"], 3)
        self.assertEqual(by_id[101]["delta_label"], "▲ +3")
        self.assertEqual(by_id[101]["delta_direction"], "up")
        self.assertEqual(by_id[101]["episode_label"], "EP 07")

        # #2 stayed 2 -> 2: — (and fell back to romaji title)
        self.assertEqual(by_id[102]["title"], "Sousou no Frieren 2nd Season")
        self.assertEqual(by_id[102]["rank_delta"], 0)
        self.assertEqual(by_id[102]["delta_label"], "—")
        self.assertEqual(by_id[102]["delta_direction"], "flat")
        self.assertEqual(by_id[102]["episode_label"], "EP 14")

        # #3 dropped 1 -> 3: ▼ -2 (and premiere episode 1 -> EP 01)
        self.assertEqual(by_id[103]["rank_delta"], -2)
        self.assertEqual(by_id[103]["delta_label"], "▼ -2")
        self.assertEqual(by_id[103]["delta_direction"], "down")
        self.assertEqual(by_id[103]["episode_label"], "EP 01")

        # #4 newly entered chart: NEW (and unrated score -> NR, fallback 11 EPS)
        self.assertIsNone(by_id[104]["rank_delta"])
        self.assertEqual(by_id[104]["delta_label"], "NEW")
        self.assertEqual(by_id[104]["delta_direction"], "new")
        self.assertEqual(by_id[104]["score_label"], "NR")
        self.assertEqual(by_id[104]["episode_label"], "11 EPS")

        # #5 climbed from #8 outside Top 5 -> #5: ▲ +3
        self.assertEqual(by_id[105]["rank_delta"], 3)
        self.assertEqual(by_id[105]["delta_label"], "▲ +3")
        self.assertEqual(by_id[105]["delta_direction"], "up")
        self.assertEqual(by_id[105]["episode_label"], "EP 06")

    def test_first_run_without_history_marks_all_top5_new(self) -> None:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        media = _sample_graphql_response()["data"]["Page"]["media"]
        payload = fetch_data.build_daily_payload(media, history_data=None, now=now)

        self.assertIsNone(payload["previous_snapshot_date"])
        self.assertFalse(payload["has_previous_snapshot"])
        self.assertEqual(payload["summary"]["new_entries_count"], 5)
        for item in payload["anime"]:
            self.assertEqual(item["delta_label"], "NEW")
            self.assertEqual(item["delta_direction"], "new")

    def test_quality_gate_fails_closed_for_underfilled_missing_title_trending_or_cover(self) -> None:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)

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
            fetch_data.build_daily_payload(only_four, now=now)

        # 5 items, but 1 missing title -> only 4 valid -> MUST fail closed
        missing_title = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="", romaji="", trending=100),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_daily_payload(missing_title, now=now)

        # 5 items, but 1 has zero trending -> MUST fail closed
        zero_trending = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="E", trending=0),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_daily_payload(zero_trending, now=now)

        # 5 items, but 1 has missing cover image -> MUST fail closed
        missing_cover = [
            _make_media(anime_id=1, english="A", trending=500),
            _make_media(anime_id=2, english="B", trending=400),
            _make_media(anime_id=3, english="C", trending=300),
            _make_media(anime_id=4, english="D", trending=200),
            _make_media(anime_id=5, english="E", trending=100, cover_large=""),
        ]
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed.*Only 4 valid"):
            fetch_data.build_daily_payload(missing_cover, now=now)

        # Direct quality gate rejects corrupted/adult item even when len == 5
        valid_five = fetch_data.build_daily_payload(
            _sample_graphql_response()["data"]["Page"]["media"], now=now
        )["anime"]
        corrupted = [dict(x) for x in valid_five]
        corrupted[2]["cover_image_url"] = "ftp://invalid.example/cover.jpg"
        with self.assertRaisesRegex(RuntimeError, "cover image invalid"):
            fetch_data.validate_quality_gate(corrupted)

    def test_fetch_data_main_integrates_with_shared_history_store_on_real_bare_repo(self) -> None:
        """End-to-end offline HistoryStore test across two consecutive days on a local bare git repo."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "origin.git"
            bare.mkdir()
            subprocess.run(["git", "init", "--bare"], cwd=str(bare), check=True, capture_output=True)

            store = history_store.HistoryStore(
                "anime-atlas",
                branch="upload-state",
                ttl_days=30,
                remote_url=str(bare),
            )
            day1_now = datetime(2026, 12, 29, 19, 0, tzinfo=TORONTO_TZ)
            day2_now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)

            day1_media = [
                _make_media(anime_id=103, english="DAN DA DAN", trending=2000),
                _make_media(anime_id=102, english="Frieren S2", trending=1800),
                _make_media(anime_id=101, english="Solo Leveling S2", trending=1500),
                _make_media(anime_id=106, english="ONE PIECE", trending=1200),
                _make_media(anime_id=105, english="Apothecary S2", trending=900),
            ]
            day2_media = [
                _make_media(anime_id=101, english="Solo Leveling S2", trending=2100),  # #3 -> #1 (▲ +2)
                _make_media(anime_id=102, english="Frieren S2", trending=1700),        # #2 -> #2 (—)
                _make_media(anime_id=103, english="DAN DA DAN", trending=1400),        # #1 -> #3 (▼ -2)
                _make_media(anime_id=104, english="SAKAMOTO DAYS", trending=1100),     # NEW
                _make_media(anime_id=105, english="Apothecary S2", trending=950),      # #5 -> #5 (—)
            ]

            # Day 1: load empty history, build payload (all NEW), save snapshot to history/anime-atlas.json
            h1 = fetch_data.load_history(store=store, now=day1_now)
            p1 = fetch_data.build_daily_payload(day1_media, history_data=h1, now=day1_now)
            self.assertEqual([a["delta_label"] for a in p1["anime"]], ["NEW"] * 5)
            fetch_data.save_history_snapshot(p1, store=store, now=day1_now)

            # Day 2: load persisted history/anime-atlas.json, compute real 24h deltas, save Day 2 snapshot
            h2 = fetch_data.load_history(store=store, now=day2_now)
            p2 = fetch_data.build_daily_payload(day2_media, history_data=h2, now=day2_now)
            self.assertEqual(p2["previous_snapshot_date"], "2026-12-29")
            self.assertEqual(
                [a["delta_label"] for a in p2["anime"]],
                ["▲ +2", "—", "▼ -2", "NEW", "—"],
            )
            saved = fetch_data.save_history_snapshot(p2, store=store, now=day2_now)
            self.assertIn("2026-12-29", saved["entries"])
            self.assertIn("2026-12-30", saved["entries"])

    def test_fetch_data_cli_demo_never_touches_network_or_history_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "latest_data.json"
            with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                with mock.patch.object(fetch_data.history_store, "HistoryStore") as store_cls:
                    rc = fetch_data.main(["--demo", "--output", str(out_file)])
            self.assertEqual(rc, 0)
            post_mock.assert_not_called()
            store_cls.assert_not_called()
            saved = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["channel"], "anime-atlas")
            self.assertEqual(saved["source_mode"], "demo")
            self.assertEqual(len(saved["anime"]), 5)
            self.assertEqual(saved["quality_gate"]["status"], "pass")
            # Demo fixture showcases all four delta directions
            directions = {a["delta_direction"] for a in saved["anime"]}
            self.assertEqual(directions, {"up", "down", "flat", "new"})


class RenderMetadataAndWorkflowTests(unittest.TestCase):
    def _demo_payload(self) -> dict:
        now = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
        raw = fetch_data.demo_raw_media()
        hist = fetch_data.demo_previous_history("2026-12-30")
        return fetch_data.build_daily_payload(raw, history_data=hist, now=now, source_mode="demo")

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

    def test_prepare_cover_data_uri_handles_inline_http_and_corrupt_bytes(self) -> None:
        inline = "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="
        self.assertEqual(generate_short.prepare_cover_data_uri(inline), inline)

        img_buf = io.BytesIO()
        Image.new("RGB", (64, 96), color=(110, 60, 220)).save(img_buf, format="PNG")
        ok_resp = mock.Mock(content=img_buf.getvalue())
        with mock.patch.object(generate_short.http_utils, "get", return_value=ok_resp):
            data_uri = generate_short.prepare_cover_data_uri("https://s4.anilist.co/cover.png")
        self.assertTrue(data_uri.startswith("data:image/jpeg;base64,"))

        bad_resp = mock.Mock(content=b"not-an-image")
        with mock.patch.object(generate_short.http_utils, "get", return_value=bad_resp):
            with self.assertRaisesRegex(RuntimeError, "Invalid cover image"):
                generate_short.prepare_cover_data_uri("https://s4.anilist.co/broken.jpg")

    def test_render_cards_passes_font_cover_and_layout_safe_area_checks(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())
        payload = self._demo_payload()
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(payload, Path(tmp))
            generate_short.validate_cards(cards)
            self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

    def test_render_rejects_underfilled_or_adult_payload(self) -> None:
        broken = self._demo_payload()
        broken["anime"] = broken["anime"][:4]
        with self.assertRaisesRegex(ValueError, "at least 5"):
            generate_short.view_model(broken)

        adult_payload = self._demo_payload()
        adult_payload["anime"][0]["is_adult"] = True
        with self.assertRaisesRegex(ValueError, "adult"):
            generate_short.view_model(adult_payload)

    def test_all_english_title_description_roundtrips_with_youtube_upload_and_truncates_safely(self) -> None:
        payload = self._demo_payload()
        title, desc, content = generate_short.build_title_description(payload)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("Today's Top 5 Trending Anime", title)
        self.assertIn("Anime Lore Atlas Studio", desc)
        self.assertIn("EP 07", desc)
        self.assertIsNone(CJK_RE.search(title), f"Title must be all-English: {title}")
        self.assertIsNone(CJK_RE.search(desc), f"Description must be all-English: {desc}")

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_desc)

        # Overlong lead anime title must truncate safely within 100 chars while keeping #Shorts
        long_payload = self._demo_payload()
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
        payload = self._demo_payload()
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
                                youtube_upload, "save_upload_state", return_value="sha-ok"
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
        # Protected legacy workflows must remain intact
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        anime_wf = (wf_dir / "anime-atlas.yml").read_text(encoding="utf-8")
        self.assertIn("environment: anime-atlas", anime_wf)
        self.assertIn("group: anime-atlas-short", anime_wf)
        self.assertIn("demo:", anime_wf)
        self.assertIn("shared/youtube_upload.py", anime_wf)
        self.assertIn("--channel anime-atlas", anime_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", anime_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "anime-atlas.yml"', publish_all)
        self.assertIn("anime_atlas_demo", publish_all)
        # Ensure anime-atlas.yml dispatch is outside the Mon-Fri weekday block (runs Mon-Sun)
        weekday_end = publish_all.index("fi")
        anime_dispatch_pos = publish_all.index('dispatch_workflow "anime-atlas.yml"')
        self.assertGreater(anime_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/anime-atlas/**", validate_wf)
        self.assertIn(".github/workflows/anime-atlas.yml", validate_wf)
        self.assertIn("channels/anime-atlas/tests", validate_wf)


if __name__ == "__main__":
    unittest.main()
