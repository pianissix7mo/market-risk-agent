from __future__ import annotations

from contextlib import redirect_stderr
import copy
from datetime import datetime, timedelta, timezone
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

CHANNEL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import fetch_data
import generate_short
from shared import history_store, video_utils, youtube_upload

TORONTO_TZ = ZoneInfo("America/Toronto")


def _git_checked(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )


def _mock_who_rows(indicator_code: str, year: int = 2023) -> list[dict]:
    """Generate 25 country rows (mixed sexes & region rows) to exercise WHO OData filtering."""
    countries = [
        ("JPN", 83.9), ("CHE", 83.8), ("KOR", 83.6), ("SGP", 83.5), ("ESP", 83.4),
        ("AUS", 83.2), ("ITA", 83.1), ("NOR", 83.0), ("SWE", 82.9), ("FRA", 82.6),
        ("CAN", 81.8), ("GBR", 81.1), ("DEU", 80.9), ("NLD", 81.6), ("ISL", 82.5),
        ("ISR", 82.4), ("IRL", 82.1), ("CHN", 78.6), ("USA", 77.5), ("THA", 76.4),
        ("BRA", 75.8), ("MEX", 75.1), ("VNM", 74.6), ("IND", 71.8), ("IDN", 71.1),
    ]
    rows: list[dict] = [
        # Region row that MUST be ignored (SpatialDimType != COUNTRY)
        {
            "IndicatorCode": indicator_code,
            "SpatialDimType": "REGION",
            "SpatialDim": "EUR",
            "TimeDim": year,
            "Dim1": "SEX_BTSX",
            "Dim2": None,
            "NumericValue": 99.9,
        },
        # Older year row that MUST be superseded by latest year
        {
            "IndicatorCode": indicator_code,
            "SpatialDimType": "COUNTRY",
            "SpatialDim": "JPN",
            "TimeDim": year - 3,
            "Dim1": "SEX_BTSX",
            "Dim2": None,
            "NumericValue": 82.0,
        },
    ]
    for iso3, val in countries:
        rows.append(
            {
                "IndicatorCode": indicator_code,
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": year,
                "Dim1": "SEX_BTSX",
                "Dim2": None,
                "NumericValue": val,
            }
        )
        # Female-only row with higher number that MUST be filtered out in favor of SEX_BTSX
        rows.append(
            {
                "IndicatorCode": indicator_code,
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": year,
                "Dim1": "SEX_FMLE",
                "Dim2": None,
                "NumericValue": val + 4.0,
            }
        )
    return rows


class SlotRoutingAndFourApiMockTests(unittest.TestCase):
    def test_weekday_slot_routing_and_strict_schedule(self) -> None:
        # 2026-12-28 is Monday (1) .. 2027-01-03 is Sunday (7)
        expected = {
            "2026-12-28": ("mon", True),
            "2026-12-29": ("mon", False),  # Tue -> off-schedule
            "2026-12-30": ("wed", True),
            "2026-12-31": ("wed", False),  # Thu -> off-schedule
            "2027-01-01": ("fri", True),
            "2027-01-02": ("fri", False),  # Sat -> off-schedule
            "2027-01-03": ("sun", True),
        }
        for iso_day, (expected_slot, scheduled) in expected.items():
            dt = datetime.fromisoformat(f"{iso_day}T19:00:00").replace(tzinfo=TORONTO_TZ)
            self.assertEqual(fetch_data.is_scheduled_weekday(dt.isoweekday()), scheduled)
            if scheduled:
                self.assertEqual(fetch_data.resolve_slot("auto", now=dt, strict_schedule=True), expected_slot)
            else:
                with self.assertRaisesRegex(ValueError, "Off-schedule weekday"):
                    fetch_data.resolve_slot("auto", now=dt, strict_schedule=True)
                stderr_buf = io.StringIO()
                with redirect_stderr(stderr_buf):
                    self.assertEqual(fetch_data.resolve_slot("auto", now=dt, strict_schedule=False), expected_slot)
                self.assertIn("WARNING", stderr_buf.getvalue())

        # Explicit --slot override works regardless of weekday
        tuesday = datetime(2026, 12, 29, 19, 0, tzinfo=TORONTO_TZ)
        for slot in ("mon", "wed", "fri", "sun"):
            self.assertEqual(fetch_data.resolve_slot(slot, now=tuesday, strict_schedule=True), slot)

        with self.assertRaises(ValueError):
            fetch_data.resolve_slot("tue", now=tuesday)

    def test_monday_who_gho_catalog_and_mocked_fetch_skips_seen(self) -> None:
        # Catalog must contain 30+ curated indicators and exclude air pollution (owned by global-cities)
        self.assertGreaterEqual(len(fetch_data.WHO_INDICATORS), 30)
        codes = [c["code"] for c in fetch_data.WHO_INDICATORS]
        self.assertEqual(len(codes), len(set(codes)))
        for code in codes:
            self.assertFalse(code.startswith("SDGPM25") or code.startswith("AIR_"), code)

        called_urls: list[str] = []

        def fake_get_json(url: str, **kwargs):
            called_urls.append(url)
            code = url.rsplit("/", 1)[-1]
            return {"value": _mock_who_rows(code, year=2023)}

        # Mark first indicator WHOSIS_000001 as already seen -> must automatically pick WHOSIS_000002
        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            payload = fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids={"who:WHOSIS_000001"},
            )

        self.assertEqual(called_urls, ["https://ghoapi.azureedge.net/api/WHOSIS_000002"])
        self.assertEqual(payload["slot"], "mon")
        self.assertEqual(payload["kind"], "who_global_rank")
        self.assertEqual(payload["history_id"], "who:WHOSIS_000002")
        self.assertEqual(payload["source_name"], "WHO GHO")
        self.assertEqual(payload["source_ref"], "WHO GHO · WHOSIS_000002 (2023)")
        self.assertEqual(len(payload["ranking_items"]), 5)
        self.assertEqual([x["code"] for x in payload["ranking_items"]], ["JPN", "CHE", "KOR", "SGP", "ESP"])
        self.assertEqual(payload["ranking_items"][0]["label_zh"], "日本")
        self.assertEqual(payload["ranking_items"][0]["value"], 83.9)
        self.assertEqual(payload["who_meta"]["dedup_skipped_count"], 1)
        self.assertEqual(payload["quality_gate"]["status"], "pass")

    def test_wednesday_usda_curated_keyless_fallback_and_live_api_key_verification(self) -> None:
        # 1. Zero-key mode: reads curated data/usda_curated_topics.json without network calls
        with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": ""}, clear=False):
            with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                offline_payload = fetch_data.build_wednesday_usda_payload(
                    market_date="2026-12-30",
                    seen_ids=set(),
                )
        post_mock.assert_not_called()
        self.assertEqual(offline_payload["slot"], "wed")
        self.assertEqual(offline_payload["kind"], "usda_nutrition_rank")
        self.assertEqual(offline_payload["history_id"], "usda:protein_everyday")
        self.assertEqual(offline_payload["usda_meta"]["usda_mode"], "curated_verified_offline")
        self.assertEqual(len(offline_payload["ranking_items"]), 5)
        self.assertEqual(offline_payload["ranking_items"][0]["label_zh"], "熟鸡胸肉")
        self.assertEqual(offline_payload["source_name"], "USDA FDC")

        # 2. Keyed mode: skips seen protein topic -> picks potassium topic & live-refreshes via POST /fdc/v1/foods
        captured_req: dict = {}

        def fake_post_json(url: str, *, params=None, json_body=None, **kwargs):
            captured_req["url"] = url
            captured_req["params"] = params
            captured_req["json_body"] = json_body
            # Return official abridged response with one updated value (avocado boosted to 610mg -> jumps to #1)
            return [
                {"fdcId": 168462, "dataType": "Foundation", "foodNutrients": [{"number": "306", "amount": 558.0}]},
                {"fdcId": 171705, "dataType": "Foundation", "foodNutrients": [{"number": "306", "amount": 610.0}]},
                {"fdcId": 168483, "dataType": "SR Legacy", "foodNutrients": [{"number": "306", "amount": 475.0}]},
                {"fdcId": 168411, "dataType": "SR Legacy", "foodNutrients": [{"number": "306", "amount": 436.0}]},
                {"fdcId": 173944, "dataType": "SR Legacy", "foodNutrients": [{"number": "306", "amount": 358.0}]},
            ]

        with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": "test-usda-key"}, clear=False):
            with mock.patch.object(fetch_data.http_utils, "post_json", side_effect=fake_post_json):
                live_payload = fetch_data.build_wednesday_usda_payload(
                    market_date="2026-12-30",
                    seen_ids={"usda:protein_everyday"},
                )

        self.assertEqual(captured_req["url"], "https://api.nal.usda.gov/fdc/v1/foods")
        self.assertEqual(captured_req["params"], {"api_key": "test-usda-key"})
        self.assertEqual(live_payload["history_id"], "usda:potassium_produce")
        self.assertEqual(live_payload["usda_meta"]["usda_mode"], "live_api_verified")
        # Live updated avocado (610mg) re-sorted cleanly to #1
        self.assertEqual(live_payload["ranking_items"][0]["label_zh"], "牛油果")
        self.assertEqual(live_payload["ranking_items"][0]["value"], 610.0)
        self.assertTrue(all(x["verified_live"] for x in live_payload["ranking_items"]))

    def test_friday_europe_pmc_mock_filters_journals_noise_seen_and_extracts_findings(self) -> None:
        mock_response = {
            "hitCount": 5,
            "resultList": {
                "result": [
                    # 1. Already published PMID -> must skip
                    {
                        "pmid": "40000001",
                        "title": "Already published Lancet sleep cohort",
                        "journalTitle": "Lancet",
                        "pubYear": "2026",
                        "abstractText": "OBJECTIVE: Long cohort study on sleep regularity and healthy longevity outcomes across adults.",
                    },
                    # 2. Erratum / Correction -> must skip
                    {
                        "pmid": "40000002",
                        "title": "Correction: Dietary fiber intake and cardiovascular outcomes",
                        "journalTitle": "BMJ",
                        "pubYear": "2026",
                        "abstractText": "An author name was misspelled in the original manuscript published last month in the BMJ.",
                    },
                    # 3. Non-top journal -> must skip
                    {
                        "pmid": "40000003",
                        "title": "Sleep habits in small sample",
                        "journalTitle": "Journal of Random Wellness",
                        "pubYear": "2026",
                        "abstractText": "OBJECTIVE: Small survey of sleep duration in 30 volunteers over two weeks with modest observational trends.",
                    },
                    # 4. Eligible top-journal study in JAMA -> must select!
                    {
                        "pmid": "40000004",
                        "title": "Daily brisk walking cadence and incident hypertension in middle-aged adults",
                        "journalInfo": {"journal": {"title": "JAMA", "medlineAbbreviation": "JAMA"}},
                        "pubYear": "2026",
                        "firstPublicationDate": "2026-12-10",
                        "authorString": "Chen M, Brooks D, Kim S.",
                        "doi": "10.1001/jama.2026.10452",
                        "abstractText": (
                            "OBJECTIVE: To assess whether daily brisk walking cadence is linked with lower incident hypertension. "
                            "RESULTS: Among 64,200 adults followed for 7.5 years, walking at least 30 minutes daily at moderate cadence "
                            "was associated with an 18% lower incidence of hypertension. "
                            "CONCLUSIONS: Accessible daily walking cadence provides measurable cardiometabolic benefits."
                        ),
                    },
                ]
            },
        }

        with mock.patch.object(fetch_data.http_utils, "get_json", return_value=mock_response) as get_mock:
            payload = fetch_data.build_friday_epmc_payload(
                market_date="2027-01-01",
                seen_ids={"pmid:40000001"},
            )

        self.assertIn("europepmc/webservices/rest/search", get_mock.call_args.args[0])
        self.assertEqual(get_mock.call_args.kwargs["params"]["format"], "json")
        self.assertEqual(get_mock.call_args.kwargs["params"]["sort"], "P_PDATE_D desc")
        self.assertEqual(payload["slot"], "fri")
        self.assertEqual(payload["kind"], "epmc_research_digest")
        self.assertEqual(payload["history_id"], "pmid:40000004")
        self.assertEqual(payload["study"]["journal"], "JAMA")
        self.assertEqual(payload["study"]["pmid"], "40000004")
        self.assertEqual(payload["source_ref"], "JAMA 2026 · PMID:40000004")
        self.assertEqual(len(payload["study"]["key_points"]), 3)
        self.assertEqual(payload["epmc_meta"]["dedup_skipped_count"], 1)

    def test_sunday_myhealthfinder_mock_skips_seen_and_extracts_three_actions(self) -> None:
        itemlist_resp = {
            "Result": {
                "Items": {
                    "Item": [
                        {"Id": "25", "Title": "Keep Your Heart Healthy", "Type": "Topic"},
                        {"Id": "533", "Title": "Get Your Blood Pressure Checked", "Type": "Topic"},
                    ]
                }
            }
        }
        detail_533_resp = {
            "Result": {
                "Resources": {
                    "Resource": [
                        {
                            "Id": "533",
                            "Title": "Get Your Blood Pressure Checked",
                            "LastUpdate": "1789580549",
                            "AccessibleVersion": "https://odphp.health.gov/myhealthfinder/533",
                            "Sections": {
                                "section": [
                                    {
                                        "Title": "Take Action: Know Your Numbers",
                                        "Content": "<p>Ask your doctor what your blood pressure numbers mean for your age group.</p>",
                                    },
                                    {
                                        "Title": "Take Action: Check Regularly",
                                        "Content": "<ul><li>Adults age 40 and older should get checked every year.</li></ul>",
                                    },
                                    {
                                        "Title": "Take Action: Make Healthy Habits",
                                        "Content": "<ul><li>Choose lower-sodium foods and stay physically active most days of the week.</li></ul>",
                                    },
                                ]
                            },
                        }
                    ]
                }
            }
        }

        def fake_get_json(url: str, *, params=None, **kwargs):
            if "itemlist.json" in url:
                self.assertEqual(params, {"type": "topic", "lang": "en"})
                return itemlist_resp
            if "topicsearch.json" in url:
                self.assertEqual(params["TopicId"], "533")
                return detail_533_resp
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            payload = fetch_data.build_sunday_odphp_payload(
                market_date="2027-01-03",
                seen_ids={"odphp:25"},
            )

        self.assertEqual(payload["slot"], "sun")
        self.assertEqual(payload["kind"], "odphp_prevention_checklist")
        self.assertEqual(payload["history_id"], "odphp:533")
        self.assertEqual(payload["source_name"], "NIH ODPHP")
        self.assertEqual(payload["source_ref"], "NIH ODPHP MyHealthfinder · Topic #533")
        self.assertEqual(len(payload["checklist"]["actions"]), 3)
        self.assertEqual([a["step"] for a in payload["checklist"]["actions"]], ["01", "02", "03"])
        self.assertEqual(payload["odphp_meta"]["dedup_skipped_count"], 1)


class PermanentHistoryDedupTests(unittest.TestCase):
    def test_permanent_history_store_never_prunes_and_prevents_repeats_across_500_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            bare.mkdir()
            _git_checked(["init", "--bare"], bare)

            store = history_store.HistoryStore(
                "health-planet",
                ttl_days=None,
                remote_url=str(bare),
            )
            self.assertEqual(store.path, "history/health-planet.json")

            t0 = datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ)
            t_future = t0 + timedelta(days=500)

            # Publish first USDA topic and permanently record it
            hist0 = fetch_data.load_history(store=store, now=t0)
            p1 = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids=fetch_data.seen_history_ids(hist0),
                usda_api_key="",
            )
            self.assertEqual(p1["history_id"], "usda:protein_everyday")
            fetch_data.record_history_item(p1, store=store, now=t0)

            # 500 days later: entry MUST still be retained permanently and skipped
            hist_future = fetch_data.load_history(store=store, now=t_future)
            self.assertIn("usda:protein_everyday", hist_future["entries"])
            self.assertTrue(hist_future["entries"]["usda:protein_everyday"].get("permanent"))

            p2 = fetch_data.build_wednesday_usda_payload(
                market_date="2028-05-14",
                seen_ids=fetch_data.seen_history_ids(hist_future),
                usda_api_key="",
            )
            self.assertNotEqual(p2["history_id"], p1["history_id"])
            self.assertEqual(p2["history_id"], "usda:potassium_produce")

            # Also verify Monday WHO & Friday PMID permanent records coexist in same file
            who_p = fetch_data.build_demo_payload(slot_arg="mon", now=t0)
            fetch_data.record_history_item(who_p, store=store, now=t0)
            fri_p = fetch_data.build_demo_payload(slot_arg="fri", now=t0)
            fetch_data.record_history_item(fri_p, store=store, now=t0)

            final_hist = fetch_data.load_history(store=store, now=t_future)
            self.assertIn("usda:protein_everyday", final_hist["entries"])
            self.assertIn("who:WHOSIS_000001", final_hist["entries"])
            self.assertIn("pmid:39910428", final_hist["entries"])

    def test_cli_history_file_persists_permanent_dedup_locally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hist_path = root / "health-planet-history.json"
            out1 = root / "out1.json"
            out2 = root / "out2.json"

            with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": ""}, clear=False):
                rc1 = fetch_data.main(
                    ["--slot", "wed", "--date", "2026-12-30", "--history-file", str(hist_path), "--output", str(out1)]
                )
                rc2 = fetch_data.main(
                    ["--slot", "wed", "--date", "2027-01-06", "--history-file", str(hist_path), "--output", str(out2)]
                )

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            d1 = json.loads(out1.read_text(encoding="utf-8"))
            d2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual(d1["history_id"], "usda:protein_everyday")
            self.assertEqual(d2["history_id"], "usda:potassium_produce")


class FailClosedMedicalComplianceTests(unittest.TestCase):
    def _base_payload(self, slot: str = "wed") -> dict:
        return fetch_data.build_demo_payload(
            slot_arg=slot,
            now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ),
        )

    def test_missing_source_name_or_source_ref_fails_closed(self) -> None:
        for field in ("source_name", "source_ref"):
            for bad_val in ("", "   ", None):
                broken = copy.deepcopy(self._base_payload("mon"))
                broken[field] = bad_val
                with self.assertRaisesRegex(fetch_data.ComplianceError, field):
                    fetch_data.validate_medical_compliance(broken)
                with self.assertRaisesRegex(fetch_data.ComplianceError, field):
                    generate_short.validate_input_data(broken)

    def test_missing_disclaimer_fails_closed(self) -> None:
        broken = copy.deepcopy(self._base_payload("sun"))
        broken["disclaimer"] = "普通提示语"
        with self.assertRaisesRegex(fetch_data.ComplianceError, "disclaimer"):
            fetch_data.validate_medical_compliance(broken)
        with self.assertRaisesRegex(fetch_data.ComplianceError, "disclaimer"):
            generate_short.view_model(broken)

    def test_banned_medical_terms_fail_closed_across_all_slots_and_nested_fields(self) -> None:
        cases = [
            ("mon", ("takeaway_zh",), "坚持运动可以根治所有慢性疾病"),
            ("wed", ("title_zh",), "这五种食物堪称抗癌神药 Top 5"),
            ("wed", ("ranking_items", 0, "note_zh"), "每天吃这个就能包治百病"),
            ("fri", ("study", "summary_zh"), "研究称早睡可以替代药物并且自行停药"),
            ("sun", ("checklist", "actions", 1, "detail"), "降压稳了就可以直接停药无需就医"),
            ("fri", ("study", "paper_title"), "A guaranteed cure and miracle cure for aging"),
        ]
        for slot, path, bad_text in cases:
            payload = copy.deepcopy(self._base_payload(slot))
            cursor = payload
            for key in path[:-1]:
                cursor = cursor[key]
            cursor[path[-1]] = bad_text

            with self.assertRaisesRegex(fetch_data.ComplianceError, "banned term"):
                fetch_data.validate_medical_compliance(payload)
            with self.assertRaisesRegex(fetch_data.ComplianceError, "banned term"):
                generate_short.build_title_description(payload)

    def test_curated_usda_dataset_passes_compliance_for_every_topic(self) -> None:
        topics = fetch_data.load_usda_curated_topics()
        self.assertGreaterEqual(len(topics), 10)
        seen: set[str] = set()
        for idx in range(len(topics)):
            payload = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids=seen,
                usda_api_key="",
            )
            gate = fetch_data.validate_medical_compliance(payload)
            self.assertEqual(gate["status"], "pass")
            seen.add(payload["history_id"])


class RenderAudioMetadataAndWorkflowContractTests(unittest.TestCase):
    def test_audio_prefers_health_planet_and_falls_back_to_default_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_pref = Path(tmp) / "health_planet_16s.mp3"
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                resolved = generate_short.resolve_music_file(
                    preferred=missing_pref,
                    fallback=video_utils.DEFAULT_MUSIC_FILE,
                )
            self.assertEqual(resolved, video_utils.DEFAULT_MUSIC_FILE)
            self.assertIn("WARNING", stderr_buf.getvalue())
            self.assertIn("a_night_alone_16s.mp3", stderr_buf.getvalue())

            present_pref = Path(tmp) / "health_planet_16s.mp3"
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

    def test_render_cards_passes_font_and_safe_area_checks_for_all_four_slots_plus_caution_mode(self) -> None:
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for slot in ("mon", "wed", "fri", "sun"):
                payload = fetch_data.build_demo_payload(
                    slot_arg=slot,
                    now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ),
                )
                cards = generate_short.render(payload, root / slot)
                generate_short.validate_cards(cards)
                self.assertEqual([c.name for c in cards], list(generate_short.CARD_NAMES))

            # Also verify Wednesday caution-metric theme (hidden sugar Top 5)
            caution_payload = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids={"usda:protein_everyday", "usda:potassium_produce", "usda:fiber_champions"},
                usda_api_key="",
            )
            self.assertTrue(caution_payload["is_caution_metric"])
            caution_cards = generate_short.render(caution_payload, root / "wed_caution")
            generate_short.validate_cards(caution_cards)

    def test_title_description_roundtrips_with_youtube_upload_and_enforces_disclaimer(self) -> None:
        for slot in ("mon", "wed", "fri", "sun"):
            payload = fetch_data.build_demo_payload(
                slot_arg=slot,
                now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ),
            )
            title, desc, content = generate_short.build_title_description(payload)
            self.assertLessEqual(len(title), 100)
            self.assertIn("#Shorts", title)
            self.assertIn("健康星球", title)
            self.assertIn(fetch_data.MEDICAL_DISCLAIMER, desc)
            self.assertIn(payload["source_name"], desc)
            self.assertIn(payload["source_ref"], desc)

            with tempfile.TemporaryDirectory() as tmp:
                meta = Path(tmp) / "title_description.txt"
                meta.write_text(content, encoding="utf-8")
                parsed_title, parsed_desc = youtube_upload.parse_metadata(meta)
            self.assertEqual(parsed_title, title)
            self.assertIn(fetch_data.MEDICAL_DISCLAIMER, parsed_desc)

        # Overlong title safely truncates <= 100 chars while keeping #Shorts
        long_payload = fetch_data.build_demo_payload(slot_arg="mon")
        long_payload["title_zh"] = "全球各国成年人健康预期寿命与慢性病综合防控覆盖度超长标题测试数据汇总排行" * 4
        long_title, _d, long_content = generate_short.build_title_description(long_payload)
        self.assertLessEqual(len(long_title), 100)
        self.assertIn("#Shorts", long_title)
        self.assertIn("…", long_title)
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            meta.write_text(long_content, encoding="utf-8")
            parsed_long, _ = youtube_upload.parse_metadata(meta)
        self.assertEqual(parsed_long, long_title)

    def test_youtube_upload_cli_contract_for_health_planet_channel(self) -> None:
        payload = fetch_data.build_demo_payload(
            slot_arg="wed",
            now=datetime(2026, 12, 30, 19, 0, tzinfo=TORONTO_TZ),
        )
        _t, _d, content = generate_short.build_title_description(payload)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / "Health Planet 2026-12-30.mp4").write_bytes(b"fake-mp4")
            (media_dir / "title_description.txt").write_text(content, encoding="utf-8")

            yt = mock.Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {
                "items": [{"id": "UC_HEALTH_PLANET_12345"}]
            }
            captured_kwargs: dict = {}

            def fake_upload(client, video_path, title, description, privacy, **kwargs):
                captured_kwargs.update(kwargs)
                return "vid-health-999"

            with mock.patch.dict(
                os.environ,
                {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_HEALTH_PLANET_12345"},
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
                                            "health-planet",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                            "--video-glob",
                                            "Health Planet *.mp4",
                                            "--category-id",
                                            "27",
                                            "--tags",
                                            "Shorts,健康星球,循证科普",
                                        ]
                                    )

            self.assertEqual(save_mock.call_count, 2)
            self.assertEqual(save_mock.call_args.kwargs["channel"], "health-planet")
            self.assertEqual(captured_kwargs["category_id"], "27")

    def test_workflows_and_publish_all_weekday_dispatch_logic(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        hp_wf = (wf_dir / "health-planet.yml").read_text(encoding="utf-8")
        self.assertIn("environment: health-planet", hp_wf)
        self.assertIn("group: health-planet-short", hp_wf)
        self.assertIn("USDA_FDC_API_KEY", hp_wf)
        self.assertIn("UPLOAD_STATE_BRANCH: upload-state", hp_wf)
        self.assertIn("--channel health-planet", hp_wf)
        self.assertIn("Health Planet *.mp4", hp_wf)
        self.assertIn("EXPECTED_YOUTUBE_CHANNEL_ID", hp_wf)
        self.assertIn(fetch_data.MEDICAL_DISCLAIMER, hp_wf)

        validate_wf = (wf_dir / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("channels/health-planet/**", validate_wf)
        self.assertIn(".github/workflows/health-planet.yml", validate_wf)
        self.assertIn("channels/health-planet/fetch_data.py", validate_wf)
        self.assertIn("channels/health-planet/generate_short.py", validate_wf)
        self.assertIn("channels/health-planet/tests", validate_wf)

        # Extract and execute the actual health-planet dispatch block from publish-all.yml for dow 1..7
        publish_all = (wf_dir / "publish-all.yml").read_text(encoding="utf-8")
        self.assertIn("health_planet_demo", publish_all)
        self.assertIn('dispatch_workflow "health-planet.yml"', publish_all)

        match = re.search(
            r"(# 9\. Health Planet.*?esac)",
            publish_all,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "Could not locate Health Planet weekday block in publish-all.yml")
        block = match.group(1)

        dispatched_by_dow: dict[int, list[str]] = {}
        for dow in range(1, 8):
            script = (
                "set -euo pipefail\n"
                f'dow="{dow}"\n'
                'health_planet_demo="false"\n'
                'skip="true"\n'
                'dispatch_workflow() { echo "DISPATCH:$1"; }\n'
                f"{block}\n"
            )
            proc = subprocess.run(
                ["bash", "-c", script],
                text=True,
                capture_output=True,
                check=True,
            )
            dispatched = [
                line.split("DISPATCH:", 1)[1].strip()
                for line in proc.stdout.splitlines()
                if line.startswith("DISPATCH:")
            ]
            dispatched_by_dow[dow] = dispatched

        # Strictly dispatched on Mon(1), Wed(3), Fri(5), Sun(7); strictly skipped on Tue(2), Thu(4), Sat(6)
        self.assertEqual(dispatched_by_dow[1], ["health-planet.yml"])
        self.assertEqual(dispatched_by_dow[2], [])
        self.assertEqual(dispatched_by_dow[3], ["health-planet.yml"])
        self.assertEqual(dispatched_by_dow[4], [])
        self.assertEqual(dispatched_by_dow[5], ["health-planet.yml"])
        self.assertEqual(dispatched_by_dow[6], [])
        self.assertEqual(dispatched_by_dow[7], ["health-planet.yml"])


if __name__ == "__main__":
    unittest.main()
