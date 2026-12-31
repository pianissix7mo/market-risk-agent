import os
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from shared import annual_drive as drive, annual_shorts as daily

MATH = "hard-math-decoded"
ROW = {"id": "MATH2027-001", "question": "Synthetic question"}
DAY = "2027-01-01"


class Annual(unittest.TestCase):
    def test_toronto_and_order(self):
        utc = datetime.fromisoformat("2027-01-02T00:00:00+00:00")
        self.assertEqual(daily.history_store.toronto_date_str(utc), DAY)
        rows = [ROW, dict(ROW, id="other"), dict(ROW, id="new", question="Other")]
        self.assertIs(daily.choose(MATH, rows, {}, "2027-03-01"), ROW)
        uploads = {"test:" + DAY: dict(daily.identifiers(MATH, ROW), date_toronto=DAY,
                                       status="confirmed", video_id="test")}
        self.assertIsNone(daily.choose(MATH, rows, uploads, DAY))
        self.assertIs(daily.choose(MATH, rows, uploads, "2027-01-02"), rows[-1])
        birthday = dict(id="test", person_id="synthetic", date=DAY, birth_date="1900-01-01")
        self.assertIsNone(daily.choose("human-stars", [birthday], {}, "2027-01-02"))
        self.assertIs(daily.choose("human-stars", [birthday], {}, DAY), birthday)

    @patch.dict(os.environ, ROOT_ID="root")
    @patch.object(drive, "records")
    @patch.object(drive, "child", return_value="folder")
    @patch.object(drive, "metadata", return_value={"mimeType": drive.FOLDER})
    def test_audited_catalog_only(self, meta, child, records):
        records.return_value = [{"id": f"MATH2027-{n:03}"} for n in range(365, 0, -1)]
        self.assertEqual(drive.catalog(MATH)[1][0]["id"], ROW["id"])
        child.assert_called_with("folder", "Independent Audit", True)
        self.assertIn("AUDITED", records.call_args.args[1])
        records.return_value.pop()
        with self.assertRaises(ValueError):
            drive.catalog(MATH)

    @patch.object(drive, "drive")
    def test_missing_and_outside(self, get):
        get.return_value = {"files": []}
        with self.assertRaises(ValueError):
            drive.child("parent", "catalog")
        get.side_effect = [{"id": "a", "parents": ["other"], "mimeType": "image/jpeg", "trashed": False},
                           {"id": "other", "parents": [], "mimeType": drive.FOLDER, "trashed": False}]
        with self.assertRaises(ValueError):
            drive.asset("allowed", "a", "digest")
        self.assertFalse(any("alt" in call.kwargs for call in get.call_args_list))

    def test_racing_claims(self):
        pending = dict(daily.identifiers(MATH, ROW), claim_id="one", status="pending")
        state = daily.claim({"uploads": {}}, "test:" + DAY, pending)
        self.assertEqual(daily.claim(state, "test:" + DAY, pending), state)
        for day in [DAY, "2027-01-02"]:
            with self.assertRaises(RuntimeError):
                daily.claim(state, "test:" + day, dict(pending, claim_id="two"))

    @patch.object(daily.history_store, "toronto_date_str", return_value=DAY)
    @patch.object(daily.state_sync, "update_json_file")
    def test_upload_boundaries(self, reserve, clock):
        api = Mock()
        args = (api, MATH, DAY, ROW, "video", "")
        api.verify_expected_channel.side_effect = RuntimeError("wrong channel")
        with self.assertRaises(RuntimeError):
            daily.deliver(*args)
        reserve.assert_not_called()
        api.upload_video.assert_not_called()
        api.verify_expected_channel.side_effect = None
        api.upload_video.side_effect = TimeoutError()
        api._is_definitive_pre_upload_rejection.return_value = False
        with self.assertRaises(TimeoutError):
            daily.deliver(*args)
        api.delete_upload_state_entry.assert_not_called()
        api._is_definitive_pre_upload_rejection.return_value = True
        with self.assertRaises(TimeoutError):
            daily.deliver(*args)
        api.delete_upload_state_entry.assert_called_once()
        api.upload_video.side_effect = None
        api.upload_video.return_value = ""
        with self.assertRaises(RuntimeError):
            daily.deliver(*args)
        api.update_upload_state_entry.assert_not_called()
        api.upload_video.return_value = "testvideo01"
        daily.deliver(*args)
        entry = api.update_upload_state_entry.call_args.args[1]
        self.assertEqual(entry["status"], "confirmed")
        self.assertNotIn(ROW["question"], str(entry))

    def test_concurrent_local_git_updates(self):
        import subprocess
        import tempfile
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as remote:
            subprocess.run(["git", "init", "--bare", "-q", remote], check=True)

            def attempt(owner):
                pending = dict(daily.identifiers(MATH, ROW), claim_id=owner, status="pending")
                try:
                    daily.state_sync.update_json_file(
                        "state/test.json", lambda s: daily.claim(s, "test:" + DAY, pending),
                        "Test reservation", remote_url=remote, branch="upload-state",
                        default=lambda: {"uploads": {}}, sleep_min=0, sleep_max=0)
                except RuntimeError as error:
                    if "Unresolved upload" not in str(error):
                        raise
                    return False
                return True

            with ThreadPoolExecutor(2) as workers:
                self.assertEqual(sum(workers.map(attempt, ["one", "two"])), 1)
