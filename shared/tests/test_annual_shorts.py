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
    def test_workflow_single_channel_dispatch_matrix(self):
        import json
        import re
        workflow = (daily.ROOT / ".github/workflows/annual-shorts.yml").read_text()
        match = re.search(r"matrix: >-\s+\$\{\{ fromJSON\('(.*?)'\)\[inputs\.channel \|\| 'all'\]\s*\}\}", workflow, re.S)
        self.assertIsNotNone(match)
        matrix = json.loads(match.group(1))
        expected = {"careers-future": "CAREERS_FUTURE", "hard-math-decoded": "HARD_MATH_DECODED",
                    "human-stars": "HUMAN_STARS", "civilization-history": "CIVILIZATION_HISTORY"}
        self.assertEqual(set(matrix), {"all", *expected})
        self.assertEqual(matrix["all"]["include"],
                         [{"channel": channel, "prefix": prefix} for channel, prefix in expected.items()])
        for channel, prefix in expected.items():
            self.assertEqual(matrix[channel]["include"], [{"channel": channel, "prefix": prefix}])
        self.assertIn("default: all", workflow)
        self.assertIn("required: false", workflow)
        self.assertIn("inputs.channel == matrix.channel", workflow)
        self.assertEqual(workflow.count("if: env.ENABLED == 'yes'"), 5)
        publish_all = (daily.ROOT / ".github/workflows/publish-all.yml").read_text()
        self.assertIn('dispatch_workflow "annual-shorts.yml"', publish_all)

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

    def test_release_style_cycles_by_unique_confirmed_video(self):
        from datetime import timedelta

        start = datetime(2027, 1, 1)
        for channel in drive.CATALOGS:
            uploads = {}
            for i in range(365):
                # Skipped dates, including a year rollover, do not skip a style.
                day = (start + timedelta(days=2 * i)).date().isoformat()
                expected = str(1 + i % 6)
                self.assertEqual(daily.release_style(uploads), expected)
                self.assertEqual(daily.release_style(uploads), expected)
                uploads[f"{channel}:{day}"] = dict(
                    status="confirmed", video_id=f"v{i:010}", date_toronto=day)
            # A replayed receipt and an unresolved claim are not new deliveries.
            uploads["duplicate"] = next(iter(uploads.values()))
            uploads["pending"] = {"status": "pending"}
            self.assertEqual(daily.release_style(uploads), "6")

    def test_main_passes_release_order_style_to_all_four_renderers(self):
        from shared import youtube_upload as api

        cid = "UC" + "x" * 22
        for channel, (_, _, prefix) in drive.CATALOGS.items():
            with self.subTest(channel=channel):
                # The next selected catalog episode is intentionally not third.
                row = {"id": f"{prefix}2027-016", daily.SUBJECT[channel]: "Synthetic",
                       "date": DAY, "birth_date": "1900-01-01", "style": "1"}
                uploads = {}
                for i, day in enumerate(("2026-12-26", "2026-12-30")):
                    uploads[f"{channel}:{day}"] = dict(
                        status="confirmed", video_id=f"v{i:010}", date_toronto=day,
                        episode_id=f"{prefix}2027-00{i+1}", subject_id=f"old-{i}")
                uploads[f"{channel}:2026-12-27"] = next(iter(uploads.values()))
                with patch.dict(os.environ, CHANNEL=channel, ENABLED="yes",
                                GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                                EXPECTED_YOUTUBE_CHANNEL_ID=cid, ALL_CHANNEL_IDS=cid), \
                        patch.object(daily.history_store, "toronto_date_str", return_value=DAY), \
                        patch.object(api, "load_upload_state", return_value=({"uploads": uploads}, None)) as load, \
                        patch.object(drive, "catalog", return_value=("parent", [row])), \
                        patch.object(drive, "prepare", return_value="credit"), \
                        patch.object(daily, "render", return_value="video") as render, \
                        patch.object(daily, "deliver") as deliver:
                    daily.main()
                    load.assert_called_once_with(channel)
                    self.assertEqual(render.call_args.args[0], channel)
                    self.assertEqual(render.call_args.args[1], dict(row, style="3"))
                    self.assertEqual(row["style"], "1")
                    self.assertIs(deliver.call_args.args[3], row)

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

    def test_upload_diagnostic_codes_are_only_fixed_shell_messages(self):
        import json
        import subprocess
        from pathlib import Path
        from googleapiclient.errors import HttpError

        workflow = (Path(daily.ROOT) / ".github/workflows/annual-shorts.yml").read_text()
        shell = 'case "$status" in' + workflow.split('case "$status" in', 1)[1].split("          exit 1", 1)[0]
        for (status, reason), code in daily.UPLOAD_HTTP_CODES.items():
            with self.subTest(status=status, reason=reason):
                fixture = {"error": {"message": "PRIVATE-FIXTURE",
                                     "errors": [{"reason": reason or "PRIVATE-FIXTURE"}]}}
                exc = HttpError(Mock(status=status, reason="PRIVATE-FIXTURE"), json.dumps(fixture).encode())
                self.assertEqual(daily.upload_failure_code(exc), code)
                result = subprocess.run(["bash", "-c", "status=$1\n" + shell, "_", str(code)],
                                        check=True, text=True, capture_output=True)
                self.assertIn(f"upload (HTTP {status}; reason={reason or 'unclassified'})", result.stdout)
                self.assertNotIn("PRIVATE-FIXTURE", result.stdout + result.stderr)
        for code, label in [(26, "unknown exception"), (28, "network/transport"),
                            (29, "response verification"), (30, "OAuth refresh"),
                            (31, "unclassified HTTP error")]:
            result = subprocess.run(["bash", "-c", "status=$1\n" + shell, "_", str(code)],
                                    check=True, text=True, capture_output=True)
            self.assertIn(f"upload ({label})", result.stdout)

    def test_untrusted_upload_diagnostics_do_not_promote_ambiguous_reasons(self):
        from googleapiclient.errors import HttpError
        for payload in (b"{}",
                        b'{"error":{"errors":[{"reason":"quotaExceeded"},{"reason":"PRIVATE-FIXTURE"}]}}',
                        b'{"error":{"errors":[{"reason":["quotaExceeded"]}]}}',
                        b'{"error":{"errors":[{"reason":"quotaExceeded"},{}]}}',
                        b'{"error":{"errors":[{"reason":"quotaExceeded\\nPRIVATE-FIXTURE"}]}}',
                        b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}' + b" " * 131072,
                        b"not-json"):
            with self.subTest(payload=payload[:120]):
                exc = HttpError(Mock(status=403, reason="PRIVATE-FIXTURE"), b"{}")
                exc.content = payload
                self.assertEqual(daily.upload_failure_code(exc), daily.UPLOAD_HTTP_CODES[(403, None)])

    @patch.object(daily.history_store, "toronto_date_str", return_value=DAY)
    @patch.object(daily.state_sync, "update_json_file")
    def test_upload_diagnostic_preserves_claim_and_rollback_rules(self, reserve, clock):
        import contextlib
        from google.auth.exceptions import RefreshError, TransportError
        from googleapiclient.errors import HttpError
        from shared import youtube_upload

        def http(status, body):
            return HttpError(Mock(status=status, reason="PRIVATE-FIXTURE"), body)

        cases = [
            (http(400, b'{"error":{"errors":[{"reason":"uploadLimitExceeded"}]}}'),
             daily.UPLOAD_HTTP_CODES[(400, "uploadLimitExceeded")], True),
            (http(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'),
             daily.UPLOAD_HTTP_CODES[(403, "quotaExceeded")], True),
            (http(403, b'{"error":{"errors":[{"reason":"PRIVATE-FIXTURE"}]}}'),
             daily.UPLOAD_HTTP_CODES[(403, None)], False),
            (http(403, b'{"error":{"errors":[{"reason":"channelSuspended"}]}}'),
             daily.UPLOAD_HTTP_CODES[(403, "channelSuspended")], False),
            (http(503, b"{}"), daily.UPLOAD_HTTP_CODES[(503, None)], False),
            (TimeoutError("PRIVATE-FIXTURE"), daily.UPLOAD_NETWORK, False),
            (TransportError("PRIVATE-FIXTURE"), daily.UPLOAD_NETWORK, False),
            (RefreshError("PRIVATE-FIXTURE"), daily.UPLOAD_AUTH_REFRESH, False),
            (youtube_upload.UploadResponseVerificationError("PRIVATE-FIXTURE"), daily.UPLOAD_VERIFICATION, False),
            (RuntimeError("PRIVATE-FIXTURE"), 26, False),
            (None, daily.UPLOAD_VERIFICATION, False),  # Empty returned video ID.
        ]
        for exc, code, rollback in cases:
            with self.subTest(code=code, rollback=rollback):
                api = Mock()
                api.upload_video.side_effect = exc
                api.upload_video.return_value = ""
                api._is_definitive_pre_upload_rejection.side_effect = youtube_upload._is_definitive_pre_upload_rejection
                out = io.StringIO()
                def deliver(stage):
                    daily.deliver(api, MATH, DAY, ROW, "video", "", stage=stage)
                with patch.object(daily, "main", side_effect=deliver), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    self.assertEqual(daily.cli(), code)
                self.assertEqual(out.getvalue(), "")
                api.upload_video.assert_called_once()
                self.assertEqual(api.delete_upload_state_entry.call_count, int(rollback))
                api.update_upload_state_entry.assert_not_called()

        # A failed rollback must not erase the original, sanitized diagnostic.
        api = Mock()
        api.upload_video.side_effect = cases[0][0]
        api._is_definitive_pre_upload_rejection.return_value = True
        api.delete_upload_state_entry.side_effect = RuntimeError("PRIVATE-FIXTURE")
        with patch.object(daily, "main", side_effect=lambda stage: daily.deliver(
                api, MATH, DAY, ROW, "video", "", stage=stage)):
            self.assertEqual(daily.cli(), cases[0][1])
        api.update_upload_state_entry.assert_not_called()

    @patch("shared.youtube_upload.MediaFileUpload")
    def test_shared_uploader_flags_unverified_response(self, media):
        from pathlib import Path
        from shared import youtube_upload

        youtube = Mock()
        request = youtube.videos.return_value.insert.return_value
        for response in ([], {"snippet": "bad"}, {"snippet": {"channelId": "right"},
                          "status": {"privacyStatus": "public"}}):
            with self.subTest(response=response):
                request.next_chunk.return_value = (None, response)
                with self.assertRaises(youtube_upload.UploadResponseVerificationError):
                    youtube_upload.upload_video(youtube, Path("test.mp4"), "title", "description",
                                                "public", expected_channel_id="right")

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
