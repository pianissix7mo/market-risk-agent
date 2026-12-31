"""Offline regression tests for the read-only scheduler gate."""
from __future__ import annotations

import contextlib
import io
from datetime import datetime
from pathlib import Path
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import check_delivery

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[3]


class MarketDeliveryGateTests(unittest.TestCase):
    def setUp(self):
        self.read = patch.object(check_delivery, "load_upload_state")
        self.ledger = self.read.start()
        self.addCleanup(self.read.stop)
        self.uploads = {}
        self.ledger.return_value = ({"uploads": self.uploads}, "fixture-sha")

    def at(self, value):
        return check_delivery.should_run_for_session(datetime.fromisoformat(value).replace(tzinfo=ET))

    def confirm(self, session, prefix="finance", **kw):
        self.uploads[f"{prefix}:{session}"] = {
            "market_date": session,
            "state_channel": "market-risk",
            "status": "confirmed",
            "video_id": "ABCDEFgh123",
            **kw,
        }

    def test_successful_early_run_is_not_todays_delivery(self):
        # At 15:56 Tuesday the previous session is the relevant one.
        # After the close and the following morning, Tuesday has no claim.
        self.confirm("2026-12-28")
        self.assertFalse(self.at("2026-12-29T15:56"))
        self.assertTrue(self.at("2026-12-29T19:00"))
        self.assertTrue(self.at("2026-12-30T07:30"))
        self.confirm("2026-12-29")
        self.assertFalse(self.at("2026-12-29T19:00"))
        self.assertFalse(self.at("2026-12-30T07:30"))
        self.ledger.assert_called_with(channel="market-risk")

    def test_half_day_holiday_and_weekend_share_generator_calendar(self):
        self.confirm("2026-12-23")
        self.assertFalse(self.at("2026-12-24T12:59"))
        self.assertTrue(self.at("2026-12-24T13:00"))
        self.assertTrue(self.at("2026-12-25T19:00"))
        self.assertTrue(self.at("2026-12-27T12:00"))
        self.assertTrue(self.at("2026-12-28T07:30"))
        self.confirm("2026-12-24")
        self.assertFalse(self.at("2026-12-28T07:30"))

    def test_private_delivery_and_legacy_alias_do_not_duplicate(self):
        self.confirm("2026-12-29", prefix="market-risk", privacy="private")
        self.assertFalse(self.at("2026-12-29T19:00"))
        # Legacy entries may omit explicit market_date/state_channel fields.
        self.uploads = {"finance:2026-12-29": {"status": "confirmed", "video_id": "ABCDEFgh123"}}
        self.ledger.return_value = ({"uploads": self.uploads}, None)
        self.assertFalse(self.at("2026-12-30T07:30"))

    def test_pending_malformed_conflicting_or_read_failure_is_not_permission(self):
        self.confirm("2026-12-29", status="pending", video_id=None)
        with self.assertRaisesRegex(RuntimeError, "pending"):
            self.at("2026-12-29T19:00")
        for override in ({"video_id": ""}, {"market_date": "2026-12-28"}, {"state_channel": "daily-book"}):
            self.confirm("2026-12-29", **override)
            with self.assertRaisesRegex(RuntimeError, "Invalid"):
                self.at("2026-12-29T19:00")
        self.confirm("2026-12-29")
        self.confirm("2026-12-29", prefix="market-risk", video_id="DIFFERENT01")
        with self.assertRaisesRegex(RuntimeError, "Conflicting"):
            self.at("2026-12-29T19:00")
        self.ledger.side_effect = OSError("unavailable")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertNotEqual(check_delivery.main(), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Unable to check", err.getvalue())

    def test_cli_and_both_workflow_entry_points(self):
        for should_run in (True, False):
            with patch.object(check_delivery, "should_run_for_session", return_value=should_run):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(check_delivery.main(), 0)
                self.assertEqual(out.getvalue(), "should_run=" + str(should_run).lower() + "\n")
        for workflow in ("daily-risk.yml", "daily-risk-morning-recovery.yml"):
            source = (ROOT / ".github" / "workflows" / workflow).read_text()
            self.assertIn('python -u channels/market-risk/check_delivery.py >> "$GITHUB_OUTPUT"', source)
            self.assertNotIn("actions/workflows/daily-risk.yml/runs", source)
        source = (ROOT / ".github" / "workflows" / "daily-risk.yml").read_text()
        self.assertLess(source.index("Upload Short to YouTube"), source.index("Upload failure debug artifacts"))
        self.assertLess(source.index("Publish latest media to latest-media branch"), source.index("Upload failure debug artifacts"))


if __name__ == "__main__":
    unittest.main()
