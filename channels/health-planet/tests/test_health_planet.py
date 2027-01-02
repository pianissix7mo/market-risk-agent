from __future__ import annotations

from contextlib import redirect_stderr
import copy
from datetime import datetime, timedelta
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

CLEAN_LLM_ENV = {
    "LLM_API_KEY": "",
    "OPENAI_API_KEY": "",
    "LLM_BASE_URL": "",
    "OPENAI_BASE_URL": "",
    "LLM_MODEL": "",
    "OPENAI_MODEL": "",
    "DISABLE_LLM": "",
    "DISABLE_LLM_SUMMARIES": "",
}


def _git_checked(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )


def _mock_who_rows(indicator_code: str, year: int = 2023) -> list[dict]:
    """Generate 25 country rows across 2013 & 2023 (mixed sexes & regions) for WHO slice tests."""
    countries = [
        ("JPN", 83.9, 82.6), ("CHE", 83.8, 82.7), ("KOR", 83.6, 81.3), ("SGP", 83.5, 82.2), ("ESP", 83.4, 82.5),
        ("AUS", 83.2, 82.1), ("ITA", 83.1, 82.3), ("NOR", 83.0, 81.6), ("SWE", 82.9, 81.9), ("FRA", 82.6, 82.0),
        ("CAN", 81.8, 81.4), ("GBR", 81.1, 80.7), ("DEU", 80.9, 80.5), ("NLD", 81.6, 81.1), ("ISL", 82.5, 82.0),
        ("ISR", 82.4, 81.9), ("IRL", 82.1, 80.8), ("CHN", 78.6, 75.5), ("USA", 77.5, 78.8), ("THA", 76.4, 74.0),
        ("BRA", 75.8, 74.4), ("MEX", 75.1, 74.9), ("VNM", 74.6, 73.2), ("IND", 71.8, 67.5), ("IDN", 71.1, 68.0),
        ("ARE", 82.7, 79.2), ("QAT", 81.9, 78.5), ("MYS", 76.6, 74.8), ("LKA", 77.1, 74.9), ("BGD", 73.5, 68.0),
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
    ]
    for iso3, val_latest, val_10yr_ago in countries:
        rows.append(
            {
                "IndicatorCode": indicator_code,
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": year,
                "Dim1": "SEX_BTSX",
                "Dim2": None,
                "NumericValue": val_latest,
            }
        )
        rows.append(
            {
                "IndicatorCode": indicator_code,
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": year - 10,
                "Dim1": "SEX_BTSX",
                "Dim2": None,
                "NumericValue": val_10yr_ago,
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
                "NumericValue": val_latest + 4.0,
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

    def test_bmi_threshold_survives_source_and_youtube_metadata(self):
        from shared import youtube_metadata
        cfg = next(c for c in fetch_data.WHO_INDICATORS if c["code"] == "NCD_BMI_18A")
        data = fetch_data.build_monday_who_payload(market_date="2026-12-28", seen_ids=set(),
            source_mode="demo", indicators=(cfg,), who_fetcher=lambda code: _mock_who_rows(code, year=2023))
        self.assertIn("BMI低于18.5", data["title_zh"])
        title, description, _ = generate_short.build_title_description(data)
        title, description = youtube_metadata.normalize(title, description)
        self.assertIn("BMI低于18.5", title)
        self.assertIn("BMI低于18.5", description)
        self.assertEqual(youtube_metadata.normalize("BMI<18.5", "p>99%"), ("BMI＜18.5", "p＞99%"))
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(data, Path(tmp)))

    def test_monday_who_gho_catalog_60_plus_unique_keys_slices_and_exhaustion(self) -> None:
        # Must contain >= 60 unique <INDICATOR_CODE>:<slice> keys and exclude air quality
        self.assertGreaterEqual(len(fetch_data.WHO_INDICATORS), 60)
        topic_keys = [fetch_data.who_topic_key(c) for c in fetch_data.WHO_INDICATORS]
        self.assertEqual(len(topic_keys), len(set(topic_keys)))
        slices_present = {c["slice"] for c in fetch_data.WHO_INDICATORS}
        self.assertEqual(slices_present, set(fetch_data.WHO_VALID_SLICES))
        for cfg in fetch_data.WHO_INDICATORS:
            self.assertFalse(cfg["code"].startswith(("SDGPM25", "AIR_")), cfg["code"])
            self.assertIn(":", fetch_data.who_topic_key(cfg))

        called_urls: list[str] = []

        def fake_get_json(url: str, **kwargs):
            called_urls.append(url)
            code = url.rsplit("/", 1)[-1]
            return {"value": _mock_who_rows(code, year=2023)}

        # 1. Skipping WHOSIS_000001:top5_high (either via who:<CODE>:<slice> or legacy who:<CODE>) picks WHOSIS_000002:top5_high
        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            payload = fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids={"who:WHOSIS_000001:top5_high"},
            )
        self.assertEqual(called_urls, ["https://ghoapi.azureedge.net/api/WHOSIS_000002"])
        self.assertEqual(payload["history_id"], "who:WHOSIS_000002:top5_high")
        self.assertEqual(payload["who_meta"]["topic_key"], "WHOSIS_000002:top5_high")
        self.assertEqual(payload["source_name"], "WHO GHO")
        self.assertEqual(payload["source_ref"], "WHO GHO · WHOSIS_000002 (2023)")
        self.assertEqual([x["code"] for x in payload["ranking_items"]], ["JPN", "CHE", "KOR", "SGP", "ESP"])
        self.assertEqual(payload["who_meta"]["dedup_skipped_count"], 1)

        # Bare <INDICATOR_CODE>:<slice> and legacy who:<INDICATOR_CODE> are also honored as seen
        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            p_legacy = fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids={"who:WHOSIS_000001", "WHOSIS_000002:top5_high"},
            )
        self.assertEqual(p_legacy["history_id"], "who:WHOSIS_000015:top5_high")

        # 2. Verify asia_top5 slice restricts strictly to Asian ISO3 countries
        asia_cfg = next(c for c in fetch_data.WHO_INDICATORS if c["code"] == "WHOSIS_000001" and c["slice"] == "asia_top5")
        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            p_asia = fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids=set(),
                indicators=(asia_cfg,),
            )
        self.assertEqual(p_asia["history_id"], "who:WHOSIS_000001:asia_top5")
        self.assertTrue(all(x["code"] in fetch_data.ASIA_ISO3 for x in p_asia["ranking_items"]))
        self.assertEqual([x["code"] for x in p_asia["ranking_items"]], ["JPN", "KOR", "SGP", "ARE", "ISR"])

        # 3. Verify 10yr_change_top5 computes 2013->2023 deltas with explicit signs & year span in source_ref
        chg_cfg = next(c for c in fetch_data.WHO_INDICATORS if c["code"] == "WHOSIS_000001" and c["slice"] == "10yr_change_top5")
        with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
            p_chg = fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids=set(),
                indicators=(chg_cfg,),
            )
        self.assertEqual(p_chg["history_id"], "who:WHOSIS_000001:10yr_change_top5")
        self.assertEqual(p_chg["source_ref"], "WHO GHO · WHOSIS_000001 (2013-2023)")
        # BGD (+5.5), IND (+4.3), ARE (+3.5), QAT (+3.4), CHN (+3.1) / IDN (+3.1)
        self.assertEqual(p_chg["ranking_items"][0]["code"], "BGD")
        self.assertEqual(p_chg["ranking_items"][0]["value_label"], "+5.5 岁")
        self.assertIn("2013→2023", p_chg["ranking_items"][0]["sub_label"])

        # 4. Exhaustion must raise clear error prompting to supplement WHO indicators
        all_seen = {fetch_data.who_history_id(c) for c in fetch_data.WHO_INDICATORS}
        with self.assertRaisesRegex(RuntimeError, "耗尽.*补充"):
            fetch_data.build_monday_who_payload(
                market_date="2026-12-28",
                seen_ids=all_seen,
            )

    def test_usda_http_403_key_never_written_to_cli_payload(self):
        fake_key = "FAKE_SECRET_FOR_REGRESSION_ONLY"
        resp = requests.Response()
        resp.status_code = 403
        resp.url = "https://api.nal.usda.gov/fdc/v1/foods?api_key=" + fake_key
        # Real HTTP helper raises a URL-bearing HTTPError. The real fetch-data CLI
        # must produce only sanitized diagnostics in latest_data.json.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"USDA_FDC_API_KEY": fake_key, "USDA_FDC_OFFLINE": ""}, clear=True
        ), mock.patch.object(requests, "request", return_value=resp):
            output = Path(tmp) / "latest_data.json"
            self.assertEqual(fetch_data.main(["--slot", "wed", "--date", "2026-12-30",
                                              "--no-history", "--output", str(output)]), 0)
            raw = output.read_text()
            payload = json.loads(raw)
            self.assertNotIn(fake_key, raw)
            self.assertNotIn("api_key=", raw)
            self.assertEqual(payload["errors"], ["usda_fdc_live_verify: http_error HTTP 403"])
            self.assertEqual(payload["usda_meta"]["usda_mode"], "curated_fallback_after_api_error")

    def test_wednesday_usda_catalog_topics_matrix_rotation_batch_post_and_demo_key_fallback(self) -> None:
        # 1. Verify decoupled catalog (>=120 non-branded foods) & topics (>=52 covering 3 subtypes)
        catalog = fetch_data.load_usda_foods_catalog()
        topics = fetch_data.load_usda_topics()
        self.assertGreaterEqual(len(catalog), 120)
        self.assertGreaterEqual(len(topics), 52)
        for fdc_id, food in catalog.items():
            self.assertIn(food["data_type"], fetch_data.USDA_ALLOWED_DATA_TYPES)
            self.assertNotEqual(food["data_type"], "Branded")
            self.assertGreater(float(food["energy_kcal"]), 0)

        topic_ids = [t["topic_id"] for t in topics]
        self.assertEqual(len(topic_ids), len(set(topic_ids)))
        subtypes = {t["subtype"] for t in topics}
        self.assertEqual(subtypes, fetch_data.USDA_VALID_SUBTYPES)

        # 2. Explicit offline mode makes zero network calls & records all 5 FDC IDs in source_ref
        with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
            offline_payload = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids=set(),
                usda_api_key="",
            )
        post_mock.assert_not_called()
        self.assertEqual(offline_payload["slot"], "wed")
        self.assertEqual(offline_payload["usda_meta"]["usda_mode"], "curated_verified_offline")
        self.assertEqual(len(offline_payload["ranking_items"]), 5)
        expected_ids = ",".join(str(x["fdc_id"]) for x in offline_payload["ranking_items"])
        self.assertIn(expected_ids, offline_payload["source_ref"])

        # 3. History-aware rotation avoids repeating previous week's nutrient OR food group
        # Suppose last Wednesday published usda:meat_dairy_protein_top5 (nutrient 203, group meat_egg_dairy)
        # and next topics in list include another protein topic; selector must avoid both 203 and meat_egg_dairy!
        synthetic_topics = [
            topics[0],  # nutrient 203, meat_egg_dairy (seen)
            next(t for t in topics if t["nutrient_number"] == "203" and t["topic_id"] != topics[0]["topic_id"]),  # same nutrient 203
            next(t for t in topics if t["food_group"] == "meat_egg_dairy" and t["nutrient_number"] != "203"),      # same group meat_egg_dairy
            next(t for t in topics if t["nutrient_number"] != "203" and t["food_group"] != "meat_egg_dairy"),      # different both!
        ]
        hist_last_wed = {
            "entries": {
                topics[0]["topic_id"]: {
                    "recorded_at": "2026-12-23T19:00:00+00:00",
                    "permanent": True,
                    "meta": {
                        "slot": "wed",
                        "market_date": "2026-12-23",
                        "nutrient_number": "203",
                        "food_group": "meat_egg_dairy",
                        "subtype": "category_top5",
                    },
                }
            }
        }
        chosen_t, rot = fetch_data.select_next_usda_topic(
            synthetic_topics,
            seen_ids={topics[0]["topic_id"]},
            history_data=hist_last_wed,
        )
        self.assertNotEqual(chosen_t["nutrient_number"], "203")
        self.assertNotEqual(chosen_t["food_group"], "meat_egg_dairy")
        self.assertIn("avoid_nutrient", rot["rotation_tier"])

        # 4. Online keyed mode: single batch POST /fdc/v1/foods recomputes per_100kcal Top 5 and drops Branded
        density_topic = next(t for t in topics if t["topic_id"] == "usda:density_protein_per_100kcal")
        captured_req: dict = {}

        def fake_post_json(url: str, *, params=None, json_body=None, **kwargs):
            captured_req["url"] = url
            captured_req["params"] = params
            captured_req["json_body"] = json_body
            cands = json_body["fdcIds"]
            records = []
            for fid in cands:
                food = catalog[fid]
                p_val = food["nutrients_per_100g"]["203"]
                kcal_val = food["energy_kcal"]
                # Boost egg_boiled (173424) dramatically in mock live response so it jumps to #1!
                if fid == 173424:
                    p_val = 45.0
                    kcal_val = 100.0
                records.append(
                    {
                        "fdcId": fid,
                        "dataType": "Foundation" if fid == 173424 else "SR Legacy",
                        "foodNutrients": [
                            {"number": "203", "amount": p_val},
                            {"number": "208", "amount": kcal_val},
                        ],
                    }
                )
            # Inject a stray Branded record that MUST be ignored
            records.append(
                {
                    "fdcId": 9999999,
                    "dataType": "Branded",
                    "foodNutrients": [{"number": "203", "amount": 99.0}, {"number": "208", "amount": 50.0}],
                }
            )
            return records

        other_seen = {t["topic_id"] for t in topics if t["topic_id"] != density_topic["topic_id"]}
        with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": "test-usda-key", "USDA_FDC_OFFLINE": ""}, clear=False):
            with mock.patch.object(fetch_data.http_utils, "post_json", side_effect=fake_post_json) as live_post:
                live_payload = fetch_data.build_wednesday_usda_payload(
                    market_date="2026-12-30",
                    seen_ids=other_seen,
                )
        self.assertEqual(live_post.call_count, 1)
        self.assertEqual(captured_req["url"], "https://api.nal.usda.gov/fdc/v1/foods")
        self.assertEqual(captured_req["params"], {"api_key": "test-usda-key"})
        self.assertEqual(captured_req["json_body"]["fdcIds"], density_topic["candidate_fdc_ids"])
        self.assertEqual(live_payload["usda_meta"]["usda_mode"], "live_api_verified")
        self.assertEqual(live_payload["usda_meta"]["metric_mode"], "per_100kcal")
        self.assertEqual(live_payload["ranking_items"][0]["fdc_id"], 173424)
        self.assertEqual(live_payload["ranking_items"][0]["value"], 45.0)
        self.assertIn("173424", live_payload["source_ref"])
        self.assertNotIn("9999999", live_payload["source_ref"])

        # 5. Unset USDA_FDC_API_KEY attempts DEMO_KEY; on HTTP 429 rate-limit seamlessly falls back offline!
        demo_params: list[dict] = []

        def fake_rate_limited_post(url: str, *, params=None, **kwargs):
            demo_params.append(dict(params or {}))
            raise requests.HTTPError("429 Too Many Requests")

        with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": "", "USDA_FDC_OFFLINE": ""}, clear=False):
            with mock.patch.object(fetch_data.http_utils, "post_json", side_effect=fake_rate_limited_post):
                fb_payload = fetch_data.build_wednesday_usda_payload(
                    market_date="2026-12-30",
                    seen_ids=set(),
                )
        self.assertEqual(demo_params, [{"api_key": "DEMO_KEY"}])
        self.assertEqual(fb_payload["usda_meta"]["api_key_source"], "demo_key")
        self.assertEqual(fb_payload["usda_meta"]["usda_mode"], "curated_fallback_after_api_error")
        self.assertEqual(len(fb_payload["ranking_items"]), 5)
        self.assertEqual(fb_payload["quality_gate"]["status"], "pass")

    def test_friday_europe_pmc_filters_non_research_and_localizes_zero_key_and_llm(self) -> None:
        # Query must force HAS_ABSTRACT:Y and exclude Letter/Comment/Editorial/Erratum
        self.assertIn("HAS_ABSTRACT:Y", fetch_data.EUROPE_PMC_QUERY)
        for excluded in ("Letter", "Comment", "Editorial", "Erratum"):
            self.assertIn(excluded, fetch_data.EUROPE_PMC_QUERY)

        mock_response = {
            "hitCount": 8,
            "resultList": {
                "result": [
                    # 1. Already published PMID -> skip
                    {
                        "pmid": "40000001",
                        "title": "Already published Lancet sleep cohort",
                        "journalTitle": "Lancet",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Journal Article"]},
                        "abstractText": "OBJECTIVE: Long cohort study on sleep regularity and healthy longevity outcomes across 50,000 adults.",
                    },
                    # 2. Letter -> MUST filter out even if it has abstract & top journal
                    {
                        "pmid": "40000002",
                        "title": "Dietary fiber intake in clinical practice",
                        "journalTitle": "BMJ",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Letter", "Journal Article"]},
                        "abstractText": "We write in response to the recent dietary fiber article published in BMJ regarding observational endpoints in adults.",
                    },
                    # 3. Comment / Editorial -> MUST filter out
                    {
                        "pmid": "40000003",
                        "title": "Rethinking daily step counts for longevity",
                        "journalTitle": "The Lancet",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Comment", "Editorial"]},
                        "abstractText": "This editorial commentary discusses why daily step count benchmarks require updated public health messaging.",
                    },
                    # 4. Published Erratum / Correction -> MUST filter out
                    {
                        "pmid": "40000004",
                        "title": "Correction: Salt substitution and blood pressure",
                        "journalTitle": "JAMA",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Published Erratum"]},
                        "abstractText": "An author affiliation was misspelled in the original article published in JAMA earlier this year.",
                    },
                    # 5. Missing abstract -> MUST filter out
                    {
                        "pmid": "40000005",
                        "title": "Nutrition patterns and vascular aging",
                        "journalTitle": "NEJM",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Journal Article"]},
                        "abstractText": "",
                    },
                    # 6. Generic Journal Article (lower priority than RCT/cohort)
                    {
                        "pmid": "40000006",
                        "title": "Overview of hospital diet standards",
                        "journalTitle": "BMJ",
                        "pubYear": "2026",
                        "pubTypeList": {"pubType": ["Journal Article"]},
                        "abstractText": "Hospital meal services play a routine operational role in inpatient care across national facilities and clinics worldwide.",
                    },
                    # 7. High-quality Cohort Journal Article in JAMA -> MUST be prioritized and selected!
                    {
                        "pmid": "40000007",
                        "title": "Daily brisk walking cadence and incident hypertension in middle-aged adults",
                        "journalInfo": {"journal": {"title": "JAMA", "medlineAbbreviation": "JAMA"}},
                        "pubYear": "2026",
                        "firstPublicationDate": "2026-12-10",
                        "authorString": "Chen M, Brooks D, Kim S.",
                        "doi": "10.1001/jama.2026.10452",
                        "pubTypeList": {"pubType": ["Journal Article", "Observational Study"]},
                        "abstractText": (
                            "OBJECTIVE: To assess whether daily brisk walking cadence is linked with lower incident hypertension. "
                            "METHODS: Prospective cohort study of 64,200 adults followed for 7.5 years. "
                            "RESULTS: Walking at least 30 minutes daily at moderate cadence was associated with an 18% lower incidence of hypertension. "
                            "CONCLUSIONS: Accessible daily walking cadence provides measurable cardiometabolic benefits."
                        ),
                    },
                ]
            },
        }

        # Case A: Zero-LLM-key mode -> zero LLM POST calls, structured Chinese framing + concise bilingual metrics
        with mock.patch.dict(os.environ, CLEAN_LLM_ENV, clear=False):
            with mock.patch.object(fetch_data.http_utils, "get_json", return_value=mock_response) as get_mock:
                with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                    payload = fetch_data.build_friday_epmc_payload(
                        market_date="2027-01-01",
                        seen_ids={"pmid:40000001"},
                    )

        post_mock.assert_not_called()
        self.assertIn("HAS_ABSTRACT:Y", get_mock.call_args.kwargs["params"]["query"])
        self.assertEqual(payload["history_id"], "pmid:40000007")
        self.assertEqual(payload["study"]["journal"], "JAMA")
        self.assertEqual(payload["source_ref"], "JAMA 2026 · PMID:40000007")
        self.assertEqual(payload["epmc_meta"]["filtered_non_research_count"], 4)
        self.assertEqual(payload["epmc_meta"]["localization_mode"], "structured_zh_bilingual")
        # Must contain Chinese framing & extracted quantitative cues (64,200 & 7.5年 & 18%)
        self.assertTrue(fetch_data._has_cjk(payload["title_zh"]))
        self.assertTrue(fetch_data._has_cjk(payload["study"]["paper_title_zh"]))
        self.assertTrue(fetch_data._has_cjk(payload["study"]["summary_zh"]))
        self.assertIn("64,200", payload["study"]["summary_zh"])
        self.assertIn("18%", payload["study"]["summary_zh"])

        # Local inherited paid keys must not change Friday's rule-only result.
        with mock.patch.dict(os.environ, {**CLEAN_LLM_ENV, "LLM_API_KEY": "fixture",
                                          "OPENAI_API_KEY": "fixture"}):
            with mock.patch.object(fetch_data.http_utils, "get_json", return_value=mock_response):
                with mock.patch.object(fetch_data.http_utils, "post_json") as post:
                    local = fetch_data.build_friday_epmc_payload(
                        market_date="2027-01-01", seen_ids={"pmid:40000001"})
        post.assert_not_called()
        self.assertEqual(local["study"], payload["study"])

    def test_sunday_myhealthfinder_official_params_blacklist_55_plus_and_localization(self) -> None:
        # Built-in curated universal topic catalog must hold >= 55 topics and pass filter
        self.assertGreaterEqual(len(fetch_data.ODPHP_PRIORITY_TOPICS), 55)
        for tid, meta in fetch_data.ODPHP_PRIORITY_TOPICS.items():
            self.assertTrue(
                fetch_data.is_suitable_odphp_topic(tid, meta["title_zh"]),
                f"Curated topic {tid} should not be blacklisted",
            )

        # Build a realistic 65-item list mixing blacklisted US-insurance/violence topics + 60 valid universal topics
        blacklisted_items = [
            {"Id": "30567", "Title": "Get Your Medicare Wellness Visit Every Year", "Type": "Topic"},
            {"Id": "34799", "Title": "Find and Access Preventive Services", "Type": "Topic"},
            {"Id": "30589", "Title": "Choosing a Doctor: Quick Tips", "Type": "Topic"},
            {"Id": "30537", "Title": "Watch for Warning Signs of Relationship Violence", "Type": "Topic"},
            {"Id": "33303", "Title": "Talk with Your Doctor About Drug Misuse and Substance Use Disorder", "Type": "Topic"},
            {"Id": "99901", "Title": "How to Pick a Health Insurance Plan and Hotline", "Type": "Topic"},
        ]
        universal_items = [
            {"Id": tid, "Title": f"Preventive Topic {tid}", "Type": "Topic"}
            for tid in list(fetch_data.ODPHP_PRIORITY_TOPICS.keys())[:60]
        ]
        eligible, excluded_cnt = fetch_data.filter_odphp_topics(blacklisted_items + universal_items)
        self.assertEqual(excluded_cnt, len(blacklisted_items))
        self.assertGreaterEqual(len(eligible), 55)
        eligible_ids = {x["Id"] for x in eligible}
        for bad in ("30567", "34799", "30589", "30537", "33303", "99901"):
            self.assertNotIn(bad, eligible_ids)

        # Verify official API params (Type=topic, TopicId=<id>) and zero-key Chinese framing
        itemlist_resp = {
            "Result": {
                "Items": {
                    "Item": [
                        {"Id": "30567", "Title": "Get Your Medicare Wellness Visit Every Year", "Type": "Topic"},
                        {"Id": "30537", "Title": "Watch for Warning Signs of Relationship Violence", "Type": "Topic"},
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
                self.assertEqual(params, {"Type": "topic"})
                return itemlist_resp
            if "topicsearch.json" in url:
                self.assertEqual(params, {"TopicId": "533"})
                return detail_533_resp
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.dict(os.environ, CLEAN_LLM_ENV, clear=False):
            with mock.patch.object(fetch_data.http_utils, "get_json", side_effect=fake_get_json):
                with mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
                    payload = fetch_data.build_sunday_odphp_payload(
                        market_date="2027-01-03",
                        seen_ids={"odphp:25"},
                    )

        post_mock.assert_not_called()
        self.assertEqual(payload["slot"], "sun")
        self.assertEqual(payload["history_id"], "odphp:533")
        self.assertEqual(payload["source_name"], "NIH ODPHP")
        self.assertEqual(payload["source_ref"], "NIH ODPHP MyHealthfinder · Topic #533")
        self.assertEqual(payload["odphp_meta"]["filtered_out_count"], 2)
        self.assertEqual(payload["odphp_meta"]["dedup_skipped_count"], 1)
        self.assertEqual(payload["odphp_meta"]["localization_mode"], "structured_zh_bilingual")
        self.assertEqual(len(payload["checklist"]["actions"]), 3)
        for act in payload["checklist"]["actions"]:
            self.assertTrue(fetch_data._has_cjk(act["headline"]))
            self.assertTrue(fetch_data._has_cjk(act["detail"]))


class StructuredResearchDesignTests(unittest.TestCase):
    def test_nonrandomized_cohort_does_not_become_rct_or_age_as_followup(self):
        text = ("METHODS: Non-randomized prospective cohort of 1,500 participants aged 65 years. "
                "Participants were followed for 6 months. Randomized trials had previously been suggested.")
        design, _ = fetch_data._detect_study_design_zh(["Observational Study", "Journal Article"], text)
        self.assertNotIn("随机对照", design)
        cues = fetch_data._extract_quantitative_cues(text)
        self.assertIn("6 个月", cues["duration_zh"])
        self.assertNotIn("65", cues["duration_zh"])
        self.assertNotIn("duration_zh", fetch_data._extract_quantitative_cues("Participants aged 65 years."))
        design, _ = fetch_data._detect_study_design_zh([], "A nonrandomized cohort study of adults.")
        self.assertNotIn("随机对照", design)
        design, _ = fetch_data._detect_study_design_zh(["randomized controlled trial"], "Population-based sample")
        self.assertIn("随机对照", design)

    def test_friday_effect_metric_uses_only_current_findings(self):
        background = "<h4>Background</h4>Earlier studies enrolled 900 participants and reported a 32% lower event rate."
        methods = "<h4>Methods</h4>We enrolled 450 participants."
        for findings, expected in (
            ("The current trial found no clear difference between groups.", "no clear difference"),
            ("The intervention group had an 18% lower event rate.", "18% lower event rate"),
        ):
            with self.subTest(findings=findings):
                with mock.patch.object(fetch_data.http_utils, "post_json") as post:
                    study = fetch_data.localize_epmc_study_zh(
                        journal="JAMA", pub_year="2027", paper_title="Offline study fixture",
                        abstract_text=background + methods + "<h4>Findings</h4>" + findings
                        + "<h4>Interpretation</h4>The findings apply to this study population.",
                        pub_types=["Randomized Controlled Trial"], theme_zh="人群健康",
                        domain_guidance_zh="研究数据来自原论文。",
                    )
                post.assert_not_called()
                self.assertIn(expected, study["key_points"][1]["text"])
                self.assertNotIn("32%", study["summary_zh"])
                self.assertIn("450 名受试者", study["summary_zh"])
                self.assertNotIn("900", study["summary_zh"])
                self.assertNotIn("32%", study["key_points"][1]["text"])
                if "18%" in findings:
                    self.assertIn("18% lower event rate", study["summary_zh"])

        # Without a recognizable result section, don't invent an effect from
        # the introduction or from an arbitrary second sentence.
        study = fetch_data.localize_epmc_study_zh(
            journal="JAMA", pub_year="2027", paper_title="Offline study fixture",
            abstract_text="Earlier studies reported a 32% lower event rate. We enrolled 450 participants.",
            pub_types=["Randomized Controlled Trial"], theme_zh="人群健康",
            domain_guidance_zh="研究数据来自原论文。",
        )
        self.assertNotIn("32%", study["summary_zh"])
        self.assertEqual(study["key_points"][1]["text"], "研究结果详见原论文。")

    def test_html_structured_abstract_extracts_findings_conclusion_and_enrolled_sample(self):
        lancet_abstract = (
            "<h4>Background</h4>Gut microbiota composition might have a role in the pathogenesis of irritable bowel syndrome (IBS). "
            "We aimed to investigate the efficacy and safety of faecal microbiota transplantation in patients with IBS."
            "<h4>Methods</h4>In this parallel-group, randomised, double-blind, placebo-controlled, phase 3 trial, we enrolled men and women aged 18-65 years."
            "<h4>Findings</h4>Between May 5, 2021, and July 14, 2022, we assessed 2304 individuals for eligibility, "
            "and 450 participants were enrolled and randomly assigned to the intervention group (299) or placebo group (151). "
            "119 (40%) participants in the donor group and 57 (38%) in the placebo group showed an improvement of at least 75 points on the IBS-SSS at 90 days. "
            "The absolute difference was 1·9 percentage points (95% CI -8·1 to 12·0; p=0·76)."
            "<h4>Interpretation</h4>The trial did not show a clinical benefit of faecal microbiota transplantation in patients with IBS. "
            "These findings suggest that microbiota modulation alone might be insufficient for symptom improvement in IBS."
            "<h4>Funding</h4>KLINBEFORSK National Research Grant Programme."
        )
        article = {
            "pmid": "42785338",
            "title": "Faecal microbiota transplantation in irritable bowel syndrome (REFIT2): a randomised, double-blind, placebo-controlled, phase 3 trial.",
            "journalInfo": {"journal": {"title": "Lancet (London, England)", "medlineAbbreviation": "Lancet"}},
            "pubYear": "2027",
            "firstPublicationDate": "2026-09-24",
            "authorString": "Johnsen PH, Juul FE, Hoff DAL.",
            "doi": "10.1016/s0140-6736(26)01424-8",
            "pubTypeList": {"pubType": ["Clinical Trial, Phase III", "Randomized Controlled Trial", "Journal Article"]},
            "abstractText": lancet_abstract,
        }
        with mock.patch.dict(os.environ, CLEAN_LLM_ENV, clear=False), \
                mock.patch.object(fetch_data.http_utils, "post_json") as post_mock:
            payload = fetch_data.build_friday_epmc_payload(
                market_date="2027-01-01",
                seen_ids=set(),
                epmc_fetcher=lambda: [article],
            )
        post_mock.assert_not_called()
        study = payload["study"]
        # Must extract enrolled count (450), NOT eligibility screening count (2304).
        self.assertIn("450 名受试者", study["summary_zh"])
        self.assertNotIn("2304", study["summary_zh"])
        self.assertNotIn("2304", study["key_points"][0]["text"])
        # Core data point must extract Findings outcome rather than Background aim.
        self.assertNotIn("We aimed to investigate", study["key_points"][1]["text"])
        self.assertIn("95% CI", study["key_points"][1]["text"])
        # Conclusion must extract Interpretation without leaking Funding section.
        self.assertIn("did not show a clinical benefit", study["summary_zh"])
        self.assertIn("did not show a clinical benefit", study["key_points"][2]["text"])
        self.assertNotIn("KLINBEFORSK", study["summary_zh"])
        self.assertNotIn("KLINBEFORSK", study["key_points"][2]["text"])
        with tempfile.TemporaryDirectory() as tmp:
            generate_short.validate_cards(generate_short.render(payload, Path(tmp)))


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
                history_data=hist0,
                usda_api_key="",
            )
            self.assertEqual(p1["history_id"], "usda:meat_dairy_protein_top5")
            publish_fixture(fetch_data, p1, store, t0)

            # 500 days later: entry MUST still be retained permanently and skipped + nutrient/group rotated
            hist_future = fetch_data.load_history(store=store, now=t_future)
            self.assertIn("usda:meat_dairy_protein_top5", hist_future["entries"])
            self.assertTrue(hist_future["entries"]["usda:meat_dairy_protein_top5"].get("permanent"))
            self.assertEqual(hist_future["entries"]["usda:meat_dairy_protein_top5"]["meta"]["nutrient_number"], "203")

            p2 = fetch_data.build_wednesday_usda_payload(
                market_date="2028-05-14",
                seen_ids=fetch_data.seen_history_ids(hist_future),
                history_data=hist_future,
                usda_api_key="",
            )
            self.assertNotEqual(p2["history_id"], p1["history_id"])
            self.assertNotEqual(p2["usda_meta"]["nutrient_number"], p1["usda_meta"]["nutrient_number"])
            self.assertNotEqual(p2["usda_meta"]["food_group"], p1["usda_meta"]["food_group"])

            # Also verify Monday WHO (<CODE>:<slice>) & Friday PMID permanent records coexist in same file
            who_p = fetch_data.build_demo_payload(slot_arg="mon", now=t0)
            publish_fixture(fetch_data, who_p, store, t0)
            fri_p = fetch_data.build_demo_payload(slot_arg="fri", now=t0)
            publish_fixture(fetch_data, fri_p, store, t0)

            final_hist = fetch_data.load_history(store=store, now=t_future)
            self.assertIn("usda:meat_dairy_protein_top5", final_hist["entries"])
            self.assertIn("who:WHOSIS_000001:top5_high", final_hist["entries"])
            self.assertIn("pmid:39910428", final_hist["entries"])

    def test_cli_history_file_persists_permanent_dedup_locally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hist_path = root / "health-planet-history.json"
            out1 = root / "out1.json"
            out2 = root / "out2.json"

            with mock.patch.dict(os.environ, {"USDA_FDC_API_KEY": "", "USDA_FDC_OFFLINE": "1"}, clear=False):
                rc1 = fetch_data.main(
                    ["--slot", "wed", "--date", "2026-12-30", "--history-file", str(hist_path), "--output", str(out1)]
                )
                self.assertFalse(hist_path.exists())
                receipt = fetch_data.history_store.build_upload_receipt(
                    channel="health-planet", video_id="vid", market_date="2026-12-30")
                (root / "receipt.json").write_text(json.dumps(receipt))
                fetch_data.history_store.commit_after_upload(
                    "health-planet", receipt_path=root / "receipt.json",
                    pending_history_path=root / "pending_history.json",
                    pending_snapshot_path=root / "pending_snapshot.json",
                    history_file=hist_path, snapshot_file=root / "snapshots.json",
                )
                rc2 = fetch_data.main(
                    ["--slot", "wed", "--date", "2027-01-06", "--history-file", str(hist_path), "--output", str(out2)]
                )

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            d1 = json.loads(out1.read_text(encoding="utf-8"))
            d2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertNotEqual(d1["history_id"], d2["history_id"])
            self.assertNotEqual(d1["usda_meta"]["nutrient_number"], d2["usda_meta"]["nutrient_number"])
            self.assertNotEqual(d1["usda_meta"]["food_group"], d2["usda_meta"]["food_group"])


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

    def test_localized_medical_copy_still_fails_closed(self):
        for key, text in [("summary_zh", "保证根治"), ("headline", "无需就医")]:
            with self.subTest(key=key), self.assertRaises(fetch_data.ComplianceError):
                fetch_data.assert_localized_copy_compliant({key: text}, context="localized")

    def test_sunday_rule_only_with_inherited_paid_keys(self):
        rows = [{"headline": "Move", "detail": "Take a walk"}] * 3
        with mock.patch.dict(os.environ, {**CLEAN_LLM_ENV, "LLM_API_KEY": "fixture",
                                          "OPENAI_API_KEY": "fixture"}):
            with mock.patch.object(fetch_data.http_utils, "post_json") as post:
                result = fetch_data.localize_odphp_checklist_zh(topic_id="533", en_title="Test",
                    title_zh="测试", category_zh="体检", raw_actions=rows)
        post.assert_not_called()
        self.assertEqual(result["localization_mode"], "structured_zh_bilingual")

    def test_all_58_usda_topics_and_85_who_configs_pass_compliance(self) -> None:
        self.assertEqual(fetch_data.find_banned_medical_terms(fetch_data.WHO_INDICATORS), [])
        self.assertEqual(fetch_data.find_banned_medical_terms(fetch_data.ODPHP_PRIORITY_TOPICS), [])

        topics = fetch_data.load_usda_topics()
        self.assertGreaterEqual(len(topics), 52)
        seen: set[str] = set()
        for _ in range(len(topics)):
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

    def test_render_cards_passes_font_and_safe_area_checks_for_all_four_slots_plus_caution_and_density(self) -> None:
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

            # Verify Wednesday caution-metric assassin board & per-100kcal density board render cleanly
            caution_payload = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids={"usda:meat_dairy_protein_top5"},
                usda_api_key="",
            )
            self.assertTrue(caution_payload["is_caution_metric"])
            caution_cards = generate_short.render(caution_payload, root / "wed_caution")
            generate_short.validate_cards(caution_cards)

            density_payload = fetch_data.build_wednesday_usda_payload(
                market_date="2026-12-30",
                seen_ids={"usda:meat_dairy_protein_top5", "usda:assassin_condiment_sodium"},
                usda_api_key="",
            )
            self.assertEqual(density_payload["usda_meta"]["metric_mode"], "per_100kcal")
            density_cards = generate_short.render(density_payload, root / "wed_density")
            generate_short.validate_cards(density_cards)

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
                                youtube_upload, "update_upload_state_entry", return_value=({}, "sha-ok")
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
        for name in ("LLM_API_KEY", "OPENAI_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
            self.assertNotIn(name + ":", hp_wf)
        self.assertIn('DISABLE_LLM: "true"', hp_wf)
        self.assertIn('DISABLE_LLM_SUMMARIES: "true"', hp_wf)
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

    def test_only_exact_safety_advisories_pass_the_banned_terms_check(self):
        for text in ("切勿自行停药。", "食物不能替代药物治疗。", "Do not stop taking your medication."):
            self.assertFalse(fetch_data.find_banned_medical_terms(text))
        for text in ("可以自行停药。", "切勿自行停药。但是这款茶可替代药物。", "Do not stop taking your medication unless you take our tea."):
            self.assertTrue(fetch_data.find_banned_medical_terms(text))

    def test_pr3_who_microstate_filter_usda_food_cooldown_and_three_styles(self) -> None:
        # 1. WHO population threshold excludes microstates (e.g. MCO, NRU, SMR, COK) from dominating Top 5
        rows_with_microstates = list(_mock_who_rows("WHOSIS_000001", year=2023))
        for iso3, extreme_val in (("MCO", 92.5), ("SMR", 91.2), ("NRU", 90.8), ("COK", 90.1)):
            rows_with_microstates.append(
                {
                    "IndicatorCode": "WHOSIS_000001",
                    "SpatialDimType": "COUNTRY",
                    "SpatialDim": iso3,
                    "TimeDim": 2023,
                    "Dim1": "SEX_BTSX",
                    "Dim2": None,
                    "NumericValue": extreme_val,
                }
            )
        who_cfg = fetch_data.WHO_INDICATORS[0]
        extracted = fetch_data.extract_who_top5(who_cfg, rows_with_microstates)
        top5_codes = [item["code"] for item in extracted["ranking_items"]]
        self.assertEqual(top5_codes, ["JPN", "CHE", "KOR", "SGP", "ESP"])
        self.assertGreaterEqual(extracted["microstates_filtered"], 4)
        self.assertEqual(extracted["population_min_threshold"], fetch_data.WHO_MIN_POPULATION)

        # 2. USDA food cooldown prevents recently featured top foods from repeatedly dominating
        base_payload = fetch_data.build_wednesday_usda_payload(
            market_date="2026-12-23",
            seen_ids=set(),
            usda_api_key="",
        )
        first_top5 = [x["fdc_id"] for x in base_payload["ranking_items"]]
        _hid, meta, _msg = fetch_data.build_history_record_spec(base_payload)
        self.assertEqual(meta["top5_fdc_ids"], first_top5)

        # Feed top 2 foods into recent Wednesday history and run the same topic without seen_ids
        history_with_recent = {
            "entries": {
                "usda:prev_week_dummy": {
                    "recorded_at": "2026-12-23T19:00:00+00:00",
                    "permanent": True,
                    "meta": {
                        "slot": "wed",
                        "market_date": "2026-12-23",
                        "top5_fdc_ids": first_top5[:2],
                    },
                }
            }
        }
        cooled_payload = fetch_data.build_wednesday_usda_payload(
            market_date="2026-12-30",
            seen_ids=set(),
            history_data=history_with_recent,
            usda_api_key="",
        )
        second_top5 = [x["fdc_id"] for x in cooled_payload["ranking_items"]]
        takeaway = cooled_payload["takeaway_zh"]
        self.assertIn(cooled_payload["ranking_items"][0]["label_zh"], takeaway)
        self.assertIn(cooled_payload["ranking_items"][1]["value_label"], takeaway)
        self.assertNotIn(base_payload["ranking_items"][0]["label_zh"], takeaway)

        self.assertNotIn(first_top5[0], second_top5)
        self.assertNotIn(first_top5[1], second_top5)
        self.assertEqual(set(cooled_payload["usda_meta"]["cooldown_excluded_fdc_ids"]), set(first_top5[:2]))

        # 3. All 3 fresh natural themes render cleanly via STYLE_OVERRIDE
        with tempfile.TemporaryDirectory() as tmp:
            for override_val, expected_style in (
                ("1", "forest"),
                ("2", "ocean"),
                ("3", "oat"),
            ):
                with mock.patch.dict(os.environ, {"STYLE_OVERRIDE": override_val}, clear=False):
                    vm = generate_short.view_model(base_payload)
                    self.assertEqual(vm["style"], expected_style)
                    cards = generate_short.render(base_payload, Path(tmp) / expected_style)
                    generate_short.validate_cards(cards)


if __name__ == "__main__":
    unittest.main()
