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


def _ms(hours_ago: float) -> int:
    return int((FIXED_NOW - timedelta(hours=hours_ago)).timestamp() * 1000)


def _sample_usgs_geojson() -> dict:
    return {
        "type": "FeatureCollection",
        "metadata": {
            "generated": _ms(0.05),
            "url": fetch_data.USGS_ALL_DAY_URL,
            "title": "USGS All Earthquakes, Past Day",
            "status": 200,
            "count": 8,
        },
        "features": [
            # Non-earthquake anthropogenic event (high mag on purpose) — MUST be ignored
            {
                "type": "Feature",
                "id": "blast-999",
                "properties": {
                    "mag": 7.5,
                    "place": "10 km N of Quarry Site",
                    "time": _ms(1.0),
                    "type": "quarry blast",
                },
                "geometry": {"type": "Point", "coordinates": [-115.0, 36.0, 0.0]},
            },
            # Null magnitude — MUST be skipped
            {
                "type": "Feature",
                "id": "null-mag",
                "properties": {
                    "mag": None,
                    "place": "Null mag event",
                    "time": _ms(1.5),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [140.0, 35.0, 10.0]},
            },
            # Sub-4.5 earthquake — counted in total_all_magnitudes, NOT in m45_count
            {
                "type": "Feature",
                "id": "small-1",
                "properties": {
                    "mag": 3.4,
                    "place": "12 km W of Ridgecrest, California",
                    "time": _ms(0.5),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [-117.8, 35.6, -0.4]},
            },
            # M4.5+ #4 (lower than top 3)
            {
                "type": "Feature",
                "id": "eq-4",
                "properties": {
                    "mag": 4.6,
                    "place": "southern Mid-Atlantic Ridge",
                    "time": _ms(9.0),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [-13.8, -14.21, 10.0]},
            },
            # M4.5+ #2 (unsorted order to verify descending magnitude sort)
            {
                "type": "Feature",
                "id": "eq-2",
                "properties": {
                    "mag": 5.8,
                    "place": "48 km E of ‘Ohonua, Tonga",
                    "time": _ms(4.0),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [-174.4942, -21.3759, 122.6]},
            },
            # M4.5+ #1 (strongest)
            {
                "type": "Feature",
                "id": "eq-1",
                "properties": {
                    "mag": 6.6,
                    "place": "62 km E of Ishinomaki, Japan",
                    "time": _ms(2.0),
                    "type": "earthquake",
                    "tsunami": 0,
                    "alert": "yellow",
                },
                "geometry": {"type": "Point", "coordinates": [142.084, 38.421, 34.6]},
            },
            # M4.5+ #3 (deep focus > 300km)
            {
                "type": "Feature",
                "id": "eq-3",
                "properties": {
                    "mag": 5.3,
                    "place": "121 km NNE of Nadi, Fiji",
                    "time": _ms(6.0),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [177.84, -16.76, 512.3]},
            },
            # Invalid coordinates (lat=99) — MUST be skipped
            {
                "type": "Feature",
                "id": "bad-coords",
                "properties": {
                    "mag": 8.2,
                    "place": "Invalid Coords",
                    "time": _ms(1.0),
                    "type": "earthquake",
                },
                "geometry": {"type": "Point", "coordinates": [10.0, 99.0, 10.0]},
            },
        ],
    }


def _sample_eonet_v3() -> dict:
    return {
        "title": "EONET Events",
        "link": fetch_data.NASA_EONET_URL,
        "events": [
            # Severe Storm with out-of-order multi-point track -> must pick latest UTC geometry!
            {
                "id": "EONET_S1",
                "title": "Tropical Cyclone 08P",
                "closed": None,
                "categories": [{"id": "severeStorms", "title": "Severe Storms"}],
                "geometry": [
                    {"date": "2026-12-29T18:00:00Z", "type": "Point", "coordinates": [-148.9, -15.3], "magnitudeValue": 70.0, "magnitudeUnit": "kts"},
                    {"date": "2026-12-26T06:00:00Z", "type": "Point", "coordinates": [-146.1, -10.5], "magnitudeValue": 40.0, "magnitudeUnit": "kts"},
                ],
            },
            # Volcano with duplicate category entry -> counted only once
            {
                "id": "EONET_V1",
                "title": "Kilauea Volcano, Hawaii",
                "closed": None,
                "categories": [
                    {"id": "volcanoes", "title": "Volcanoes"},
                    {"id": "volcanoes", "title": "Volcanoes"},
                ],
                "geometry": [
                    {"date": "2026-12-29T12:00:00Z", "type": "Point", "coordinates": [-155.287, 19.421]},
                ],
            },
            # Second volcano (older)
            {
                "id": "EONET_V2",
                "title": "Yasur Volcano, Vanuatu",
                "closed": None,
                "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
                "geometry": [
                    {"date": "2026-12-10T00:00:00Z", "type": "Point", "coordinates": [169.447, -19.532]},
                ],
            },
            # Prescribed fire (newer timestamp) + real wildfire with Polygon geometry -> real wildfire preferred in featured
            {
                "id": "EONET_W_RX",
                "title": "Prescribed Fire Rx Unit 05, Texas",
                "closed": None,
                "categories": [{"id": "wildfires", "title": "Wildfires"}],
                "geometry": [
                    {"date": "2026-12-29T20:00:00Z", "type": "Point", "coordinates": [-94.5, 30.2]},
                ],
            },
            {
                "id": "EONET_W_POLY",
                "title": "Grampians National Park Wildfire, Australia",
                "closed": None,
                "categories": [{"id": "wildfires", "title": "Wildfires"}],
                "geometry": [
                    {
                        "date": "2026-12-28T15:00:00Z",
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [142.0, -37.0],
                                [143.0, -37.0],
                                [143.0, -38.0],
                                [142.0, -38.0],
                                [142.0, -37.0],
                            ]
                        ],
                    }
                ],
            },
            # Sea and Lake Ice
            {
                "id": "EONET_I1",
                "title": "Iceberg A23a",
                "closed": None,
                "categories": [{"id": "seaLakeIce", "title": "Sea and Lake Ice"}],
                "geometry": [
                    {"date": "2026-12-27T00:00:00Z", "type": "Point", "coordinates": [-43.18, -56.42]},
                ],
            },
            # Untracked category (floods) -> counted in other_count, not in tracked 4
            {
                "id": "EONET_OTHER",
                "title": "Regional Floods",
                "closed": None,
                "categories": [{"id": "floods", "title": "Floods"}],
                "geometry": [
                    {"date": "2026-12-29T00:00:00Z", "type": "Point", "coordinates": [10.0, 48.0]},
                ],
            },
            # Closed event -> MUST be completely excluded
            {
                "id": "EONET_CLOSED",
                "title": "Closed Volcano",
                "closed": "2026-12-20T00:00:00Z",
                "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
                "geometry": [
                    {"date": "2026-12-19T00:00:00Z", "type": "Point", "coordinates": [15.0, 37.7]},
                ],
            },
        ],
    }


class UsgsEarthquakeParsingTests(unittest.TestCase):
    def test_usgs_offset_keeps_long_named_reference_without_a_dictionary_hit(self):
        self.assertEqual(fetch_data.localize_seismic_place("50 km WNW of San Antonio de los Cobres, Argentina"),
                         "阿根廷 · San Antonio de los Cobres 西北偏西50km")
        self.assertIn("Long Untranslated Town", fetch_data.localize_seismic_place("20 km E of Long Untranslated Town, Unlisted Region"))


    def test_usgs_endpoint_constant_matches_official_keyless_geojson_feed(self) -> None:
        self.assertEqual(
            fetch_data.USGS_ALL_DAY_URL,
            "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_day.geojson",
        )

    def test_parse_usgs_counts_m45_sorts_top3_and_preserves_lon_lat_depth(self) -> None:
        parsed = fetch_data.parse_usgs_earthquakes(_sample_usgs_geojson(), now=FIXED_NOW)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["total_all_magnitudes"], 5)
        self.assertEqual(parsed["m45_count"], 4)
        self.assertEqual(parsed["m5_count"], 3)
        self.assertEqual(parsed["m6_count"], 1)
        self.assertEqual(parsed["activity_level"], "强震预警")
        self.assertEqual(parsed["activity_code"], "warning")

        top3 = parsed["top_earthquakes"]
        self.assertEqual(len(top3), 3)
        self.assertEqual([q["id"] for q in top3], ["eq-1", "eq-2", "eq-3"])

        first = top3[0]
        self.assertEqual(first["mag"], 6.6)
        self.assertEqual(first["mag_label"], "M6.6")
        self.assertEqual(first["latitude"], 38.421)
        self.assertEqual(first["longitude"], 142.084)
        self.assertEqual(first["coords_label"], "38.42°N, 142.08°E")
        self.assertEqual(first["depth_km"], 34.6)
        self.assertEqual(first["depth_label"], "34.6 km")
        self.assertEqual(first["depth_class"], "浅源")
        self.assertIn("日本石卷", first["place_zh"])

        second = top3[1]
        self.assertEqual(second["coords_label"], "21.38°S, 174.49°W")
        self.assertEqual(second["depth_class"], "中源")

        third = top3[2]
        self.assertEqual(third["depth_class"], "深源")

    def test_activity_level_classification_thresholds(self) -> None:
        calm = fetch_data.classify_seismic_activity(5.2, 8)
        self.assertEqual(calm["activity_level"], "平稳")
        self.assertEqual(calm["activity_code"], "calm")

        active_by_mag = fetch_data.classify_seismic_activity(5.7, 6)
        self.assertEqual(active_by_mag["activity_level"], "活跃")

        active_by_count = fetch_data.classify_seismic_activity(5.1, 14)
        self.assertEqual(active_by_count["activity_level"], "活跃")

        warn_by_mag = fetch_data.classify_seismic_activity(6.5, 4)
        self.assertEqual(warn_by_mag["activity_level"], "强震预警")

        warn_by_count = fetch_data.classify_seismic_activity(5.4, 30)
        self.assertEqual(warn_by_count["activity_level"], "强震预警")

        warn_by_tsunami = fetch_data.classify_seismic_activity(6.1, 5, tsunami_count=1)
        self.assertEqual(warn_by_tsunami["activity_level"], "强震预警")

    def test_stale_usgs_feed_rejected_and_outside_window_filtered(self):
        raw = _sample_usgs_geojson()
        raw["metadata"]["generated"] = _ms(240)
        with self.assertRaisesRegex(ValueError, "stale"):
            fetch_data.parse_usgs_earthquakes(raw, now=FIXED_NOW)
        raw = _sample_usgs_geojson()
        import copy
        old = copy.deepcopy(raw["features"][-1])
        old["id"] = "old"
        old["properties"].update(mag=9.9, time=_ms(25), type="earthquake")
        future = copy.deepcopy(old)
        future["id"] = "future"
        future["properties"]["time"] = _ms(-1)
        unknown = copy.deepcopy(old)
        unknown["id"] = "unknown"
        unknown["properties"].pop("time")
        raw["features"].extend([old, future, unknown])
        actual = fetch_data.parse_usgs_earthquakes(raw, now=FIXED_NOW)
        baseline = fetch_data.parse_usgs_earthquakes(_sample_usgs_geojson(), now=FIXED_NOW)
        self.assertEqual(actual["total_all_magnitudes"], baseline["total_all_magnitudes"])
        self.assertEqual(actual["max_mag"], baseline["max_mag"])

    def test_usgs_generated_two_hour_grace_does_not_expand_event_window(self):
        raw = _sample_usgs_geojson()
        raw["metadata"]["generated"] = _ms(2)
        result = fetch_data.parse_usgs_earthquakes(raw, now=FIXED_NOW)
        self.assertEqual(result["total_all_magnitudes"], 5)
        raw["metadata"]["generated"] = _ms(2.01)
        with self.assertRaisesRegex(ValueError, "stale"):
            fetch_data.parse_usgs_earthquakes(raw, now=FIXED_NOW)

    def test_parse_usgs_backfills_top3_when_fewer_than_three_m45_and_rejects_empty(self) -> None:
        quiet_feed = {
            "type": "FeatureCollection",
            "metadata": {"generated": _ms(0.05)},
            "features": [
                {
                    "type": "Feature",
                    "id": "q1",
                    "properties": {"mag": 4.8, "place": "10 km E of Aomori, Japan", "time": _ms(1), "type": "earthquake"},
                    "geometry": {"type": "Point", "coordinates": [140.8, 40.7, 12.0]},
                },
                {
                    "type": "Feature",
                    "id": "q2",
                    "properties": {"mag": 3.9, "place": "10 km W of Hualien, Taiwan", "time": _ms(2), "type": "earthquake"},
                    "geometry": {"type": "Point", "coordinates": [121.6, 23.9, -0.5]},
                },
            ],
        }
        parsed = fetch_data.parse_usgs_earthquakes(quiet_feed, now=FIXED_NOW)
        self.assertEqual(parsed["m45_count"], 1)
        self.assertEqual(parsed["activity_level"], "平稳")
        self.assertEqual(len(parsed["top_earthquakes"]), 2)
        # Negative depth clamped cleanly to 0.0 km
        self.assertEqual(parsed["top_earthquakes"][1]["depth_km"], 0.0)

        with self.assertRaisesRegex(ValueError, "no valid earthquake"):
            fetch_data.parse_usgs_earthquakes({"type": "FeatureCollection", "features": []})


class NasaEonetParsingTests(unittest.TestCase):
    def test_place_boundaries_and_regional_names(self):
        self.assertEqual(fetch_data._match_region_zh("Tirana, Albania"), "阿尔巴尼亚")
        self.assertIsNone(fetch_data._match_region_zh("Tirana"))
        self.assertEqual(fetch_data._match_region_zh("Baja California, Mexico"), "下加利福尼亚州")
        self.assertEqual(fetch_data._match_region_zh("California"), "美国加州")

    def test_controlled_burns_excluded_from_counts(self):
        for title in ("Prescribed Burn", "Agricultural Fire", "Controlled burning", "Rx-Fire"):
            raw = _sample_eonet_v3()
            next(ev for ev in raw["events"] if ev["title"].startswith("Prescribed"))["title"] = title
            self.assertEqual(fetch_data.parse_eonet_events(raw, now=FIXED_NOW)["counts"]["wildfires"], 1)

    def test_eonet_endpoint_constants(self) -> None:
        self.assertEqual(fetch_data.NASA_EONET_URL, "https://eonet.gsfc.nasa.gov/api/v3/events")
        self.assertEqual(
            fetch_data.NASA_EONET_PARAMS,
            {"status": "open", "days": 30, "limit": 100},
        )

    def test_parse_eonet_counts_four_categories_handles_polygon_and_selects_featured(self) -> None:
        parsed = fetch_data.parse_eonet_events(_sample_eonet_v3(), now=FIXED_NOW)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["counts"]["volcanoes"], 2)
        self.assertEqual(parsed["counts"]["wildfires"], 1)
        self.assertEqual(parsed["counts"]["severeStorms"], 1)
        self.assertEqual(parsed["counts"]["seaLakeIce"], 1)
        self.assertEqual(parsed["total_tracked"], 5)
        self.assertEqual(parsed["other_count"], 2)
        self.assertEqual(parsed["total_open_events"], 7)

        featured = parsed["featured_events"]
        self.assertEqual(len(featured), 3)
        # Storm latest geometry (2026-12-29T18:00:00Z -> -148.9, -15.3) must be first
        self.assertEqual(featured[0]["id"], "EONET_S1")
        self.assertEqual(featured[0]["coords_label"], "15.30°S, 148.90°W")
        # Volcano Kilauea (2026-12-29T12:00:00Z) second
        self.assertEqual(featured[1]["id"], "EONET_V1")
        self.assertEqual(featured[1]["coords_label"], "19.42°N, 155.29°W")
        # Real wildfire with Polygon centroid (142.5, -37.5) preferred over Prescribed Fire Rx
        self.assertEqual(featured[2]["id"], "EONET_W_POLY")
        self.assertEqual(featured[2]["coords_label"], "37.50°S, 142.50°E")
        self.assertEqual(featured[2]["short_title"], "澳大利亚 · Grampians 火情")

    def test_eonet_featured_freshness_separate_from_open_counts(self):
        def event(eid, stamp):
            return {
                "id": eid, "title": "Synthetic volcanic event", "closed": None,
                "categories": [{"id": "volcanoes"}],
                "geometry": [{"date": stamp, "type": "Point", "coordinates": [1, 2]}],
            }
        rows = [
            event("old", (FIXED_NOW - timedelta(days=10)).isoformat()),
            event("edge-past", (FIXED_NOW - timedelta(days=3)).isoformat()),
            event("outside-past", (FIXED_NOW - timedelta(days=3, seconds=1)).isoformat()),
            event("edge-future", (FIXED_NOW + timedelta(hours=1)).isoformat()),
            event("outside-future", (FIXED_NOW + timedelta(hours=1, seconds=1)).isoformat()),
            event("unknown", "bad-date"),
            event("cooled", (FIXED_NOW - timedelta(hours=1)).isoformat()),
        ]
        data = fetch_data.parse_eonet_events({"events": rows}, now=FIXED_NOW, cooled_event_ids={"cooled"})
        self.assertEqual(data["total_tracked"], 7)
        self.assertEqual(data["counts"]["volcanoes"], 7)
        self.assertEqual({e["id"] for e in data["featured_events"]}, {"edge-past", "edge-future"})

    def test_same_day_history_does_not_cool_itself_on_render_retry(self):
        report_date = fetch_data.history_store.toronto_date_str(FIXED_NOW)
        previous = fetch_data.history_store.toronto_date_str(FIXED_NOW - timedelta(days=1))
        history = {"entries": {
            "eonet:current": {"date_toronto": report_date, "meta": {"event_id": "current", "market_date": report_date}},
            "eonet:previous": {"date_toronto": report_date, "meta": {"event_id": "previous", "market_date": previous}},
        }}
        self.assertEqual(fetch_data.extract_cooled_eonet_ids(history, now=FIXED_NOW), {"previous"})

    def test_cooled_events_never_backfill_but_still_count(self):
        raw = _sample_eonet_v3()
        ids = {item["id"] for item in raw["events"]}
        result = fetch_data.parse_eonet_events(raw, now=FIXED_NOW, cooled_event_ids=ids)
        self.assertGreater(result["total_tracked"], 0)
        self.assertEqual(result["featured_events"], [])

    def test_parse_eonet_rejects_empty_or_no_tracked_events(self) -> None:
        with self.assertRaisesRegex(ValueError, "no open tracked"):
            fetch_data.parse_eonet_events({"events": []})
        with self.assertRaisesRegex(ValueError, "no open tracked"):
            fetch_data.parse_eonet_events(
                {
                    "events": [
                        {
                            "id": "EONET_CLOSED_ONLY",
                            "title": "Closed Fire",
                            "closed": "2026-12-28T00:00:00Z",
                            "categories": [{"id": "wildfires", "title": "Wildfires"}],
                            "geometry": [{"date": "2026-12-27T00:00:00Z", "type": "Point", "coordinates": [0, 0]}],
                        }
                    ]
                }
            )


class QualityGateAndCollectorTests(unittest.TestCase):
    def test_full_two_module_payload_passes_cleanly(self) -> None:
        payload = fetch_data.build_daily_payload(
            usgs_raw=_sample_usgs_geojson(),
            eonet_raw=_sample_eonet_v3(),
            now=FIXED_NOW,
            source_mode="live",
        )
        self.assertEqual(payload["channel"], "world-anomalies")
        self.assertEqual(payload["channel_name"], "世界异常档案")
        self.assertEqual(payload["source_disclaimer"], "数据来源：USGS / NASA EONET")
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["valid_modules"], 2)
        self.assertTrue(payload["quality_gate"]["usgs_ok"])
        self.assertTrue(payload["quality_gate"]["eonet_ok"])
        self.assertEqual(payload["quality_gate"]["degraded_modules"], [])
        self.assertEqual(payload["errors"], [])

    def test_eonet_failure_degrades_gracefully_when_usgs_succeeds(self) -> None:
        payload = fetch_data.build_daily_payload(
            usgs_raw=_sample_usgs_geojson(),
            eonet_error="HTTP 503 NASA EONET unavailable",
            now=FIXED_NOW,
            source_mode="live",
        )
        self.assertEqual(payload["quality_gate"]["status"], "pass")
        self.assertEqual(payload["quality_gate"]["valid_modules"], 1)
        self.assertTrue(payload["quality_gate"]["usgs_ok"])
        self.assertFalse(payload["quality_gate"]["eonet_ok"])
        self.assertEqual(payload["quality_gate"]["degraded_modules"], ["eonet"])
        self.assertFalse(payload["eonet"]["available"])
        self.assertTrue(any("eonet:" in err for err in payload["errors"]))

    def test_fail_closed_when_mandatory_usgs_fails_even_if_eonet_succeeds(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "mandatory USGS"):
            fetch_data.build_daily_payload(
                usgs_error="USGS feed timeout",
                eonet_raw=_sample_eonet_v3(),
                now=FIXED_NOW,
            )

    def test_fail_closed_when_both_sources_fail(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "mandatory USGS"):
            fetch_data.build_daily_payload(
                usgs_error="USGS 500",
                eonet_error="EONET 503",
                now=FIXED_NOW,
            )

    def test_collect_live_payload_calls_both_official_endpoints_with_polite_ua(self) -> None:
        calls: list[dict] = []

        def fake_fetcher(url, **kwargs):
            calls.append({"url": url, **kwargs})
            if url == fetch_data.USGS_ALL_DAY_URL:
                return _sample_usgs_geojson()
            if url == fetch_data.NASA_EONET_URL:
                return _sample_eonet_v3()
            raise AssertionError(f"Unexpected URL: {url}")

        payload = fetch_data.collect_live_payload(now=FIXED_NOW, fetcher=fake_fetcher)
        self.assertEqual(payload["quality_gate"]["valid_modules"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["url"], fetch_data.USGS_ALL_DAY_URL)
        self.assertEqual(calls[1]["url"], fetch_data.NASA_EONET_URL)
        self.assertEqual(calls[1]["params"], {"status": "open", "days": 30, "limit": 100})
        for call in calls:
            self.assertIn("WorldAnomaliesRadar", call["user_agent"])


class RendererMetadataAndContractTests(unittest.TestCase):
    def _demo_payload(self) -> dict:
        fixtures = fetch_data.demo_raw_sources(now=FIXED_NOW)
        return fetch_data.build_daily_payload(**fixtures, now=FIXED_NOW, source_mode="demo")

    def test_audio_fallback_prefers_world_anomalies_bgm_and_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "world_anomalies_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "world_anomalies_16s.mp3"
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

        # Full 2/2 demo payload (强震预警)
        full_payload = self._demo_payload()
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(full_payload, Path(tmp))
            generate_short.validate_cards(cards)
            self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

        # Degraded EONET (1/2 USGS only) payload must also pass layout() cleanly
        degraded_eonet = fetch_data.build_daily_payload(
            usgs_raw=_sample_usgs_geojson(),
            eonet_error="503 Service Unavailable",
            now=FIXED_NOW,
            source_mode="demo",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(degraded_eonet, Path(tmp))
            generate_short.validate_cards(cards)

    def test_no_fresh_events_show_real_magnitude_distribution_with_visible_border(self):
        raw = _sample_eonet_v3()
        for event in raw["events"]:
            for geo in event.get("geometry", []):
                geo["date"] = (FIXED_NOW - timedelta(days=10)).isoformat()
        payload = fetch_data.build_daily_payload(usgs_raw=_sample_usgs_geojson(),
            eonet_raw=raw, now=FIXED_NOW, source_mode="demo")
        self.assertEqual(payload["eonet"]["featured_events"], [])
        self.assertEqual(payload["eonet"]["total_tracked"], 5)
        model = generate_short.view_model(payload)
        self.assertTrue(model["eonet"]["available"])
        bands = model["earthquakes"]["magnitude_distribution"]
        self.assertEqual(sum(b["count"] for b in bands), payload["earthquakes"]["total_all_magnitudes"])
        self.assertEqual(bands[-1]["count"], payload["earthquakes"]["m6_count"])
        import asyncio
        async def check_border():
            async with generate_short.async_playwright() as playwright:
                browser = await playwright.chromium.launch(executable_path=generate_short.chrome_path())
                try:
                    page = await generate_short._open(browser, model)
                    styles = await page.evaluate("""() => [...document.querySelectorAll('.s3-events-list .eonet-event-row')].map(e => [getComputedStyle(e).borderLeftWidth, getComputedStyle(e).borderLeftStyle])""")
                    self.assertEqual(styles, [["5px", "solid"]] * 3)
                finally:
                    await browser.close()
        asyncio.run(check_border())
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(payload, Path(tmp))
            generate_short.validate_cards(cards)

    def test_title_description_roundtrips_with_youtube_upload_and_truncates_safely(self) -> None:
        payload = self._demo_payload()
        title, desc, content = generate_short.build_title_description(payload)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("24小时地球异常监控雷达", title)
        self.assertIn("世界异常档案", desc)
        self.assertIn("数据来源：USGS / NASA EONET", desc)

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_desc)

        # Overlong activity level still stays <= 100 chars and keeps #Shorts
        long_payload = self._demo_payload()
        long_payload["earthquakes"]["activity_level"] = "超长强震预警测试标签" * 10
        long_title, _d, long_content = generate_short.build_title_description(long_payload)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    def test_youtube_upload_cli_contract_for_world_anomalies_channel(self) -> None:
        payload = self._demo_payload()
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / f"World Anomalies {payload['market_date']}.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_WORLD_ANOMALIES_666"}]
            }
            captured_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_kwargs.update(kwargs)
                return "vid-world-666"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_WORLD_ANOMALIES_666"},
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
                                            "world-anomalies",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "World Anomalies *.mp4",
                                            "--category-id",
                                            "28",
                                            "--tags",
                                            "Shorts,世界异常档案,地震监测,全球地震,火山,野火,极端天气,USGS,NASA",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "world-anomalies")
            self.assertEqual(captured_kwargs["category_id"], "28")

    def test_workflows_and_control_plane_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        # Protected legacy workflows must remain untouched
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        wa_wf = (wf_dir / "world-anomalies.yml").read_text(encoding="utf-8")
        self.assertIn("environment: world-anomalies", wa_wf)
        self.assertIn("group: world-anomalies-short", wa_wf)
        self.assertIn("demo:", wa_wf)
        self.assertIn("shared/youtube_upload.py", wa_wf)
        self.assertIn("--channel world-anomalies", wa_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", wa_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "world-anomalies.yml"', publish_all)
        self.assertIn("world_anomalies_demo", publish_all)
        weekday_end = publish_all.index("fi")
        wa_dispatch_pos = publish_all.index('dispatch_workflow "world-anomalies.yml"')
        self.assertGreater(wa_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/world-anomalies/**", validate_wf)
        self.assertIn(".github/workflows/world-anomalies.yml", validate_wf)
        self.assertIn("channels/world-anomalies/tests", validate_wf)

    def test_five_styles_resolve_and_render_cleanly(self) -> None:
        self.assertEqual(
            generate_short.STYLES,
            ("contour", "volcanic", "bathymetry", "glacial", "obsidian"),
        )
        payload = self._demo_payload()
        for idx, style in enumerate(generate_short.STYLES, start=1):
            vm = generate_short.view_model(payload, style_override=str(idx))
            self.assertEqual(vm["style"], style)
            self.assertEqual(vm["style_index"], idx)
            self.assertTrue(vm["style_meta"]["badge"])
        with tempfile.TemporaryDirectory() as tmp:
            for style in ("bathymetry", "glacial", "obsidian"):
                with mock.patch.dict(os.environ, {"STYLE_OVERRIDE": style}, clear=False):
                    generate_short.validate_cards(generate_short.render(payload, Path(tmp) / style))


if __name__ == "__main__":
    unittest.main()
