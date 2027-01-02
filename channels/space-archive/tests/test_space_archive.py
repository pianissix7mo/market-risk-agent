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

import subprocess
import requests

import fetch_data
import generate_short
from shared.tests.publication import publish_fixture
from shared import history_store, video_utils, youtube_upload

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


def _sample_xray_flares(now: datetime = FIXED_NOW) -> list[dict]:
    return [
        # Older than 24h: must be excluded from 24h peak even though X2.1 is stronger
        {
            "begin_time": (now - timedelta(hours=36)).isoformat().replace("+00:00", "Z"),
            "max_time": (now - timedelta(hours=35, minutes=40)).isoformat().replace("+00:00", "Z"),
            "max_class": "X2.1",
            "max_xrlong": 2.1e-4,
        },
        # Within 24h: weaker C2.3
        {
            "begin_time": (now - timedelta(hours=14)).isoformat().replace("+00:00", "Z"),
            "max_time": (now - timedelta(hours=13, minutes=45)).isoformat().replace("+00:00", "Z"),
            "max_class": "C2.3",
            "max_xrlong": 2.3e-6,
        },
        # Within 24h: peak M1.6
        {
            "begin_time": (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z"),
            "max_time": (now - timedelta(hours=4, minutes=50)).isoformat().replace("+00:00", "Z"),
            "max_class": "M1.6",
            "max_xrlong": 1.6e-5,
        },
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


def _make_cad_payload(rows: list[list[str]], *, count: int | None = None) -> dict:
    return {
        "signature": {"source": "NASA/JPL SBDB Close Approach Data API", "version": "1.5"},
        "count": len(rows) if count is None else count,
        "fields": ["des", "orbit_id", "jd", "cd", "dist", "dist_min", "dist_max", "v_rel", "v_inf", "t_sigma_f", "h"],
        "data": rows,
    }


def _sample_jpl_cad() -> dict:
    return _make_cad_payload(
        [
            # Intentionally unsorted order to verify sorting by dist ascending
            ["2026 XO9", "4", "2461404.73", "2026-Dec-31 05:39", "0.019273", "0.0190", "0.0195", "10.453", "10.44", "< 00:01", "24.67"],
            ["2026 YA3", "1", "2461404.79", "2026-Dec-30 07:07", "0.00453185", "0.00452", "0.00454", "9.6483", "9.587", "< 00:01", "27.39"],
            ["2017 YL5", "4", "2461404.86", "2026-Dec-30 08:48", "0.00979202", "0.00979", "0.00979", "20.7436", "20.73", "< 00:01", "23.80"],
        ]
    )


def _make_http_error(status_code: int, *, retry_after: str | None = None) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    response.url = fetch_data.LAUNCH_LIBRARY_URL
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return requests.HTTPError(f"HTTP {status_code} Error", response=response)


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
        parsed_dict = fetch_data.parse_noaa_kp(_sample_kp_dict_rows(), now=FIXED_NOW)
        self.assertEqual(parsed_dict["kp"], 5.33)
        self.assertEqual(parsed_dict["storm_label"], "G1 弱")
        self.assertEqual(parsed_dict["backtracked_rows"], 1)
        self.assertEqual(len(parsed_dict["recent_kp"]), 3)

        parsed_matrix = fetch_data.parse_noaa_kp(_sample_kp_matrix_rows(), now=FIXED_NOW)
        self.assertEqual(parsed_matrix["kp"], 6.33)
        self.assertEqual(parsed_matrix["storm_label"], "G2 中")
        self.assertEqual(parsed_matrix["backtracked_rows"], 1)

    def test_kp_stale_rejected_and_peak_is_true_24h(self):
        rows = [{"time_tag": (FIXED_NOW - timedelta(days=10)).isoformat(), "Kp": 9.0}]
        with self.assertRaisesRegex(ValueError, "stale"):
            fetch_data.parse_noaa_kp(rows, now=FIXED_NOW)
        # Eight latest valid observations can span more than a day when rows are absent;
        # exclude both old and future entries regardless of row count.
        rows.extend(_sample_kp_dict_rows())
        rows.append({"time_tag": (FIXED_NOW + timedelta(hours=3)).isoformat(), "Kp": 8.0})
        result = fetch_data.parse_noaa_kp(rows, now=FIXED_NOW)
        self.assertEqual(result["kp"], 5.33)
        self.assertEqual(result["peak_24h_kp"], 5.33)
        self.assertEqual(len(result["recent_kp"]), 3)

    def test_kp_nine_hour_delay_allowed_but_older_rejected(self):
        for age in (7, 9):
            row = {"time_tag": (FIXED_NOW - timedelta(hours=age)).isoformat(), "Kp": 5.0}
            self.assertEqual(fetch_data.parse_noaa_kp([row], now=FIXED_NOW)["kp"], 5.0)
        row = {"time_tag": (FIXED_NOW - timedelta(hours=9, seconds=1)).isoformat(), "Kp": 5.0}
        with self.assertRaisesRegex(ValueError, "stale"):
            fetch_data.parse_noaa_kp([row], now=FIXED_NOW)

    def test_solar_wind_requires_fresh_parseable_observation_time(self):
        def row(offset, speed):
            return {"time_tag": (FIXED_NOW + offset).isoformat(), "speed": speed}
        for bad in (row(-timedelta(hours=6, seconds=1), 900),
                    row(timedelta(minutes=15, seconds=1), 900),
                    {"time_tag": "not-a-timestamp", "speed": 900},
                    {"speed": 900}):
            with self.assertRaisesRegex(ValueError, "fresh"):
                fetch_data.parse_solar_wind_plasma([bad], now=FIXED_NOW)
        for offset in (-timedelta(hours=6), timedelta(minutes=15)):
            self.assertEqual(fetch_data.parse_solar_wind_plasma([row(offset, 456)], now=FIXED_NOW)["speed_km_s"], 456)
        valid = row(-timedelta(minutes=1), 450)
        newest_null = row(timedelta(minutes=1), None)
        future = row(timedelta(hours=2), 999)
        parsed = fetch_data.parse_solar_wind_plasma([future, newest_null, valid], now=FIXED_NOW)
        self.assertEqual(parsed["speed_km_s"], 450)
        self.assertEqual(parsed["backtracked_rows"], 2)

    def test_xray_unparseable_time_never_counts_as_recent_flare(self):
        raw = _sample_xray_flares(FIXED_NOW)
        raw += [{"max_class": "X9.9"}, {"max_class": "X8.9", "max_time": "invalid"}]
        out = fetch_data.parse_noaa_xray_flares(raw, now=FIXED_NOW)
        self.assertEqual(out["peak_class"], "M1.6")
        self.assertEqual(out["flare_count_24h"], 2)
        with self.assertRaisesRegex(ValueError, "timestamp"):
            fetch_data.parse_noaa_xray_flares([{"max_class": "X9.9"}], now=FIXED_NOW)

    def test_solar_wind_backtracks_past_multiple_trailing_null_rows(self) -> None:
        parsed = fetch_data.parse_solar_wind_plasma(_sample_solar_wind_matrix_with_trailing_nulls(), now=FIXED_NOW)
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
        parsed = fetch_data.parse_solar_wind_plasma(rtsw_payload, now=FIXED_NOW)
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
            fetch_data.parse_solar_wind_plasma(all_null, now=FIXED_NOW)

    def test_solar_wind_and_kp_24h_delta_calculations(self) -> None:
        up = fetch_data.compute_solar_wind_delta(592.4, 527.4)
        self.assertEqual(up["delta_24h_km_s"], 65.0)
        self.assertEqual(up["delta_24h_label"], "+65 km/s")
        self.assertEqual(up["delta_24h_badge"], "较昨日 +65 km/s")
        self.assertEqual(up["trend_direction"], "up")

        down = fetch_data.compute_solar_wind_delta(380.2, 422.5)
        self.assertEqual(down["delta_24h_km_s"], -42.3)
        self.assertEqual(down["delta_24h_label"], "-42 km/s")
        self.assertEqual(down["delta_24h_badge"], "较昨日 -42 km/s")
        self.assertEqual(down["trend_direction"], "down")

        flat = fetch_data.compute_solar_wind_delta(401.0, 401.2)
        self.assertEqual(flat["delta_24h_label"], "0 km/s")
        self.assertEqual(flat["delta_24h_badge"], "较昨日 持平")
        self.assertEqual(flat["trend_direction"], "flat")

        missing = fetch_data.compute_solar_wind_delta(450.0, None)
        self.assertIsNone(missing["delta_24h_km_s"])
        self.assertIsNone(missing["delta_24h_label"])

        kp_up = fetch_data.compute_kp_delta(3.67, 2.33)
        self.assertEqual(kp_up["kp_delta_24h"], 1.34)
        self.assertEqual(kp_up["kp_delta_label"], "+1.34")
        self.assertEqual(kp_up["kp_delta_badge"], "较昨日 +1.34")
        self.assertEqual(kp_up["kp_trend_direction"], "up")

        kp_down = fetch_data.compute_kp_delta(1.67, 2.67)
        self.assertEqual(kp_down["kp_delta_24h"], -1.0)
        self.assertEqual(kp_down["kp_delta_label"], "-1.0")
        self.assertEqual(kp_down["kp_trend_direction"], "down")

    def test_parse_noaa_xray_flares_filters_24h_window_and_handles_quiet_sun(self) -> None:
        parsed = fetch_data.parse_noaa_xray_flares(_sample_xray_flares(FIXED_NOW), now=FIXED_NOW)
        self.assertTrue(parsed["available"])
        # X2.1 is 36h old -> must select 24h peak M1.6 (count=2 in 24h)
        self.assertEqual(parsed["peak_class"], "M1.6")
        self.assertEqual(parsed["scale_letter"], "M")
        self.assertEqual(parsed["flare_count_24h"], 2)
        self.assertEqual(parsed["short_label"], "耀斑 M1.6")

        quiet = fetch_data.parse_noaa_xray_flares([], now=FIXED_NOW)
        self.assertTrue(quiet["available"])
        self.assertIsNone(quiet["peak_class"])
        self.assertEqual(quiet["flare_count_24h"], 0)
        self.assertEqual(quiet["short_label"], "X射线平静")


class LaunchLibraryAndJplCadTests(unittest.TestCase):
    def test_endpoint_constants_and_jpl_plus_url_encoding(self) -> None:
        source_text = (CHANNEL_DIR / "fetch_data.py").read_text(encoding="utf-8")
        self.assertEqual(
            fetch_data.LAUNCH_LIBRARY_URL,
            "https://ll.thespacedevs.com/2.3.0/launches/upcoming/",
        )
        self.assertEqual(fetch_data.LAUNCH_LIBRARY_PARAMS, {"limit": 5, "mode": "list"})
        self.assertNotIn("/2.0.0/", source_text)
        self.assertNotIn("/2.2.0/", source_text)
        self.assertEqual(fetch_data.JPL_CAD_URL, "https://ssd-api.jpl.nasa.gov/cad.api")
        self.assertNotIn("?", fetch_data.JPL_CAD_URL)
        self.assertNotIn("+", fetch_data.JPL_CAD_URL)
        self.assertNotIn("?date-min=now&date-max=+", source_text)
        self.assertNotIn("api.nasa.gov", source_text)
        self.assertNotIn("DEMO_KEY", source_text)

        # Verify params dict & PreparedRequest percent-encode '+' strictly as '%2B'
        for days in (2, 7):
            params = fetch_data.build_jpl_cad_params(days=days)
            self.assertEqual(params["date-min"], "now")
            self.assertEqual(params["date-max"], f"+{days}")
            self.assertEqual(params["dist-max"], "0.05")
            self.assertEqual(params["sort"], "dist")

            encoded_url = fetch_data.encode_jpl_cad_url(params)
            self.assertIn(f"date-max=%2B{days}", encoded_url)
            self.assertNotIn(f"date-max=+{days}", encoded_url)

            prepared_url = requests.Request("GET", fetch_data.JPL_CAD_URL, params=params).prepare().url
            self.assertIsNotNone(prepared_url)
            self.assertIn(f"date-max=%2B{days}", prepared_url)
            self.assertNotIn(f"date-max=+{days}", prepared_url)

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

    def test_fetch_upcoming_launches_sends_polite_user_agent_and_optional_ll2_token(self) -> None:
        calls: list[dict] = []

        def fake_fetcher(url, **kwargs):
            calls.append({"url": url, **kwargs})
            return _sample_launches_v230(FIXED_NOW)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LL2_API_TOKEN", None)
            result = fetch_data.fetch_upcoming_launches(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(result["primary"]["agency"], "SpaceX")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://ll.thespacedevs.com/2.3.0/launches/upcoming/")
        self.assertEqual(calls[0]["params"], {"limit": 5, "mode": "list"})
        self.assertIn("SpaceArchiveRadar", calls[0]["user_agent"])
        self.assertNotIn("headers", calls[0])

        # When LL2_API_TOKEN is configured, Authorization: Token <token> must be attached
        calls.clear()
        with mock.patch.dict(os.environ, {"LL2_API_TOKEN": "secret-ll2-token-xyz"}, clear=False):
            fetch_data.fetch_upcoming_launches(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(calls[0]["headers"], {"Authorization": "Token secret-ll2-token-xyz"})

    def test_ll2_429_and_5xx_retry_honors_retry_after_capped_at_15s_and_gracefully_degrades(self) -> None:
        # Case A: 429 with Retry-After: 4 -> retries and succeeds on 2nd attempt
        sleeps: list[float] = []
        attempts = {"count": 0}

        def fake_429_then_ok(url, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _make_http_error(429, retry_after="4")
            return _sample_launches_v230(FIXED_NOW)

        parsed = fetch_data.fetch_upcoming_launches(
            now=FIXED_NOW,
            fetcher=fake_429_then_ok,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(parsed["available"])
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(sleeps, [4.0])

        # Case B: 429 with Retry-After: 120 (> 15s cap) then 503 without Retry-After -> succeeds on 3rd attempt
        sleeps.clear()
        attempts["count"] = 0

        def fake_capped_and_503_then_ok(url, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _make_http_error(429, retry_after="120")
            if attempts["count"] == 2:
                raise _make_http_error(503)
            return _sample_launches_v230(FIXED_NOW)

        parsed_3 = fetch_data.fetch_upcoming_launches(
            now=FIXED_NOW,
            fetcher=fake_capped_and_503_then_ok,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(parsed_3["available"])
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(sleeps, [15.0, 4.0])

        # Case C: Non-retryable 403 must NOT retry
        sleeps.clear()
        attempts["count"] = 0

        def fake_403(url, **kwargs):
            attempts["count"] += 1
            raise _make_http_error(403)

        with self.assertRaises(requests.HTTPError):
            fetch_data.fetch_upcoming_launches(
                now=FIXED_NOW,
                fetcher=fake_403,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(attempts["count"], 1)
        self.assertEqual(sleeps, [])

        # Case D: Persistent 429 exhausts 2 retries (3 attempts total) -> collect_live_payload degrades gracefully
        sleeps.clear()
        ll2_calls = {"count": 0}

        def fake_live_ll2_429(url, **kwargs):
            if url == fetch_data.NOAA_KP_URL:
                return _sample_kp_dict_rows()
            if url == fetch_data.NOAA_SOLAR_WIND_URL:
                return _sample_solar_wind_matrix_with_trailing_nulls()
            if url == fetch_data.NOAA_XRAY_FLARE_URL:
                return _sample_xray_flares(FIXED_NOW)
            if url == fetch_data.LAUNCH_LIBRARY_URL:
                ll2_calls["count"] += 1
                raise _make_http_error(429, retry_after="90")
            if url == fetch_data.JPL_CAD_URL:
                return _sample_jpl_cad()
            raise AssertionError(f"Unexpected URL: {url}")

        payload = fetch_data.collect_live_payload(
            now=FIXED_NOW,
            fetcher=fake_live_ll2_429,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(ll2_calls["count"], 3)
        self.assertEqual(sleeps, [15.0, 15.0])
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["valid_modules"], 2)
        self.assertFalse(payload["launches"]["available"])
        self.assertIn("launches", payload["quality_gate"]["degraded_modules"])
        self.assertTrue(any("launches:" in err and "429" in err for err in payload["errors"]))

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

    def test_jpl_cad_48h_primary_and_7d_tiered_fallback(self) -> None:
        # Case A: 48h non-empty -> uses 48h primary (ignores closer 6-day asteroid), keeps 7d weekly total
        row_today = ["2026 T1", "1", "2461404.8", (FIXED_NOW + timedelta(hours=8)).strftime("%Y-%b-%d %H:%M"), "0.0060", "0.006", "0.006", "11.2", "11.1", "< 00:01", "26.0"]
        row_36h = ["2026 T2", "1", "2461406.0", (FIXED_NOW + timedelta(hours=36)).strftime("%Y-%b-%d %H:%M"), "0.0040", "0.004", "0.004", "13.0", "12.9", "< 00:01", "25.5"]
        row_6d_superclose = ["2026 FAR", "1", "2461410.5", (FIXED_NOW + timedelta(days=6)).strftime("%Y-%b-%d %H:%M"), "0.0012", "0.001", "0.001", "18.5", "18.4", "< 00:01", "24.1"]

        requested_windows: list[str] = []

        def fake_48h_hit(url, *, params=None, **kwargs):
            self.assertEqual(url, fetch_data.JPL_CAD_URL)
            self.assertIsInstance(params, dict)
            requested_windows.append(params["date-max"])
            if params["date-max"] == "+2":
                return _make_cad_payload([row_36h, row_today], count=2)
            if params["date-max"] == "+7":
                return _make_cad_payload([row_6d_superclose, row_36h, row_today], count=9)
            raise AssertionError(f"Unexpected date-max: {params}")

        res_48h = fetch_data.fetch_closest_asteroid(now=FIXED_NOW, fetcher=fake_48h_hit)
        self.assertEqual(requested_windows, ["+2", "+7"])
        self.assertEqual(res_48h["window_days"], 2)
        self.assertFalse(res_48h["fallback_to_7d"])
        # Today (<=24h) asteroid 2026 T1 beats closer 36h 2026 T2 and 6-day 2026 FAR
        self.assertEqual(res_48h["closest"]["designation"], "2026 T1")
        self.assertEqual(res_48h["selection_reason"], "today_24h_closest")
        self.assertEqual(res_48h["weekly_approach_count"], 9)
        self.assertEqual(res_48h["weekly_count_label"], "本周 9 颗近地飞掠")

        # Case B: 48h empty (count="0", no data) -> gracefully widens to +7 fallback
        requested_windows.clear()

        def fake_48h_empty_7d_fallback(url, *, params=None, **kwargs):
            self.assertEqual(url, fetch_data.JPL_CAD_URL)
            requested_windows.append(params["date-max"])
            if params["date-max"] == "+2":
                return {"signature": {"source": "NASA/JPL", "version": "1.5"}, "count": "0"}
            if params["date-max"] == "+7":
                return _make_cad_payload([row_6d_superclose, row_36h], count=6)
            raise AssertionError(f"Unexpected date-max: {params}")

        res_7d = fetch_data.fetch_closest_asteroid(now=FIXED_NOW, fetcher=fake_48h_empty_7d_fallback)
        self.assertEqual(requested_windows, ["+2", "+7"])
        self.assertEqual(res_7d["window_days"], 7)
        self.assertTrue(res_7d["fallback_to_7d"])
        self.assertEqual(res_7d["closest"]["designation"], "2026 FAR")
        self.assertEqual(res_7d["weekly_approach_count"], 6)
        self.assertEqual(res_7d["weekly_count_label"], "本周 6 颗近地飞掠")

    def test_asteroid_cross_day_headline_dedup_and_single_candidate_reuse(self) -> None:
        row_a = ["2026 AA1", "1", "2461408.0", (FIXED_NOW + timedelta(days=5)).strftime("%Y-%b-%d %H:%M"), "0.0020", "0.002", "0.002", "12.0", "11.9", "< 00:01", "25.0"]
        row_b = ["2026 BB2", "1", "2461407.0", (FIXED_NOW + timedelta(days=4)).strftime("%Y-%b-%d %H:%M"), "0.0050", "0.005", "0.005", "10.0", "9.9", "< 00:01", "24.5"]
        row_c = ["2026 CC3", "1", "2461406.0", (FIXED_NOW + timedelta(days=3)).strftime("%Y-%b-%d %H:%M"), "0.0080", "0.008", "0.008", "8.5", "8.4", "< 00:01", "24.0"]
        payload_3 = _make_cad_payload([row_a, row_b, row_c], count=3)

        # Day 1 (no history): selects closest 2026 AA1
        day1 = fetch_data.parse_jpl_cad(payload_3, now=FIXED_NOW, window_days=7, fallback_to_7d=True)
        self.assertEqual(day1["closest"]["designation"], "2026 AA1")
        self.assertFalse(day1["dedup_reused"])

        # Day 2 (yesterday headlined 2026 AA1): skips 2026 AA1 -> picks 2026 BB2
        day2 = fetch_data.parse_jpl_cad(
            payload_3,
            now=FIXED_NOW,
            yesterday_headline="2026 AA1",
            recent_headlines=["2026 AA1"],
            window_days=7,
            fallback_to_7d=True,
        )
        self.assertEqual(day2["closest"]["designation"], "2026 BB2")
        self.assertFalse(day2["dedup_reused"])
        self.assertIn("2026 AA1", day2["dedup_skipped"])

        # Day 3 (recent headlines include AA1 and BB2): skips both -> picks 2026 CC3 (no oscillation)
        day3 = fetch_data.parse_jpl_cad(
            payload_3,
            now=FIXED_NOW,
            yesterday_headline="2026 BB2",
            recent_headlines=["2026 BB2", "2026 AA1"],
            window_days=7,
            fallback_to_7d=True,
        )
        self.assertEqual(day3["closest"]["designation"], "2026 CC3")
        self.assertFalse(day3["dedup_reused"])

        # Single candidate remaining: reusing yesterday's headline is allowed
        single_payload = _make_cad_payload([row_a], count=1)
        single = fetch_data.parse_jpl_cad(
            single_payload,
            now=FIXED_NOW,
            yesterday_headline="2026 AA1",
            recent_headlines=["2026 AA1"],
            window_days=7,
            fallback_to_7d=True,
        )
        self.assertEqual(single["closest"]["designation"], "2026 AA1")
        self.assertTrue(single["dedup_reused"])
        self.assertEqual(single["selection_reason"], "single_candidate_reuse")


class HistoryStorePersistenceTests(unittest.TestCase):
    def test_history_store_roundtrip_dedupes_asteroid_and_computes_24h_solar_delta(self) -> None:
        day1_now = datetime(2026, 12, 29, 18, 0, 0, tzinfo=timezone.utc)
        day2_now = datetime(2026, 12, 30, 18, 0, 0, tzinfo=timezone.utc)

        row_super = ["2026 X1", "1", "2461410.0", (day2_now + timedelta(days=4)).strftime("%Y-%b-%d %H:%M"), "0.0025", "0.002", "0.003", "11.0", "10.9", "< 00:01", "25.0"]
        row_second = ["2026 X2", "1", "2461409.0", (day2_now + timedelta(days=3)).strftime("%Y-%b-%d %H:%M"), "0.0065", "0.006", "0.007", "9.2", "9.1", "< 00:01", "24.2"]
        cad_payload = _make_cad_payload([row_super, row_second], count=5)

        kp_day1 = [{"time_tag": "2026-12-29T15:00:00", "Kp": 2.0, "a_running": 7, "station_count": 8}]
        sw_day1 = [["time_tag", "density", "speed", "temperature"], ["2026-12-29 17:58:00.000", "3.2", "360.0", "82000"]]

        kp_day2 = [{"time_tag": "2026-12-30T15:00:00", "Kp": 2.67, "a_running": 12, "station_count": 8}]
        sw_day2 = [["time_tag", "density", "speed", "temperature"], ["2026-12-30 17:58:00.000", "4.5", "425.0", "110000"]]

        with tempfile.TemporaryDirectory() as tmp:
            bare_repo = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
            store = history_store.HistoryStore(
                fetch_data.CHANNEL_SLUG,
                ttl_days=fetch_data.HISTORY_TTL_DAYS,
                remote_url=str(bare_repo),
            )
            self.assertEqual(store.path, "history/space-archive.json")

            # Day 1 build & persist to upload-state branch history/space-archive.json
            history_day1 = fetch_data.load_history(store=store, now=day1_now)
            payload_day1 = fetch_data.build_daily_payload(
                noaa_kp_raw=kp_day1,
                solar_wind_raw=sw_day1,
                xray_flare_raw=[],
                launches_raw=_sample_launches_v230(day1_now),
                jpl_cad_raw=cad_payload,
                asteroid_window_days=7,
                asteroid_fallback_to_7d=True,
                history_data=history_day1,
                now=day1_now,
                source_mode="live",
            )
            self.assertEqual(payload_day1["asteroid"]["closest"]["designation"], "2026 X1")
            self.assertIsNone(payload_day1["solar_weather"]["solar_wind"]["delta_24h_km_s"])
            publish_fixture(fetch_data, payload_day1, store, day1_now)

            # Same-day re-run must remain idempotent (must NOT deduplicate against Day 1's own entry)
            history_day1_retry = fetch_data.load_history(store=store, now=day1_now)
            payload_day1_retry = fetch_data.build_daily_payload(
                noaa_kp_raw=kp_day1,
                solar_wind_raw=sw_day1,
                xray_flare_raw=[],
                launches_raw=_sample_launches_v230(day1_now),
                jpl_cad_raw=cad_payload,
                asteroid_window_days=7,
                asteroid_fallback_to_7d=True,
                history_data=history_day1_retry,
                now=day1_now,
                source_mode="live",
            )
            self.assertEqual(payload_day1_retry["asteroid"]["closest"]["designation"], "2026 X1")
            self.assertIsNone(payload_day1_retry["solar_weather"]["solar_wind"]["delta_24h_km_s"])

            # Day 2 loads history/space-archive.json -> skips 2026 X1 & computes +65 km/s solar wind delta
            history_day2 = fetch_data.load_history(store=store, now=day2_now)
            payload_day2 = fetch_data.build_daily_payload(
                noaa_kp_raw=kp_day2,
                solar_wind_raw=sw_day2,
                xray_flare_raw=_sample_xray_flares(day2_now),
                launches_raw=_sample_launches_v230(day2_now),
                jpl_cad_raw=cad_payload,
                asteroid_window_days=7,
                asteroid_fallback_to_7d=True,
                history_data=history_day2,
                now=day2_now,
                source_mode="live",
            )
            self.assertEqual(payload_day2["asteroid"]["closest"]["designation"], "2026 X2")
            self.assertEqual(payload_day2["solar_weather"]["solar_wind"]["delta_24h_km_s"], 65.0)
            self.assertEqual(payload_day2["solar_weather"]["solar_wind"]["delta_24h_label"], "+65 km/s")
            self.assertEqual(payload_day2["solar_weather"]["kp_delta_24h"], 0.67)
            self.assertEqual(payload_day2["solar_weather"]["xray_flare"]["peak_class"], "M1.6")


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

        # Case C: Solar wind & X-ray flare fail, NOAA Kp + Launches + JPL valid -> 3/3 PASS
        payload_no_wind = fetch_data.build_daily_payload(
            noaa_kp_raw=_sample_kp_dict_rows(),
            solar_wind_error="HTTP 404 plasma-1-day.json",
            xray_flare_error="HTTP 503 xray-flares-7-day.json",
            launches_raw=_sample_launches_v230(FIXED_NOW),
            jpl_cad_raw=_sample_jpl_cad(),
            now=FIXED_NOW,
        )
        self.assertEqual(payload_no_wind["quality_gate"]["status"], "pass")
        self.assertEqual(payload_no_wind["quality_gate"]["valid_modules"], 3)
        self.assertFalse(payload_no_wind["quality_gate"]["solar_wind_ok"])
        self.assertIsNone(payload_no_wind["solar_weather"]["solar_wind"])
        self.assertIsNone(payload_no_wind["solar_weather"]["xray_flare"])
        self.assertTrue(any("noaa_solar_wind:" in err for err in payload_no_wind["errors"]))
        self.assertTrue(any("noaa_xray_flare:" in err for err in payload_no_wind["errors"]))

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

    def test_collect_live_payload_falls_back_for_stale_not_only_http_errors(self):
        stale = [{"time_tag": (FIXED_NOW - timedelta(days=10)).isoformat(), "proton_speed": 999}]
        fallback = [{"time_tag": (FIXED_NOW - timedelta(minutes=2)).isoformat(), "proton_speed": 412}]
        def fake_fetcher(url, **kwargs):
            if url == fetch_data.NOAA_KP_URL:
                return _sample_kp_dict_rows()
            if url == fetch_data.NOAA_SOLAR_WIND_URL:
                return stale
            if url in fetch_data.NOAA_SOLAR_WIND_FALLBACK_URLS:
                return fallback
            if url == fetch_data.NOAA_XRAY_FLARE_URL:
                return _sample_xray_flares(FIXED_NOW)
            if url == fetch_data.LAUNCH_LIBRARY_URL:
                return _sample_launches_v230(FIXED_NOW)
            if url == fetch_data.JPL_CAD_URL:
                return _sample_jpl_cad()
            raise AssertionError(url)
        data = fetch_data.collect_live_payload(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(data["solar_weather"]["solar_wind"]["speed_km_s"], 412)
        self.assertIn(data["solar_weather"]["solar_wind"]["source_url"], fetch_data.NOAA_SOLAR_WIND_FALLBACK_URLS)
        direct = fetch_data.fetch_solar_wind(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(direct["speed_km_s"], 412)
        degraded = fetch_data.collect_live_payload(now=FIXED_NOW, fetcher=fake_fetcher, allow_solar_wind_fallback=False)
        self.assertEqual(degraded["quality_gate"]["status"], "pass")
        self.assertIsNone(degraded["solar_weather"]["solar_wind"])

    def test_collect_live_payload_falls_back_solar_wind_url_when_primary_404s(self) -> None:
        def fake_fetcher(url, **kwargs):
            if url == fetch_data.NOAA_KP_URL:
                return _sample_kp_dict_rows()
            if url == fetch_data.NOAA_SOLAR_WIND_URL:
                raise RuntimeError("HTTP 404 Not Found")
            if url == fetch_data.NOAA_SOLAR_WIND_FALLBACK_URLS[0]:
                return [{"time_tag": "2026-12-30T03:10:00", "proton_speed": 612.3, "proton_density": 3.4}]
            if url == fetch_data.NOAA_XRAY_FLARE_URL:
                return _sample_xray_flares(FIXED_NOW)
            if url == fetch_data.LAUNCH_LIBRARY_URL:
                return _sample_launches_v230(FIXED_NOW)
            if url == fetch_data.JPL_CAD_URL:
                return _sample_jpl_cad()
            raise AssertionError(f"Unexpected URL: {url}")

        payload = fetch_data.collect_live_payload(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["solar_weather"]["solar_wind"]["speed_km_s"], 612.3)
        self.assertEqual(payload["solar_weather"]["xray_flare"]["peak_class"], "M1.6")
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

    def test_render_cards_passes_safe_area_checks_for_full_calm_and_degraded_payloads(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        full_payload = self._demo_payload()
        vm = generate_short.view_model(full_payload)
        self.assertEqual(vm["solar_weather"]["solar_wind_delta_label"], "+65 km/s")
        self.assertEqual(vm["solar_weather"]["xray_flare_class"], "C4.2")
        self.assertEqual(vm["asteroid"]["weekly_count_label"], "本周 7 颗近地飞掠")

        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(full_payload, Path(tmp))
            generate_short.validate_cards(cards)
            self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

        # Calm G0 day with degraded launches, 24h wind delta & X-ray flare must pass layout() cleanly
        calm_g0_payload = fetch_data.build_daily_payload(
            noaa_kp_raw=[{"time_tag": "2026-12-30T00:00:00", "Kp": 1.67, "a_running": 6, "station_count": 8}],
            solar_wind_raw=_sample_solar_wind_matrix_with_trailing_nulls(),
            xray_flare_raw=_sample_xray_flares(FIXED_NOW),
            launches_error="Launch Library 2 HTTP 429 after 2 retries",
            jpl_cad_raw=_sample_jpl_cad(),
            history_data={
                "version": 1,
                "channel": "space-archive",
                "entries": {
                    "daily:2026-12-28": {
                        "recorded_at": "2026-12-28T22:00:00+00:00",
                        "meta": {
                            "kind": "daily_snapshot",
                            "market_date": "2026-12-28",
                            "kp": 2.33,
                            "solar_wind_km_s": 503.7,
                            "headline_asteroid": "2026 YA3",
                        },
                    }
                },
            },
            now=FIXED_NOW,
            source_mode="demo",
        )
        self.assertEqual(calm_g0_payload["solar_weather"]["storm_level"], "G0")
        self.assertEqual(calm_g0_payload["solar_weather"]["solar_wind"]["delta_24h_label"], "+65 km/s")
        self.assertEqual(calm_g0_payload["asteroid"]["closest"]["designation"], "2017 YL5")
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(calm_g0_payload, Path(tmp))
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
                                youtube_upload, "update_upload_state_entry", return_value=({}, "sha-ok")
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

    def test_kp_threshold_line_layers_behind_bar_values(self) -> None:
        template_html = generate_short.TEMPLATE.read_text(encoding="utf-8")
        self.assertRegex(template_html, r"\.kp-threshold-line\s*\{[^}]*z-index:\s*1;")
        self.assertRegex(template_html, r"\.kp-bar-val\s*\{[^}]*z-index:\s*3;[^}]*background:\s*var\(--panel-inner\);")
        payload = self._demo_payload()
        payload["solar_weather"]["kp_history"] = [
            {"time": "2027-01-01 00:00:00", "kp": 2.0},
            {"time": "2027-01-01 03:00:00", "kp": 2.3},
            {"time": "2027-01-01 06:00:00", "kp": 2.7},
            {"time": "2027-01-01 09:00:00", "kp": 3.0},
            {"time": "2027-01-01 12:00:00", "kp": 4.0},
            {"time": "2027-01-01 15:00:00", "kp": 3.7},
            {"time": "2027-01-01 18:00:00", "kp": 2.3},
            {"time": "2027-01-01 21:00:00", "kp": 2.3},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(payload, Path(tmp)))

    def test_five_styles_resolve_and_render_cleanly(self) -> None:
        self.assertEqual(
            generate_short.STYLES,
            ("starlight", "corona", "aurora", "nebula", "blueprint"),
        )
        payload = self._demo_payload()
        for idx, style in enumerate(generate_short.STYLES, start=1):
            vm = generate_short.view_model(payload, style_override=str(idx))
            self.assertEqual(vm["style"], style)
            self.assertEqual(vm["style_index"], idx)
            self.assertTrue(vm["style_meta"]["badge"])
        with tempfile.TemporaryDirectory() as tmp:
            for style in ("aurora", "nebula", "blueprint"):
                with mock.patch.dict(os.environ, {"STYLE_OVERRIDE": style}, clear=False):
                    generate_short.validate_cards(generate_short.render(payload, Path(tmp) / style))


if __name__ == "__main__":
    unittest.main()
