from __future__ import annotations

from contextlib import redirect_stdout, redirect_stderr
import copy
from datetime import datetime, timezone, timedelta
import io
import json
import math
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

import build_cities
import fetch_data
import generate_short
from shared import video_utils, youtube_upload

FIXED_NOW = datetime(2026, 12, 30, 14, 0, 0, tzinfo=timezone.utc)


def _distinct_country_cities(count: int = 10) -> list[dict]:
    """Pick ``count`` cities from distinct countries for deterministic ranking tests."""
    selected: list[dict] = []
    seen_cc: set[str] = set()
    for city in fetch_data.load_cities():
        cc = city["country_code"]
        if cc in seen_cc:
            continue
        selected.append(copy.deepcopy(city))
        seen_cc.add(cc)
        if len(selected) >= count:
            break
    assert len(selected) == count
    return selected


def _make_batch_fixtures(
    cities: list[dict],
    *,
    temps: list[float | None],
    aqis: list[int | float | None],
    pm25s: list[float | None] | None = None,
    weather_codes: list[int | None] | None = None,
) -> tuple[list[dict], list[dict]]:
    weather_raw: list[dict] = []
    aqi_raw: list[dict] = []
    for idx, city in enumerate(cities):
        w_code = weather_codes[idx] if weather_codes is not None else 0
        pm_val = pm25s[idx] if pm25s is not None else (
            round(float(aqis[idx]) * 0.4, 1) if aqis[idx] is not None else None
        )
        w_entry: dict = {
            "timezone": "UTC",
            "latitude": city["latitude"],
            "longitude": city["longitude"],
            "daily": {
                "time": ["2026-12-29", "2026-12-30"],
                "temperature_2m_max": [20, temps[idx]],
                "temperature_2m_min": [0, temps[idx]],
                "weather_code": [0, w_code],
                "wind_speed_10m_max": [1, idx],
                "precipitation_sum": [1, idx],
            },
        }
        a_entry: dict = {
            "latitude": city["latitude"],
            "longitude": city["longitude"],
            "current": {
                "time": "2026-12-30T14:00",
                "us_aqi": aqis[idx],
                "pm2_5": pm_val,
            },
        }
        if idx > 0:
            w_entry["location_id"] = idx
            a_entry["location_id"] = idx
        weather_raw.append(w_entry)
        aqi_raw.append(a_entry)
    return weather_raw, aqi_raw


class CityPoolAndBuilderTests(unittest.TestCase):
    def test_cities_json_has_160_geonames_cities_clean_zh_and_global_breadth(self) -> None:
        raw_doc = json.loads(fetch_data.DEFAULT_CITIES_PATH.read_text(encoding="utf-8"))
        self.assertIn("GeoNames", str(raw_doc.get("source") or ""))

        cities = fetch_data.load_cities()
        self.assertEqual(len(cities), 160)

        yellowknife = next(c for c in cities if c["geoname_id"] == 6185377)
        self.assertEqual((yellowknife["latitude"], yellowknife["longitude"]), (62.4541, -114.3725))
        ids = [c["id"] for c in cities]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate city IDs found")

        gids = [c["geoname_id"] for c in cities]
        self.assertTrue(all(isinstance(g, int) and g > 0 for g in gids))
        self.assertEqual(len(gids), len(set(gids)), "Duplicate GeoNames IDs found")

        distinct_countries = {c["country_code"] for c in cities}
        self.assertGreaterEqual(len(distinct_countries), 130)

        continents = {c["continent"] for c in cities}
        for required_continent in ("亚洲", "欧洲", "北美洲", "南美洲", "非洲", "大洋洲"):
            self.assertIn(required_continent, continents)

        regions = {c["region"] for c in cities}
        for required_region in ("北美", "亚洲", "欧洲", "中东", "南美", "非洲", "大洋洲"):
            self.assertIn(required_region, regions)

        names_zh = {c["name_zh"] for c in cities}
        for required_city in (
            "多伦多",
            "纽约",
            "东京",
            "北京",
            "上海",
            "新加坡",
            "迪拜",
            "雷克雅未克",
            "雅库茨克",
            "新德里",
            "悉尼",
            "苏黎世",
        ):
            self.assertIn(required_city, names_zh)

        # Verify pure Simplified Chinese display names without kana or long suffixes
        for city in cities:
            self.assertTrue(build_cities.is_clean_chinese_label(city["name_zh"]), city)
            self.assertLessEqual(len(city["name_zh"]), 8, city)
            self.assertGreaterEqual(city["latitude"], -90.0)
            self.assertLessEqual(city["latitude"], 90.0)
            self.assertGreaterEqual(city["longitude"], -180.0)
            self.assertLessEqual(city["longitude"], 180.0)

    def test_build_cities_helpers_normalize_names_and_measure_haversine(self) -> None:
        self.assertEqual(build_cities.clean_chinese_city_name("馬德里", country_code="ES"), "马德里")
        self.assertEqual(build_cities.clean_chinese_city_name("広島市", country_code="JP"), "广岛")
        self.assertEqual(build_cities.clean_chinese_city_name("重庆主城区", country_code="CN"), "重庆")
        self.assertEqual(build_cities.clean_chinese_city_name("东京都", country_code="JP"), "东京")
        self.assertEqual(build_cities.clean_chinese_city_name("胡志明市", country_code="VN"), "胡志明市")
        self.assertFalse(build_cities.is_clean_chinese_label("深セン市"))

        # Toronto to New York is ~550 km
        dist = build_cities.haversine_km(43.6533, -79.3839, 40.7143, -74.0060)
        self.assertGreater(dist, 500.0)
        self.assertLess(dist, 600.0)

        # Asian Russia vs European Russia split at 60°E
        self.assertEqual(build_cities.classify_continent_and_region("RU", "EU", 129.72), ("亚洲", "亚洲"))
        self.assertEqual(build_cities.classify_continent_and_region("RU", "EU", 37.62), ("欧洲", "欧洲"))
        self.assertEqual(build_cities.classify_continent_and_region("AE", "AS", 55.31), ("亚洲", "中东"))


class WeeklyTests(unittest.TestCase):
    def test_active_anchors_do_not_force_canadian_london_into_uk_slot(self):
        src = json.loads((CHANNEL_DIR / "cities-source.json").read_text())
        london_ids = {c["country_code"]: c["geoname_id"] for c in src["cities"] if c["name_zh"] == "伦敦"}
        self.assertIn(london_ids["GB"], build_cities.ACTIVE_ANCHOR_IDS)
        self.assertNotIn(london_ids["CA"], build_cities.ACTIVE_ANCHOR_IDS)
        # The Canadian city is still eligible when a normal quota slot is free.
        candidates = [c for c in src["cities"] if c["id"] == "london-ca"]
        with mock.patch.object(build_cities, "ACTIVE_QUOTAS", {"北美": 1}):
            self.assertEqual(build_cities.active_pool({"cities": candidates})["cities"], candidates)

    def test_stale_and_future_local_daily_bars_are_not_ranked(self):
        c = _distinct_country_cities()
        w, _ = _make_batch_fixtures(c, temps=list(range(10, 20)), aqis=[30]*10)
        w[0]["daily"]["time"] = ["2025-12-29", "2025-12-30"]
        w[1]["daily"]["time"] = ["2027-12-29", "2027-12-30"]
        w[2]["timezone"] = "Pacific/Kiritimati"
        w[2]["daily"]["time"] = ["2026-12-30", "2026-12-31"]
        del w[3]["timezone"]
        w[3]["utc_offset_seconds"] = 14 * 3600
        w[3]["daily"]["time"] = w[2]["daily"]["time"]
        w[4]["timezone"] = "No/SuchZone"
        rows = fetch_data.parse_weather_batch(w, c, now=FIXED_NOW)
        for i in (0, 1, 4): self.assertNotIn(c[i]["id"], rows)
        for i in (2, 3): self.assertEqual(rows[c[i]["id"]]["local_date"], "2026-12-31")

    def test_batches_and_failed_chunk(self):
        cities = fetch_data.load_cities()
        self.assertEqual(build_cities.active_pool(json.loads(
            (CHANNEL_DIR / "cities-source.json").read_text()))["cities"],
            json.loads(fetch_data.DEFAULT_CITIES_PATH.read_text())["cities"])
        calls = []
        def getter(url, params, **kw):
            self.assertEqual(kw["max_attempts"], 3)
            start = len(calls) % 2 * 80
            batch = cities[start:start + 80]
            for k in ("latitude", "longitude"):
                self.assertEqual(list(map(float, params[k].split(","))), [c[k] for c in batch])
            calls.append(url)
            fixture = fetch_data.demo_raw_sources(batch, now=FIXED_NOW)
            if url == fetch_data.OPEN_METEO_FORECAST_URL:
                self.assertEqual(params["daily"], "temperature_2m_max,temperature_2m_min,wind_speed_10m_max,precipitation_sum,weather_code")
                self.assertNotIn("current", params)
                self.assertEqual((params["timezone"], params["forecast_days"], params["past_days"]), ("auto", 1, 1))
                return fixture["weather_raw"]
            self.assertEqual(params["current"], "us_aqi,pm2_5")
            return fixture["air_quality_raw"]

        payload = fetch_data.collect_live_payload(getter=getter, now=FIXED_NOW)
        self.assertEqual(calls, [fetch_data.OPEN_METEO_FORECAST_URL]*2 + [fetch_data.OPEN_METEO_AIR_QUALITY_URL]*2)
        self.assertEqual(payload["quality_gate"]["valid_both_count"], 160)
        with self.assertRaises(ValueError):
            fetch_data.chunk_cities(cities, batch_size=81)
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.collect_live_payload(getter=mock.Mock(side_effect=TimeoutError()))

    def test_local_daily_and_toronto_boundary(self):
        cities = _distinct_country_cities()
        w, a = _make_batch_fixtures(cities, temps=list(range(10, 20)), aqis=[30]*10)
        w[2]["timezone"] = "America/Vancouver"
        w[2]["daily"].update(time=["2026-12-28", "2026-12-29"],
                             temperature_2m_max=[2, 12], temperature_2m_min=[0, -14])
        w[1]["current"] = {"temperature_2m": 50}
        data = fetch_data.build_daily_payload(cities=cities, weather_raw=w, air_quality_raw=a,
                                             now=FIXED_NOW.replace(hour=2))
        self.assertEqual(data["slot"], "tue")
        self.assertEqual(data["temperature_extremes"]["coldest_top3"][0]["temperature_c"], -14)
        self.assertEqual(data["temperature_extremes"]["hottest_top3"][0]["temperature_c"], 19)
        self.assertEqual(data["features"]["warming"][0]["delta_c"], 10)
        self.assertEqual(data["features"]["cooling"][0]["delta_c"], -10)
        self.assertEqual(data["features"]["warming"][0]["range_c"], 26)

    def test_comfort_dates_and_no_backfill(self):
        cities = _distinct_country_cities()
        w, a = _make_batch_fixtures(cities, temps=[22, 22, 22, 18, 26, 17.9, 26.1, 21, 22, 22],
                                    aqis=[35]*7+[36, 10, 11])
        history = {"entries": {(FIXED_NOW.date()-timedelta(days=age)).isoformat():
                               {"meta": {"comfort": [cities[i]["id"]]}}
                               for i, age in enumerate([1, 14, 15])}}
        payload = fetch_data.build_daily_payload(cities=cities, weather_raw=w, air_quality_raw=a,
                                                 now=FIXED_NOW, slot="sun", history=history)
        self.assertEqual(set(payload["snapshot"]["comfort"]), {cities[i]["id"] for i in [2,3,4,8,9]})
        history["entries"]["2026-12-29"]["meta"]["comfort"].extend(c["id"] for c in cities)
        payload = fetch_data.build_daily_payload(cities=cities, weather_raw=w, air_quality_raw=a,
                                                 now=FIXED_NOW, slot="sun", history=history)
        self.assertEqual(payload["features"]["comfort"], [])

    def test_comfort_relaxes_only_empty_strict_results_and_keeps_cooldown(self):
        cities = _distinct_country_cities()
        w, a = _make_batch_fixtures(cities, temps=[17, 27, 22, 16, 28, 15, 29, 22, 22, 22],
                                    aqis=[45, 45, 45, 50, 50, 40, 40, 51, 51, 51])
        history = {"entries": {(FIXED_NOW.date() - timedelta(days=14)).isoformat():
                               {"meta": {"comfort": [cities[0]["id"]]}}}}
        data = fetch_data.build_daily_payload(cities=cities, weather_raw=w, air_quality_raw=a,
                                              now=FIXED_NOW, slot="sun", history=history)
        self.assertEqual({c["id"] for c in data["features"]["comfort"]},
                         {cities[i]["id"] for i in [1, 2, 3, 4]})
        self.assertEqual(data["comfort_rule"], {"relaxed": True, "min_c": 16, "max_c": 28, "max_aqi": 50})
        self.assertIn("放宽口径", generate_short.view_model(data)["comfort_note"])
        self.assertIn("16–28°C、US AQI ≤ 50", generate_short.build_title_description(data)[1])
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(data, Path(tmp)))
        history["entries"][next(iter(history["entries"]))]["meta"]["comfort"].extend(c["id"] for c in cities)
        empty = fetch_data.build_daily_payload(cities=cities, weather_raw=w, air_quality_raw=a,
                                               now=FIXED_NOW, slot="sun", history=history)
        self.assertEqual(empty["features"]["comfort"], [])
        self.assertTrue(empty["comfort_rule"]["relaxed"])
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(empty, Path(tmp)))

    def test_global_streak_and_confirmed_only(self):
        fixtures = fetch_data.demo_raw_sources(now=FIXED_NOW)
        prior_time = FIXED_NOW - timedelta(days=1)
        prior = fetch_data.build_daily_payload(**fetch_data.demo_raw_sources(now=prior_time), now=prior_time, slot="wed")
        history = {"entries": {prior["market_date"]: {"meta": prior["snapshot"]}}}
        data = fetch_data.build_daily_payload(**fixtures, now=FIXED_NOW, slot="mon", history=history)
        self.assertEqual(data["temperature_extremes"]["hottest_top3"][0]["badge"], "连霸 2 天")
        store = mock.Mock()
        store.contains.return_value = False
        receipt = fetch_data.history_store.build_upload_receipt(
            channel="global-cities", video_id="v", market_date=data["market_date"])
        with self.assertRaises(ValueError):
            fetch_data.record_confirmed(store, dict(data, source_mode="demo"), receipt)
        fetch_data.record_confirmed(store, data, receipt)
        store.record.assert_called_once_with(data["market_date"], meta=data["snapshot"], date_toronto=data["market_date"])

    def test_seven_cli_editions_and_actual_layout(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            target = Path(tmp) / "data.json"
            for slot in "mon tue wed thu fri sat sun".split():
                with self.subTest(slot=slot):
                    fetch_data.main(["--demo", "--slot", slot, "--output", str(target)])
                    data = json.loads(target.read_text())
                    self.assertEqual(data["slot"], slot)
                    self.assertEqual(sum(generate_short.SCENE_SECONDS), 16)
                    if slot in fetch_data.REGIONS:
                        self.assertEqual(set(data["city_pool"]["regions"]), fetch_data.REGIONS[slot])
                    for k, rows in data["features"].items():
                        self.assertEqual(len(rows), 5 if k in ("range", "comfort") else 3)
                        field = {"range":"range_c", "wind":"wind_kmh", "rain":"rain_mm",
                                 "cooling":"delta_c", "warming":"delta_c"}.get(k)
                        if field:
                            values = [r[field] for r in rows]
                            self.assertEqual(values, sorted(values, reverse=k != "cooling"))
                    self.assertIn(data["board_title"], generate_short.build_title_description(data)[0])
                    generate_short.validate_cards(generate_short.render(data, Path(tmp)))


class AntiDominationAndSortingTests(unittest.TestCase):
    def test_top3_anti_domination_caps_same_country_at_one_city_across_all_four_boards(self) -> None:
        # Build a 10-city fixture where AU dominates hottest (3 cities), RU dominates coldest (3 cities),
        # IS/CH/AR dominate cleanest, and IN dominates polluted (3 cities)
        cities = [
            {"id": "au-1", "name_zh": "达尔文", "name_en": "Darwin", "country_code": "AU", "country_zh": "澳大利亚", "country_en": "Australia", "continent": "大洋洲", "region": "大洋洲", "latitude": -12.46, "longitude": 130.84, "coords_label": "12.46°S, 130.84°E"},
            {"id": "au-2", "name_zh": "爱丽丝泉", "name_en": "Alice Springs", "country_code": "AU", "country_zh": "澳大利亚", "country_en": "Australia", "continent": "大洋洲", "region": "大洋洲", "latitude": -23.70, "longitude": 133.88, "coords_label": "23.70°S, 133.88°E"},
            {"id": "au-3", "name_zh": "珀斯", "name_en": "Perth", "country_code": "AU", "country_zh": "澳大利亚", "country_en": "Australia", "continent": "大洋洲", "region": "大洋洲", "latitude": -31.95, "longitude": 115.86, "coords_label": "31.95°S, 115.86°E"},
            {"id": "br-1", "name_zh": "里约热内卢", "name_en": "Rio", "country_code": "BR", "country_zh": "巴西", "country_en": "Brazil", "continent": "南美洲", "region": "南美", "latitude": -22.91, "longitude": -43.17, "coords_label": "22.91°S, 43.17°W"},
            {"id": "sd-1", "name_zh": "喀土穆", "name_en": "Khartoum", "country_code": "SD", "country_zh": "苏丹", "country_en": "Sudan", "continent": "非洲", "region": "非洲", "latitude": 15.55, "longitude": 32.53, "coords_label": "15.55°N, 32.53°E"},
            {"id": "ru-1", "name_zh": "雅库茨克", "name_en": "Yakutsk", "country_code": "RU", "country_zh": "俄罗斯", "country_en": "Russia", "continent": "亚洲", "region": "亚洲", "latitude": 62.03, "longitude": 129.72, "coords_label": "62.03°N, 129.72°E"},
            {"id": "ru-2", "name_zh": "诺里尔斯克", "name_en": "Norilsk", "country_code": "RU", "country_zh": "俄罗斯", "country_en": "Russia", "continent": "亚洲", "region": "亚洲", "latitude": 69.35, "longitude": 88.20, "coords_label": "69.35°N, 88.20°E"},
            {"id": "in-1", "name_zh": "新德里", "name_en": "New Delhi", "country_code": "IN", "country_zh": "印度", "country_en": "India", "continent": "亚洲", "region": "亚洲", "latitude": 28.62, "longitude": 77.21, "coords_label": "28.62°N, 77.21°E"},
            {"id": "in-2", "name_zh": "坎普尔", "name_en": "Kanpur", "country_code": "IN", "country_zh": "印度", "country_en": "India", "continent": "亚洲", "region": "亚洲", "latitude": 26.45, "longitude": 80.33, "coords_label": "26.45°N, 80.33°E"},
            {"id": "pk-1", "name_zh": "拉合尔", "name_en": "Lahore", "country_code": "PK", "country_zh": "巴基斯坦", "country_en": "Pakistan", "continent": "亚洲", "region": "亚洲", "latitude": 31.56, "longitude": 74.35, "coords_label": "31.56°N, 74.35°E"},
        ]
        # AU has top 3 hottest (44, 42, 40) AND top 3 cleanest (5, 7, 8)!
        # RU has top 2 coldest (-45, -40)!
        # IN has top 2 polluted (320, 290)!
        temps = [44.0, 42.0, 40.0, 38.0, 36.0, -45.0, -40.0, 14.0, 15.0, -2.0]
        aqis = [5, 7, 8, 12, 19, 45, 50, 320, 290, 260]
        w_raw, a_raw = _make_batch_fixtures(cities, temps=temps, aqis=aqis)

        payload = fetch_data.build_daily_payload(
            cities=cities,
            weather_raw=w_raw,
            air_quality_raw=a_raw,
            now=FIXED_NOW, slot="mon",
        )

        # Hottest Top 3: AU #1 (44.0), then skips AU #2/#3 -> BR (38.0), SD (36.0)
        hot = payload["temperature_extremes"]["hottest_top3"]
        self.assertEqual([c["id"] for c in hot], ["au-1", "br-1", "sd-1"])
        self.assertEqual(len({c["country_code"] for c in hot}), 3)

        # Coldest Top 3: RU #1 (-45.0), skips RU #2 (-40.0) -> PK (-2.0), IN (14.0)
        cold = payload["temperature_extremes"]["coldest_top3"]
        self.assertEqual([c["id"] for c in cold], ["ru-1", "pk-1", "in-1"])
        self.assertEqual(len({c["country_code"] for c in cold}), 3)

        # Cleanest Top 3: AU #1 (5), skips AU #2/#3 (7, 8) -> BR (12), SD (19)
        clean = payload["air_quality_board"]["cleanest_top3"]
        self.assertEqual([c["id"] for c in clean], ["au-1", "br-1", "sd-1"])
        self.assertEqual(len({c["country_code"] for c in clean}), 3)

        # Polluted Top 3: IN #1 (320), skips IN #2 (290) -> PK (260), RU #2 (50)
        bad = payload["air_quality_board"]["polluted_top3"]
        self.assertEqual([c["id"] for c in bad], ["in-1", "pk-1", "ru-2"])
        self.assertEqual(len({c["country_code"] for c in bad}), 3)

    def test_extreme_temperature_and_aqi_rankings_and_tiebreakers(self) -> None:
        cities = _distinct_country_cities(10)
        temps = [12.0, 38.4, -22.5, 41.2, -35.0, 41.2, -28.0, 18.5, 39.0, 0.0]
        aqis = [65, 245, 7, 110, 312, 48, 7, 245, 88, 12]
        pm25s = [19.0, 190.5, 1.5, 41.2, 260.0, 11.4, 2.8, 175.0, 29.0, 3.0]
        codes = [3, 0, 71, 1, 75, 0, 2, 45, 61, 3]

        w_raw, a_raw = _make_batch_fixtures(
            cities, temps=temps, aqis=aqis, pm25s=pm25s, weather_codes=codes
        )
        payload = fetch_data.build_daily_payload(
            cities=cities,
            weather_raw=w_raw,
            air_quality_raw=a_raw,
            now=FIXED_NOW, slot="mon",
            source_mode="live",
        )

        hot = payload["temperature_extremes"]["hottest_top3"]
        expected_tie = sorted([cities[3]["id"], cities[5]["id"]])
        self.assertEqual([c["id"] for c in hot], [*expected_tie, cities[8]["id"]])
        self.assertEqual([c["temperature_c"] for c in hot], [41.2, 41.2, 39.0])
        self.assertEqual(hot[0]["temperature_label"], "+41.2°C")

        cold = payload["temperature_extremes"]["coldest_top3"]
        self.assertEqual([c["id"] for c in cold], [cities[4]["id"], cities[6]["id"], cities[2]["id"]])
        self.assertEqual([c["temperature_c"] for c in cold], [-35.0, -28.0, -22.5])
        self.assertEqual(cold[0]["weather_label_zh"], "大雪")
        self.assertEqual(payload["temperature_extremes"]["spread_c"], 76.2)

        clean = payload["air_quality_board"]["cleanest_top3"]
        self.assertEqual([c["id"] for c in clean], [cities[2]["id"], cities[6]["id"], cities[9]["id"]])
        self.assertEqual([c["us_aqi"] for c in clean], [7, 7, 12])

        bad = payload["air_quality_board"]["polluted_top3"]
        self.assertEqual([c["id"] for c in bad], [cities[4]["id"], cities[1]["id"], cities[7]["id"]])
        self.assertEqual([c["us_aqi"] for c in bad], [312, 245, 245])
        self.assertEqual(bad[0]["aqi_level"], "严重污染")
        self.assertEqual(bad[0]["pm2_5_label"], "260.0 μg/m³")

    def test_epa_aqi_classification_and_wmo_weather_mapping(self) -> None:
        self.assertEqual(fetch_data.classify_us_aqi(18)["aqi_level"], "优")
        self.assertEqual(fetch_data.classify_us_aqi(75)["aqi_level"], "良")
        self.assertEqual(fetch_data.classify_us_aqi(125)["aqi_level"], "轻度污染")
        self.assertEqual(fetch_data.classify_us_aqi(180)["aqi_level"], "中度污染")
        self.assertEqual(fetch_data.classify_us_aqi(250)["aqi_level"], "重度污染")
        self.assertEqual(fetch_data.classify_us_aqi(340)["aqi_level"], "严重污染")

        self.assertEqual(fetch_data.describe_wmo_code(0)["label_zh"], "晴朗")
        self.assertEqual(fetch_data.describe_wmo_code(73)["label_zh"], "中雪")
        self.assertEqual(fetch_data.describe_wmo_code(95)["label_zh"], "雷暴")
        self.assertEqual(fetch_data.describe_wmo_code(None)["label_zh"], "实测")
        self.assertEqual(fetch_data.format_temp_c(-0.04), "0.0°C")


class PartialMissingToleranceAndFailClosedTests(unittest.TestCase):
    def test_partial_missing_within_20_percent_tolerated_and_excluded_from_rankings(self) -> None:
        cities = _distinct_country_cities(10)
        temps = [None, 36.0, 28.0, 22.0, 15.0, 8.0, 1.0, -9.0, -18.0, 999.0]
        aqis = [None, 190, 140, 95, 62, 44, 28, 16, 9, None]
        w_raw, a_raw = _make_batch_fixtures(cities, temps=temps, aqis=aqis)

        payload = fetch_data.build_daily_payload(
            cities=cities,
            weather_raw=w_raw,
            air_quality_raw=a_raw,
            now=FIXED_NOW, slot="mon",
            source_mode="live",
        )
        gate = payload["quality_gate"]
        self.assertEqual(gate["status"], "pass")
        self.assertEqual(gate["valid_both_count"], 8)
        self.assertEqual(gate["both_coverage"], 0.8)
        self.assertTrue(any("weather_partial_missing" in e for e in payload["errors"]))
        self.assertTrue(any("air_quality_partial_missing" in e for e in payload["errors"]))

        ranked_ids = {
            c["id"]
            for group in (
                payload["temperature_extremes"]["hottest_top3"],
                payload["temperature_extremes"]["coldest_top3"],
                payload["air_quality_board"]["cleanest_top3"],
                payload["air_quality_board"]["polluted_top3"],
            )
            for c in group
        }
        self.assertNotIn(cities[0]["id"], ranked_ids)
        self.assertNotIn(cities[9]["id"], ranked_ids)

    def test_fail_closed_when_weather_aqi_or_both_coverage_below_80_percent(self) -> None:
        cities = _distinct_country_cities(10)

        # Weather 7/10 < 80%
        w_low, a_ok = _make_batch_fixtures(
            cities,
            temps=[None, None, None, 22.0, 15.0, 8.0, 1.0, -9.0, -18.0, -25.0],
            aqis=[30, 40, 50, 60, 70, 80, 90, 100, 110, 120],
        )
        with self.assertRaisesRegex(RuntimeError, "valid weather temperature coverage"):
            fetch_data.build_daily_payload(cities=cities, weather_raw=w_low, air_quality_raw=a_ok, now=FIXED_NOW)

        # AQI 7/10 < 80%
        w_ok, a_low = _make_batch_fixtures(
            cities,
            temps=[30.0, 25.0, 20.0, 15.0, 10.0, 5.0, 0.0, -5.0, -10.0, -15.0],
            aqis=[None, None, None, 60, 70, 80, 90, 100, 110, 120],
        )
        with self.assertRaisesRegex(RuntimeError, "valid US AQI coverage"):
            fetch_data.build_daily_payload(cities=cities, weather_raw=w_ok, air_quality_raw=a_low, now=FIXED_NOW)

        # Disjoint missing: 8/10 weather, 8/10 AQI, only 6/10 BOTH -> fail closed
        w_dis, a_dis = _make_batch_fixtures(
            cities,
            temps=[None, None, 20.0, 15.0, 10.0, 5.0, 0.0, -5.0, -10.0, -15.0],
            aqis=[20, 30, 40, 50, 60, 70, 80, 90, None, None],
        )
        with self.assertRaisesRegex(RuntimeError, "BOTH valid temperature & US AQI"):
            fetch_data.build_daily_payload(cities=cities, weather_raw=w_dis, air_quality_raw=a_dis, now=FIXED_NOW)

    def test_fail_closed_on_open_meteo_api_error_or_network_exception(self) -> None:
        cities = _distinct_country_cities(10)
        w_raw, _a_raw = _make_batch_fixtures(
            cities,
            temps=[30.0, 25.0, 20.0, 15.0, 10.0, 5.0, 0.0, -5.0, -10.0, -15.0],
            aqis=[20, 30, 40, 50, 60, 70, 80, 90, 100, 110],
        )
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.build_daily_payload(
                cities=cities,
                weather_raw=w_raw,
                air_quality_raw={"error": True, "reason": "Minutely API request limit exceeded"},
                now=FIXED_NOW,
            )
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.build_daily_payload(
                cities=cities,
                weather_error="HTTP 503 Open-Meteo unavailable",
                air_quality_error="HTTP 503 Open-Meteo AQI unavailable",
                now=FIXED_NOW,
            )

    def test_full_160_city_pool_boundary_128_pass_127_fail(self) -> None:
        cities = fetch_data.load_cities()
        self.assertEqual(len(cities), 160)
        base = fetch_data.demo_raw_sources(cities, now=FIXED_NOW)

        # Drop 32 cities -> 128/160 = 80.0% -> PASS
        w_pass = copy.deepcopy(base["weather_raw"])
        a_pass = copy.deepcopy(base["air_quality_raw"])
        for i in range(32):
            w_pass[i]["daily"]["temperature_2m_max"][1] = None
            a_pass[i]["current"]["us_aqi"] = None
        passed = fetch_data.build_daily_payload(
            cities=cities, weather_raw=w_pass, air_quality_raw=a_pass, now=FIXED_NOW, slot="mon"
        )
        self.assertEqual(passed["quality_gate"]["status"], "pass")
        self.assertEqual(passed["quality_gate"]["valid_both_count"], 128)
        self.assertEqual(passed["quality_gate"]["both_coverage"], 0.8)

        # Drop 33 cities -> 127/160 = 79.375% < 80% -> FAIL CLOSED
        w_pass[32]["daily"]["temperature_2m_max"][1] = None
        a_pass[32]["current"]["us_aqi"] = None
        with self.assertRaisesRegex(RuntimeError, "Quality gate failed"):
            fetch_data.build_daily_payload(
                cities=cities, weather_raw=w_pass, air_quality_raw=a_pass, now=FIXED_NOW, slot="mon"
            )


class RendererAttributionAndContractTests(unittest.TestCase):
    def _demo_payload(self) -> dict:
        cities = fetch_data.load_cities()
        fixtures = fetch_data.demo_raw_sources(cities, now=FIXED_NOW)
        return fetch_data.build_daily_payload(**fixtures, now=FIXED_NOW, slot="mon", source_mode="demo")

    def test_demo_payload_160_cities_enforces_distinct_countries_in_every_top3(self) -> None:
        payload = self._demo_payload()
        self.assertEqual(payload["city_pool"]["total_cities"], 160)
        self.assertGreaterEqual(payload["city_pool"]["distinct_countries"], 130)

        for board_name, board in (
            ("hottest_top3", payload["temperature_extremes"]["hottest_top3"]),
            ("coldest_top3", payload["temperature_extremes"]["coldest_top3"]),
            ("cleanest_top3", payload["air_quality_board"]["cleanest_top3"]),
            ("polluted_top3", payload["air_quality_board"]["polluted_top3"]),
        ):
            self.assertEqual(len(board), 3, board_name)
            ccs = [c["country_code"] for c in board]
            self.assertEqual(len(set(ccs)), 3, f"{board_name} had duplicate country: {ccs}")

    def test_audio_fallback_prefers_global_cities_bgm_and_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "global_cities_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "global_cities_16s.mp3"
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

    def test_render_cards_passes_safe_area_and_includes_cc_by_attribution(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        payload = self._demo_payload()
        vm = generate_short.view_model(payload)
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", vm["data_attribution"])
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", vm["footer_left"])
        self.assertIn("160", vm["footer_left"])
        self.assertIn("同国限 1 城", vm["rule_badge"])

        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(payload, Path(tmp))
            generate_short.validate_cards(cards)
            self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

        long_payload = copy.deepcopy(payload)
        long_payload["temperature_extremes"]["hottest_top3"][0]["name_zh"] = "布宜诺斯艾利斯"
        long_payload["temperature_extremes"]["hottest_top3"][0]["country_zh"] = "阿根廷"
        long_payload["temperature_extremes"]["coldest_top3"][0]["name_zh"] = "斯德哥尔摩"
        long_payload["air_quality_board"]["polluted_top3"][0]["name_zh"] = "约翰内斯堡"
        long_payload["air_quality_board"]["polluted_top3"][0]["country_zh"] = "沙特阿拉伯"
        with tempfile.TemporaryDirectory() as tmp:
            cards = generate_short.render(long_payload, Path(tmp))
            generate_short.validate_cards(cards)

    def test_title_description_cc_by_compliance_and_youtube_roundtrip(self) -> None:
        payload = self._demo_payload()
        title, desc, content = generate_short.build_title_description(payload)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("全球城市档案", desc)
        self.assertIn("160 座代表城市", desc)
        self.assertIn("同国最多上榜 1 城", desc)
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", desc)
        self.assertIn("PM2.5", desc)

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_title, title)
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", parsed_desc)
        self.assertIn("#Shorts", parsed_desc)

        overlong = copy.deepcopy(payload)
        overlong["temperature_extremes"]["hottest_top3"][0]["name_zh"] = "超长测试城市名称" * 8
        long_title, long_desc, long_content = generate_short.build_title_description(overlong)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", long_desc)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    def test_youtube_upload_cli_contract_for_global_cities_channel(self) -> None:
        payload = self._demo_payload()
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / f"Global Cities {payload['market_date']}.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_GLOBAL_CITIES_777"}]
            }
            captured_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_kwargs.update(kwargs)
                return "vid-global-cities-777"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_GLOBAL_CITIES_777"},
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
                                            "global-cities",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Global Cities *.mp4",
                                            "--category-id",
                                            "28",
                                            "--tags",
                                            "Shorts,全球城市档案,全球气温,空气质量,AQI,PM2.5,极温榜,城市图鉴,Open-Meteo",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "global-cities")
            self.assertEqual(captured_kwargs["category_id"], "28")

    def test_workflows_and_control_plane_contract(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        self.assertTrue((wf_dir / "daily-risk.yml").is_file())
        self.assertTrue((wf_dir / "daily-risk-morning-recovery.yml").is_file())

        gc_wf = (wf_dir / "global-cities.yml").read_text(encoding="utf-8")
        self.assertIn("environment: global-cities", gc_wf)
        self.assertIn("group: global-cities-short", gc_wf)
        self.assertIn("demo:", gc_wf)
        self.assertIn("shared/youtube_upload.py", gc_wf)
        self.assertIn("--channel global-cities", gc_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", gc_wf)
        self.assertIn("Data: Open-Meteo (CC BY 4.0)", gc_wf)
        self.assertIn("build_cities.py", gc_wf)

        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn('dispatch_workflow "global-cities.yml"', publish_all)
        self.assertIn("global_cities_demo", publish_all)
        weekday_end = publish_all.index("fi")
        gc_dispatch_pos = publish_all.index('dispatch_workflow "global-cities.yml"')
        self.assertGreater(gc_dispatch_pos, weekday_end)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/global-cities/**", validate_wf)
        self.assertIn(".github/workflows/global-cities.yml", validate_wf)
        self.assertIn("channels/global-cities/build_cities.py", validate_wf)
        self.assertIn("channels/global-cities/tests", validate_wf)

    def test_scene1_aqi_chip_label_matches_epa_count_thresholds(self) -> None:
        template_html = generate_short.TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("优 ${esc(A.good_count)} 城 · 中重污染 ${esc(A.unhealthy_count)} 城", template_html)
        self.assertNotIn("优良 ${esc(A.good_count)} 城 · 污染 ${esc(A.unhealthy_count)} 城", template_html)
        payload = self._demo_payload()
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(payload, Path(tmp)))


if __name__ == "__main__":
    unittest.main()
