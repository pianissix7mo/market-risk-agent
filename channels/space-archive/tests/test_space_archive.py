from __future__ import annotations

from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

CHANNEL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import fetch_data
import generate_short
from shared import video_utils, youtube_upload

FIXED_NOW = datetime(2026, 12, 30, 3, 15, 0, tzinfo=timezone.utc)


def _sample_kp_dict_rows() -> list[dict]:
    return [
        {"time_tag": "2026-12-29T18:00:00", "Kp": 3.0, "a_running": 15, "station_count": 8},
        {"time_tag": "2026-12-29T21:00:00", "Kp": 4.67, "a_running": 39, "station_count": 8},
        {"time_tag": "2026-12-30T00:00:00", "Kp": 5.33, "a_running": 56, "station_count": 8},
        {"time_tag": "2026-12-30T03:00:00", "Kp": None, "a_running": None, "station_count": 0},
    ]


def _sample_kp_matrix_rows() -> list[list]:
    return [
        ["time_tag", "Kp", "a_running", "station_count"],
        ["2026-12-29 21:00:00.000", "4.00", "27", "8"],
        ["2026-12-30 00:00:00.000", "6.33", "94", "8"],
        ["2026-12-30 03:00:00.000", "", "", "0"],
    ]


def _sample_solar_wind_matrix_with_trailing_nulls() -> list[list]:
    return [
        ["time_tag", "density", "speed", "temperature"],
        ["2026-12-30 03:08:00.000", "4.8", "531.2", "145000"],
        ["2026-12-30 03:09:00.000", "5.9", "568.7", "172000"],
        ["2026-12-30 03:10:00.000", None, None, None],
        ["2026-12-30 03:11:00.000", "null", "", "null"],
        ["2026-12-30 03:12:00.000", None, None, None],
    ]


def _sample_launches_v230(now: datetime = FIXED_NOW) -> dict:
    return {
        "count": 4,
        "results": [
            # Finished launch in the past must be filtered out
            {
                "id": "old-done-1",
                "name": "Falcon 9 Block 5 | Old Mission",
                "status": {"id": 3, "name": "Launch Successful", "abbrev": "Success"},
                "net": (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
            },
            # Upcoming mission #2 (farther out, listed before #1 to test sorting)
            {
                "id": "mission-2",
                "name": "Long March 12 | SatNet LEO Group 08",
                "status": {"id": 8, "name": "To Be Confirmed", "abbrev": "TBC"},
                "net": (now + timedelta(days=3, hours=6)).isoformat().replace("+00:00", "Z"),
                "image": {"credit": "Unknown"},
            },
            # Nearest upcoming mission #1 (14h 20m away)
            {
                "id": "mission-1",
                "name": "Falcon 9 Block 5 | Starlink Group 15-19",
                "status": {"id": 1, "name": "Go for Launch", "abbrev": "Go"},
                "net": (now + timedelta(hours=14, minutes=20)).isoformat().replace("+00:00", "Z"),
                "image": {"credit": "SpaceX"},
            },
            # Third upcoming mission (should be excluded since top 2 selected)
            {
                "id": "mission-3",
                "name": "H3-30 | IGS Optical 1",
                "status": {"id": 1, "name": "Go for Launch", "abbrev": "Go"},
                "net": (now + timedelta(days=20)).isoformat().replace("+00:00", "Z"),
                "launch_service_provider": {"name": "MHI / JAXA"},
            },
        ],
    }


def _sample_jpl_cad() -> dict:
    return {
        "signature": {"source": "NASA/JPL SBDB Close Approach Data API", "version": "1.5"},
        "count": 3,
        "fields": ["des", "orbit_id", "jd", "cd", "dist", "dist_min", "dist_max", "v_rel", "v_inf", "t_sigma_f", "h"],
        "data": [
            # Intentionally unsorted order to verify sorting by dist ascending
            ["2026 XO9", "4", "2461404.73", "2026-Dec-31 05:39", "0.019273", "0.0190", "0.0195", "10.453", "10.44", "< 00:01", "24.67"],
            ["2026 YA3", "1", "2461404.79", "2026-Dec-30 07:07", "0.00453185", "0.00452", "0.00454", "9.6483", "9.587", "< 00:01", "27.39"],
            ["2017 YL5", "4", "2461404.86", "2026-Dec-30 08:48", "0.00979202", "0.00979", "0.00979", "20.7436", "20.73", "< 00:01", "23.80"],
        ],
    }


class NoaaParsingAndBacktrackTests(unittest.TestCase):
    def test_geomagnetic_storm_mapping_covers_g0_through_g5(self) -> None:
        cases = [
            (0.0, "G0", "G0 平静", 0),
            (2.67, "G0", "G0 平静", 0),
            (4.67, "G0", "G0 平静", 0),
            (5.0, "G1", "G1 弱", 1),
            (5.67, "G1", "G1 弱", 1),
            (6.0, "G2", "G2 中", 2),
            (6.67, "G2", "G2 中", 2),
            (7.0, "G3", "G3 强", 3),
            (8.33, "G4", "G4 严重", 4),
            (9.0, "G5", "G5 极强", 5),
        ]
        for kp_val, expected_level, expected_label, expected_sev in cases:
            result = fetch_data.classify_geomagnetic_storm(kp_val)
            self.assertEqual(result["storm_level"], expected_level, kp_val)
            self.assertEqual(result["storm_label"], expected_label, kp_val)
            self.assertEqual(result["severity"], expected_sev, kp_val)
            self.assertTrue(result["aurora_commentary"], kp_val)
            self.assertTrue(result["aurora_status"], kp_val)

        with self.assertRaises(ValueError):
            fetch_data.classify_geomagnetic_storm(-1.0)

    def test_parse_noaa_kp_supports_dict_and_matrix_and_backtracks_nulls(self) -> None:
        parsed_dict = fetch_data.parse_noaa_kp(_sample_kp_dict_rows())
        self.assertEqual(parsed_dict["kp"], 5.33)
        self.assertEqual(parsed_dict["storm_label"], "G1 弱")
        self.assertEqual(parsed_dict["backtracked_rows"], 1)
        self.assertEqual(len(parsed_dict["recent_kp"]), 3)

        parsed_matrix = fetch_data.parse_noaa_kp(_sample_kp_matrix_rows())
        self.assertEqual(parsed_matrix["kp"], 6.33)
        self.assertEqual(parsed_matrix["storm_label"], "G2 中")
        self.assertEqual(parsed_matrix["backtracked_rows"], 1)

    def test_solar_wind_backtracks_past_multiple_trailing_null_rows(self) -> None:
        parsed = fetch_data.parse_solar_wind_plasma(_sample_solar_wind_matrix_with_trailing_nulls())
        self.assertEqual(parsed["speed_km_s"], 568.7)
        self.assertEqual(parsed["speed_label"], "569 km/s")
        self.assertEqual(parsed["density_p_cm3"], 5.9)
        self.assertEqual(parsed["backtracked_rows"], 3)
        self.assertEqual(parsed["time_tag"], "2026-12-30 03:09:00.000")
        self.assertEqual(parsed["speed_level"], "高速太阳风")

    def test_solar_wind_handles_descending_rtsw_feed_with_null_newest(self) -> None:
        # Mirrors live NOAA rtsw_wind_1m.json where index 0 is the newest timestamp
        rtsw_payload = [
            {"time_tag": "2026-12-30T03:11:00", "proton_speed": None, "proton_density": None},
            {"time_tag": "2026-12-30T03:10:00", "proton_speed": 642.5, "proton_density": 2.4},
            {"time_tag": "2026-12-30T03:09:00", "proton_speed": 510.0, "proton_density": 3.1},
        ]
        parsed = fetch_data.parse_solar_wind_plasma(rtsw_payload)
        self.assertEqual(parsed["speed_km_s"], 642.5)
        self.assertEqual(parsed["backtracked_rows"], 1)
        self.assertEqual(parsed["time_tag"], "2026-12-30T03:10:00")

    def test_solar_wind_rejects_all_null_payload(self) -> None:
        all_null = [
            ["time_tag", "density", "speed", "temperature"],
            ["2026-12-30 03:08:00.000", None, None, None],
            ["2026-12-30 03:09:00.000", None, "", None],
        ]
        with self.assertRaisesRegex(ValueError, "no valid positive speed"):
            fetch_data.parse_solar_wind_plasma(all_null)


class LaunchLibraryAndJplCadTests(unittest.TestCase):
    def test_endpoint_constants_use_ll2_v230_and_never_use_deprecated_or_demo_key(self) -> None:
        source_text = (CHANNEL_DIR / "fetch_data.py").read_text(encoding="utf-8")
        self.assertEqual(
            fetch_data.LAUNCH_LIBRARY_URL,
            "https://ll.thespacedevs.com/2.3.0/launches/upcoming/",
        )
        self.assertEqual(fetch_data.LAUNCH_LIBRARY_PARAMS, {"limit": 5, "mode": "list"})
        self.assertNotIn("/2.0.0/", source_text)
        self.assertNotIn("/2.2.0/", source_text)
        self.assertEqual(fetch_data.JPL_CAD_URL, "https://ssd-api.jpl.nasa.gov/cad.api")
        self.assertEqual(
            fetch_data.JPL_CAD_PARAMS,
            {"date-min": "now", "date-max": "+7", "dist-max": "0.05", "sort": "dist", "limit": 5},
        )
        self.assertNotIn("api.nasa.gov", source_text)
        self.assertNotIn("DEMO_KEY", source_text)

    def test_launch_library_parser_extracts_top_two_agencies_and_countdowns(self) -> None:
        parsed = fetch_data.parse_launch_library(_sample_launches_v230(FIXED_NOW), now=FIXED_NOW)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["count"], 2)

        first = parsed["missions"][0]
        self.assertEqual(first["id"], "mission-1")
        self.assertEqual(first["agency"], "SpaceX")
        self.assertEqual(first["countdown_label"], "T-14h 20m")
        self.assertEqual(first["status_abbrev"], "Go")
        self.assertEqual(first["status_zh"], "确认发射")

        second = parsed["missions"][1]
        self.assertEqual(second["id"], "mission-2")
        self.assertEqual(second["agency"], "CASC 中国航天")
        self.assertEqual(second["countdown_label"], "T-3d 06h")

    def test_countdown_formatting_ranges(self) -> None:
        self.assertEqual(
            fetch_data.format_launch_countdown(FIXED_NOW + timedelta(minutes=35), FIXED_NOW)[0],
            "T-35m",
        )
        self.assertEqual(
            fetch_data.format_launch_countdown(FIXED_NOW + timedelta(hours=14, minutes=20), FIXED_NOW)[0],
            "T-14h 20m",
        )
        self.assertEqual(
            fetch_data.format_launch_countdown(FIXED_NOW + timedelta(days=4, hours=7), FIXED_NOW)[0],
            "T-4d 07h",
        )
        self.assertEqual(
            fetch_data.format_launch_countdown(FIXED_NOW + timedelta(days=20), FIXED_NOW)[0],
            "01月19日",
        )

    def test_fetch_upcoming_launches_sends_polite_custom_user_agent(self) -> None:
        calls: list[dict] = []

        def fake_fetcher(url, **kwargs):
            calls.append({"url": url, **kwargs})
            return _sample_launches_v230(FIXED_NOW)

        result = fetch_data.fetch_upcoming_launches(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(result["primary"]["agency"], "SpaceX")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://ll.thespacedevs.com/2.3.0/launches/upcoming/")
        self.assertEqual(calls[0]["params"], {"limit": 5, "mode": "list"})
        self.assertIn("SpaceArchiveRadar", calls[0]["user_agent"])

    def test_au_to_ld_conversion_and_jpl_cad_parsing(self) -> None:
        self.assertAlmostEqual(fetch_data.au_to_ld(1.0), 389.17, places=4)
        self.assertAlmostEqual(fetch_data.au_to_ld(0.00453185), 1.76366, places=4)
        with self.assertRaises(ValueError):
            fetch_data.au_to_ld(0.0)

        parsed = fetch_data.parse_jpl_cad(_sample_jpl_cad())
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["count"], 3)
        closest = parsed["closest"]
        self.assertEqual(closest["designation"], "2026 YA3")
        self.assertEqual(closest["distance_ld"], 1.76)
        self.assertEqual(closest["distance_ld_label"], "1.76 LD")
        self.assertEqual(closest["velocity_km_s"], 9.65)
        self.assertEqual(closest["velocity_label"], "9.65 km/s")
        self.assertEqual(closest["proximity_tag"], "超近距飞掠")
        # Verify sorted ascending by distance
        self.assertEqual(
            [item["designation"] for item in parsed["approaches"]],
            ["2026 YA3", "2017 YL5", "2026 XO9"],
        )


class QualityGateAndDegradationTests(unittest.TestCase):
    def test_full_three_module_payload_passes_with_no_errors(self) -> None:
        payload = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
            launches_raw=_sample_launches_v230(FIXED_NOW),
            jpl_cad_raw=_sample_jpl_cad(),
            now=FIXED_NOW,
            source_mode="live",
        )
        self.assertEqual(payload["channel"], "space-archive")
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["valid_modules"], 3)
        self.assertEqual(payload["quality_gate"]["degraded_modules"], [])
        self.assertEqual(payload["errors"], [])

    def test_single_optional_module_failure_degrades_gracefully_and_records_errors(self) -> None:
        # Case A: Launches API fails, NOAA Kp + JPL CAD valid -> 2/3 PASS
        payload_no_launch = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
            launches_error="HTTP 503 Launch Library temporarily down",
            jpl_cad_raw=_sample_jpl_cad(),
            now=FIXED_NOW,
        )
        self.assertEqual(payload_no_launch["quality_gate"]["status"], "pass")
        self.assertEqual(payload_no_launch["quality_gate"]["valid_modules"], 2)
        self.assertFalse(payload_no_launch["launches"]["available"])
        self.assertIn("launches", payload_no_launch["quality_gate"]["degraded_modules"])
        self.assertTrue(any("launches:" in err for err in payload_no_launch["errors"]))

        # Case B: JPL Asteroid API fails, NOAA Kp + Launches valid -> 2/3 PASS
        payload_no_ast = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
            launches_raw=_sample_launches_v230(FIXED_NOW),
            asteroid_error="Timeout contacting ssd-api.jpl.nasa.gov",
            now=FIXED_NOW,
        )
        self.assertEqual(payload_no_ast["quality_gate"]["status"], "pass")
        self.assertEqual(payload_no_ast["quality_gate"]["valid_modules"], 2)
        self.assertFalse(payload_no_ast["asteroid"]["available"])
        self.assertIn("asteroid", payload_no_ast["quality_gate"]["degraded_modules"])
        self.assertTrue(any("asteroid:" in err for err in payload_no_ast["errors"]))

        # Case C: Solar wind fails, NOAA Kp + Launches + JPL valid -> 3/3 PASS with solar_wind degraded
        payload_no_wind = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_error="HTTP 404 plasma-1-day.json",
            launches_raw=_sample_launches_v230(FIXED_NOW),
            jpl_cad_raw=_sample_jpl_cad(),
            now=FIXED_NOW,
        )
        self.assertEqual(payload_no_wind["quality_gate"]["status"], "pass")
        self.assertEqual(payload_no_wind["quality_gate"]["valid_modules"], 3)
        self.assertFalse(payload_no_wind["quality_gate"]["solar_wind_ok"])
        self.assertIsNone(payload_no_wind["solar_weather"]["solar_wind"])
        self.assertTrue(any("noaa_solar_wind:" in err for err in payload_no_wind["errors"]))

    def test_fail_closed_when_mandatory_noaa_kp_fails_even_if_other_two_succeed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "mandatory NOAA Kp"):
            fetch_data.build_daily_payload(
                noaa_kp_error="NOAA SWPC 500 error",
                solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
                launches_raw=_sample_launches_v230(FIXED_NOW),
                jpl_cad_raw=_sample_jpl_cad(),
                now=FIXED_NOW,
            )

    def test_fail_closed_when_fewer_than_two_modules_succeed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "only 1/3 modules valid"):
            fetch_data.build_daily_payload(
                noaa_kp_raw=_sample_kp_dict_rows(),
                solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
                launches_error="LL2 503",
                asteroid_error="JPL CAD 502",
                now=FIXED_NOW,
            )

    def test_collect_live_payload_falls_back_solar_wind_url_when_primary_404s(self) -> None:
        def fake_fetcher(url, **kwargs):
            if url == fetch_data.NOAA_KP_URL:
                return _sample_kp_dict_rows()
            if url == fetch_data.NOAA_SOLAR_WIND_URL:
                raise RuntimeError("HTTP 404 Not Found")
            if url == fetch_data.NOAA_SOLAR_WIND_FALLBACK_URLS[0]:
                return [{"time_tag": "2026-12-30T03:10:00", "proton_speed": 612.3, "proton_density": 3.4}]
            if url == fetch_data.LAUNCH_LIBRARY_URL:
                return _sample_launches_v230(FIXED_NOW)
            if url == fetch_data.JPL_CAD_URL:
                return _sample_jpl_cad()
            raise AssertionError(f"Unexpected URL: {url}")

        payload = fetch_data.collect_live_payload(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["solar_weather"]["solar_wind"]["speed_km_s"], 612.3)
        self.assertEqual(payload["errors"], [])


class RendererMetadataAndContractTests(unittest.TestCase):
    def _demo_payload(self) -> dict:
        fixtures = fetch_data.demo_raw_sources(now=FIXED_NOW)
        return fetch_data.build_daily_payload(**fixtures, now=FIXED_NOW, source_mode="demo")

    def test_audio_fallback_prefers_space_archive_bgm_and_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "space_archive_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "space_archive_16s.mp3"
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

    def test_render_cards_passes_safe_area_checks_for_full_and_degraded_payloads(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        full_payload = self._demo_payload()
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(full_payload, Path(tmp))
            generate_short.validate_cards(cards)
            self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

        # Degraded launches payload must also pass layout() cleanly
        degraded_launch = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_error="404",
            launches_error="503",
            jpl_cad_raw=_sample_jpl_cad(),
            now=FIXED_NOW,
            source_mode="demo",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(degraded_launch, Path(tmp))
            generate_short.validate_cards(cards)

        # Degraded asteroid payload must also pass layout() cleanly
        degraded_ast = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
            launches_raw=_sample_launches_v230(FIXED_NOW),
            asteroid_error="timeout",
            now=FIXED_NOW,
            source_mode="demo",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(degraded_ast, Path(tmp))
            generate_short.validate_cards(cards)

    def test_title_description_roundtrips_with_youtube_upload_and_truncates_safely(self) -> None:
        payload = self._demo_payload()
        title, desc, content = generate_short.build_title_description(payload)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("今日宇宙态势雷达", title)
        self.assertIn("宇宙档案", desc)
        self.assertIn("NOAA SWPC", desc)

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_desc)

        # Overlong agency name still stays <= 100 chars and keeps #Shorts
        long_payload = self._demo_payload()
        long_payload["launches"]["primary"]["agency"] = "Super Ultra Long International Space Launch Agency Consortium Name " * 2
        long_title, _d, long_content = generate_short.build_title_description(long_payload)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    def test_youtube_upload_cli_contract_for_space_archive_channel(self) -> None:
        payload = self._demo_payload()
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / f"Space Archive {payload['market_date']}.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_SPACE_ARCHIVE_999"}]
            }
            captured_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_kwargs.update(kwargs)
                return "vid-space-999"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_SPACE_ARCHIVE_999"},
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
                                            "space-archive",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Space Archive *.mp4",
                                            "--category-id",
                                            "28",
                                            "--tags",
                                            "Shorts,宇宙档案,太阳风暴,极光,火箭发射,小行星",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "space-archive")
            self.assertEqual(captured_kwargs["category_id"], "28")

    def test_workflows_and_control_plane_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        # Protected legacy workflows must remain untouched
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        space_wf = (wf_dir / "space-archive.yml").read_text(encoding="utf-8")
        self.assertIn("environment: space-archive", space_wf)
        self.assertIn("group: space-archive-short", space_wf)
        self.assertIn("demo:", space_wf)
        self.assertIn("shared/youtube_upload.py", space_wf)
        self.assertIn("--channel space-archive", space_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", space_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "space-archive.yml"', publish_all)
        self.assertIn("space_archive_demo", publish_all)
        weekday_end = publish_all.index("fi")
        space_dispatch_pos = publish_all.index('dispatch_workflow "space-archive.yml"')
        self.assertGreater(space_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/space-archive/**", validate_wf)
        self.assertIn(".github/workflows/space-archive.yml", validate_wf)
        self.assertIn("channels/space-archive/tests", validate_wf)


if __name__ == "__main__":
    unittest.main()
