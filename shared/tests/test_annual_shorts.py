import io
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

    @patch.object(drive, "metadata", return_value={"parents": ["p"], "name": "n", "mimeType": "text/plain"})
    @patch.object(drive, "drive")
    def test_child_requires_exactly_one_across_all_pages(self, get, meta):
        first = {"files": [], "nextPageToken": "t"}
        match = {"files": [{"id": "f"}]}
        get.side_effect = [first, match]
        self.assertEqual(drive.child("p", "n"), "f")
        self.assertEqual(get.call_args.kwargs["pageToken"], "t")
        for pages in [[dict(match, nextPageToken="t"), match], [first, first],
                      [dict(match, incompleteSearch=True)], [{"files": []}],
                      [{"files": [], "nextPageToken": str(n)} for n in range(8)]]:
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                get.side_effect = pages
                drive.child("p", "n")
        meta.assert_called_once_with("f")

    @patch.dict(os.environ, ACCESS_TOKEN="synthetic")
    @patch.object(drive, "sleep")
    @patch.object(drive.request, "build_opener")
    def test_get_retries_only_short_transient_responses(self, builder, sleep):
        from urllib.error import HTTPError
        op = builder.return_value.open
        def err(status, delay):
            return HTTPError("https://invalid.test", status, "fixture", {"Retry-After": delay}, io.BytesIO())
        op.side_effect = [err(503, "2"), io.BytesIO(b'{}')]
        self.assertEqual(drive.drive("fixture"), {})
        self.assertEqual(op.call_count, 2)
        sleep.assert_called_once_with(2)
        for status, delay, count in [(403, "0", 1), (404, "1", 1), (429, "60", 1),
                                     (503, "bad value", 1), (503, "1", 2)]:
            with self.subTest(status=status, delay=delay):
                op.reset_mock()
                op.side_effect = [err(status, delay) for _ in range(count)]
                with self.assertRaises(HTTPError):
                    drive.drive("fixture", alt="media")
                self.assertEqual(op.call_count, count)

    @patch.dict(os.environ, ACCESS_TOKEN="synthetic")
    @patch.object(drive, "sleep")
    @patch.object(drive.request, "build_opener")
    def test_timeout_get_is_retried_once_but_not_other_network_errors(self, builder, sleeper):
        op = builder.return_value.open
        op.side_effect = [drive.error.URLError(TimeoutError()), io.BytesIO(b"fixture")]
        self.assertEqual(drive.drive("fixture", alt="media"), b"fixture")
        sleeper.assert_called_once_with(1)
        op.reset_mock()
        op.side_effect = drive.error.URLError(ValueError("not a transient timeout"))
        with self.assertRaises(drive.error.URLError):
            drive.drive("fixture")
        self.assertEqual(op.call_count, 1)

    def test_full_ledger_validation_even_after_today(self):
        confirmed = dict(daily.identifiers(MATH, ROW), date_toronto=DAY,
                         status="confirmed", video_id="testvideo01")
        uploads = {"test:" + DAY: confirmed, "test:earlier": {"status": "pending"}}
        with self.assertRaisesRegex(RuntimeError, "Unresolved upload"):
            daily.available(uploads, DAY)

    def test_incomplete_receipt_on_same_date_does_not_silently_skip(self):
        record = dict(daily.identifiers(MATH, ROW), status="confirmed", video_id="testvideo01")
        with self.assertRaises(RuntimeError):
            daily.available({"test:" + DAY: record}, DAY)

    def test_actual_and_scheduled_days_each_block_a_repeat(self):
        next_day = "2027-01-02"
        uploads = {"test:" + DAY: dict(daily.identifiers(MATH, ROW),
                   date_toronto=next_day, status="confirmed", video_id="testvideo01")}
        for day in (DAY, next_day):
            self.assertIsNone(daily.available(uploads, day))
        self.assertIn(ROW["id"], daily.available(uploads, "2027-01-03"))

    def test_collision_with_old_channel_stops_before_any_remote_read(self):
        from shared import youtube_upload as api
        cid = "UC" + "x" * 22
        with patch.dict(os.environ, CHANNEL=MATH, ENABLED="yes", GITHUB_REF="refs/heads/main",
                        GITHUB_EVENT_NAME="workflow_dispatch", EXPECTED_YOUTUBE_CHANNEL_ID=cid,
                        ALL_CHANNEL_IDS=",".join([cid] + [""]*8 + [cid])), patch.object(api, "load_upload_state") as load:
            self.assertEqual(daily.cli(), 20)
            load.assert_not_called()

    def test_cli_returns_only_fixed_stage_for_private_errors(self):
        import contextlib
        def fail(stage):
            stage(22)
            raise RuntimeError("private-fixture")
        out = io.StringIO()
        with patch.object(daily, "main", side_effect=fail), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(daily.cli(), 22)
        self.assertEqual(out.getvalue(), "")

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
