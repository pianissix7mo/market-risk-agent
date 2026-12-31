import unittest
from datetime import datetime
from unittest.mock import patch

import fetch_data as health


class Renewal(unittest.TestCase):
    def setUp(self):
        self.old = {"values": {"A": 100, "B": 80, "C": 60}}
        self.entries = {"test": {"date_toronto": "2027-01-01", "permanent": True,
                                 "meta": {"evidence": self.old}}}

    def test_exact_cooldown_and_legacy(self):
        fresh = {"values": {"A": 110, "B": 80, "C": 60}}
        self.assertFalse(health.eligible(self.entries, "test", "2027-12-31", fresh))
        self.assertTrue(health.eligible(self.entries, "test", "2028-01-01", fresh))
        self.assertFalse(health.eligible(self.entries, "test", "2029-01-01", self.old))
        self.entries["test"]["meta"].clear()
        self.assertFalse(health.eligible(self.entries, "test", "2029-01-01", fresh))

    def test_ranking_evidence(self):
        self.assertFalse(health.materially_changed(self.old, {"values": {"B": 80, "A": 101, "C": 60}}))
        self.assertTrue(health.materially_changed(self.old, {"values": {"A": 100, "D": 20, "E": 10}}))

    def test_source_change_not_copy_change(self):
        def terms(text):
            return {"terms": health.evidence_words(text)}
        old = terms("Alpha beta gamma delta epsilon zeta.")
        self.assertFalse(health.materially_changed(old, terms("ZETA alpha beta gamma delta EPSILON!")))
        self.assertTrue(health.materially_changed(old, terms("Alpha beta new study results and conclusions")))

    def test_stale_candidate_does_not_starve_next(self):
        stale = {"history_id": "test", "ranking_items": [
            {"code": k, "value": v} for k, v in self.old["values"].items()]}
        fresh = dict(stale, history_id="next")
        with patch.object(health, "build_wednesday_usda_payload", side_effect=[stale, fresh]):
            chosen = health.build_live_payload(slot_arg="wed", history_data={"entries": self.entries},
                                               now=datetime(2028, 1, 5, 19, tzinfo=health.CHANNEL_TZ))
            self.assertEqual(chosen["history_id"], "next")

    def test_all_slots_stage_nonempty_source_evidence(self):
        for slot in ("mon", "wed", "fri", "sun"):
            payload = health.build_demo_payload(slot_arg=slot)
            _, meta, _ = health.build_history_record_spec(payload)
            self.assertTrue(any(meta["evidence"].values()))
