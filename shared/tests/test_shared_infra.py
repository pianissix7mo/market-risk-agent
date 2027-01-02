from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import bind_youtube_channel, history_store, http_utils, state_sync, youtube_upload


def _completed(
    args: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _git_checked(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )


def _make_response(
    status_code: int = 200,
    *,
    text: str = "",
    json_data=None,
    headers: dict[str, str] | None = None,
    json_error: Exception | None = None,
) -> mock.Mock:
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.text = text
    resp.headers = headers or {}
    if json_error is not None:
        resp.json.side_effect = json_error
    elif json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = lambda: json.loads(text)

    def _raise_for_status() -> None:
        if status_code >= 400:
            raise requests.HTTPError(f"HTTP {status_code}", response=resp)

    resp.raise_for_status.side_effect = _raise_for_status
    return resp


class StateSyncUnitTests(unittest.TestCase):
    def test_push_with_rebase_retry_succeeds_on_first_attempt(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(state_sync.time, "sleep") as sleep_mock:
                state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(
            calls,
            [
                ["git", "fetch", "origin", "upload-state"],
                ["git", "rebase", "origin/upload-state"],
                ["git", "push", "origin", "HEAD:upload-state"],
            ],
        )
        sleep_mock.assert_not_called()

    def test_push_with_rebase_retry_retries_non_fast_forward_with_jittered_sleep(self) -> None:
        calls: list[list[str]] = []
        push_attempts = {"count": 0}

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "push"]:
                push_attempts["count"] += 1
                if push_attempts["count"] == 1:
                    return _completed(
                        cmd,
                        returncode=1,
                        stderr="! [rejected] HEAD -> upload-state (non-fast-forward)",
                    )
                if push_attempts["count"] == 2:
                    return _completed(
                        cmd,
                        returncode=1,
                        stderr="! [rejected] HEAD -> upload-state (fetch first)",
                    )
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(state_sync.random, "uniform", side_effect=[1.25, 3.1]) as rand_mock:
                with mock.patch.object(state_sync.time, "sleep") as sleep_mock:
                    state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(push_attempts["count"], 3)
        self.assertEqual(len(calls), 9)
        self.assertEqual(
            calls,
            [
                ["git", "fetch", "origin", "upload-state"],
                ["git", "rebase", "origin/upload-state"],
                ["git", "push", "origin", "HEAD:upload-state"],
            ]
            * 3,
        )
        self.assertEqual(rand_mock.call_args_list, [mock.call(1.0, 2.5), mock.call(2.0, 5.0)])
        self.assertEqual(sleep_mock.call_args_list, [mock.call(1.25), mock.call(3.1)])

    def test_push_with_rebase_retry_fails_closed_after_ten_attempts(self) -> None:
        push_count = {"count": 0}

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["git", "push"]:
                push_count["count"] += 1
                return _completed(
                    cmd,
                    returncode=1,
                    stderr="error: failed to push some refs\n! [rejected] HEAD -> upload-state (non-fast-forward)",
                )
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(state_sync.random, "uniform", return_value=2.0):
                with mock.patch.object(state_sync.time, "sleep") as sleep_mock:
                    with self.assertRaisesRegex(state_sync.StateSyncError, "after 10 attempts"):
                        state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(push_count["count"], 10)
        self.assertEqual(sleep_mock.call_count, 9)

    def test_push_with_rebase_retry_aborts_and_fails_closed_on_rebase_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
                return _completed(cmd, returncode=1, stderr="CONFLICT (content): Merge conflict in state/ch.json")
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(state_sync.time, "sleep") as sleep_mock:
                with self.assertRaisesRegex(state_sync.StateSyncError, "Rebase onto origin/upload-state failed"):
                    state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(
            calls,
            [
                ["git", "fetch", "origin", "upload-state"],
                ["git", "rebase", "origin/upload-state"],
                ["git", "rebase", "--abort"],
            ],
        )
        sleep_mock.assert_not_called()

    def test_push_with_rebase_retry_aborts_if_rebase_merge_dir_persists(self) -> None:
        calls: list[list[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            (repo_dir / ".git" / "rebase-merge").mkdir(parents=True)

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return _completed(cmd, returncode=0)

            with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
                with self.assertRaisesRegex(state_sync.StateSyncError, "failing closed"):
                    state_sync.push_with_rebase_retry(repo_dir, "upload-state")

        self.assertEqual(
            calls,
            [
                ["git", "fetch", "origin", "upload-state"],
                ["git", "rebase", "origin/upload-state"],
                ["git", "rebase", "--abort"],
            ],
        )

    def test_push_with_rebase_retry_does_not_retry_non_ff_auth_error(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "push"]:
                return _completed(cmd, returncode=128, stderr="remote: Permission to owner/repo.git denied (403)")
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            with mock.patch.object(state_sync.time, "sleep") as sleep_mock:
                with self.assertRaisesRegex(state_sync.StateSyncError, "non-retryable error"):
                    state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(len(calls), 3)
        sleep_mock.assert_not_called()

    def test_push_with_rebase_retry_bootstraps_when_remote_ref_missing(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "fetch"]:
                return _completed(cmd, returncode=128, stderr="fatal: couldn't find remote ref upload-state")
            return _completed(cmd, returncode=0)

        with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
            state_sync.push_with_rebase_retry(Path("/tmp/fake-repo"), "upload-state")

        self.assertEqual(
            calls,
            [
                ["git", "fetch", "origin", "upload-state"],
                ["git", "push", "origin", "HEAD:upload-state"],
            ],
        )

    def test_stage_and_commit_rejects_unexpected_staged_paths(self) -> None:
        calls: list[list[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return _completed(cmd, returncode=0, stdout="state/ch1.json\nstate/ch2.json\n")
                return _completed(cmd, returncode=0)

            with mock.patch.object(state_sync.subprocess, "run", side_effect=fake_run):
                with self.assertRaisesRegex(state_sync.StateSyncError, "unexpected paths"):
                    state_sync._stage_and_commit_single_path(
                        repo_dir, "state/ch1.json", {"ok": True}, "Update ch1"
                    )

        self.assertFalse(any(cmd[:2] == ["git", "commit"] for cmd in calls))

    def test_resolve_remote_and_auth_keeps_token_out_of_url_and_strips_git_dir(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_TOKEN": "ghs_secret_value",
                "GITHUB_SERVER_URL": "https://github.com",
                "GIT_DIR": "/should/be/removed",
                "GIT_WORK_TREE": "/also/removed",
            },
            clear=False,
        ):
            url, env = state_sync.resolve_remote_and_auth()

        self.assertEqual(url, "https://github.com/owner/repo.git")
        self.assertNotIn("ghs_secret_value", url)
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_WORK_TREE", env)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        expected_b64 = base64.b64encode(b"x-access-token:ghs_secret_value").decode("ascii")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], f"AUTHORIZATION: basic {expected_b64}")

    def test_path_and_channel_validation_rejects_traversal(self) -> None:
        self.assertEqual(state_sync.validate_channel_slug("market-risk"), "market-risk")
        self.assertEqual(state_sync.normalize_relpath("state/ch-1.json"), "state/ch-1.json")
        for bad_slug in ("", "../escape", "a/b", ".hidden", "has space"):
            with self.assertRaises(ValueError):
                state_sync.validate_channel_slug(bad_slug)
        for bad_path in ("", "/etc/passwd", "../state.json", "state/../secret.json", ".git/config", "a\\b.json"):
            with self.assertRaises(ValueError):
                state_sync.normalize_relpath(bad_path)


class StateSyncLocalGitIntegrationTests(unittest.TestCase):
    def _init_bare_with_legacy_upload_state(self, root: Path) -> Path:
        bare = root / "origin.git"
        bare.mkdir()
        _git_checked(["init", "--bare"], bare)

        seed = root / "seed"
        seed.mkdir()
        _git_checked(["init"], seed)
        _git_checked(["config", "user.name", "tester"], seed)
        _git_checked(["config", "user.email", "tester@example.com"], seed)
        _git_checked(["checkout", "--orphan", "upload-state"], seed)
        (seed / "upload_state.json").write_text(
            json.dumps({"version": 1, "uploads": {"finance:2026-12-23": {"status": "confirmed", "video_id": "old1"}}}),
            encoding="utf-8",
        )
        _git_checked(["add", "upload_state.json"], seed)
        _git_checked(["commit", "-m", "Legacy upload_state.json"], seed)
        _git_checked(["remote", "add", "origin", str(bare)], seed)
        _git_checked(["push", "origin", "HEAD:upload-state"], seed)
        return bare

    def test_concurrent_channel_commits_rebase_cleanly_and_preserve_legacy_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = self._init_bare_with_legacy_upload_state(root)

            # Fallback read loads root upload_state.json with sha=None before state/market-risk.json exists.
            legacy_data, legacy_sha = state_sync.read_json_file(
                "state/market-risk.json",
                branch="upload-state",
                fallback_rel_path="upload_state.json",
                remote_url=str(bare),
            )
            self.assertIsNone(legacy_sha)
            self.assertEqual(legacy_data["uploads"]["finance:2026-12-23"]["video_id"], "old1")

            # Prepare two independent working clones from the same base commit to force a real rebase.
            clone_a = root / "clone_a"
            clone_b = root / "clone_b"
            for clone, rel_path, payload in (
                (clone_a, "state/market-risk.json", {"version": 1, "uploads": {"finance:2026-12-30": {"status": "confirmed"}}}),
                (clone_b, "state/tech-pulse.json", {"version": 1, "uploads": {"tech-pulse:2026-12-30": {"status": "confirmed"}}}),
            ):
                clone.mkdir()
                state_sync._init_temp_repo(clone, str(bare))
                _git_checked(["fetch", "origin", "upload-state"], clone)
                _git_checked(["checkout", "-B", "upload-state", "origin/upload-state"], clone)
                self.assertTrue(
                    state_sync._stage_and_commit_single_path(clone, rel_path, payload, f"Update {rel_path}")
                )

            # Channel A pushes first; Channel B is now behind origin/upload-state and must rebase cleanly.
            state_sync.push_with_rebase_retry(clone_a, "upload-state")
            state_sync.push_with_rebase_retry(clone_b, "upload-state")

            # Verify all three files coexist untouched on origin/upload-state.
            mr_data, mr_sha = state_sync.read_json_file("state/market-risk.json", branch="upload-state", remote_url=str(bare))
            tp_data, tp_sha = state_sync.read_json_file("state/tech-pulse.json", branch="upload-state", remote_url=str(bare))
            root_legacy, _ = state_sync.read_json_file("upload_state.json", branch="upload-state", remote_url=str(bare))

            self.assertIsNotNone(mr_sha)
            self.assertIsNotNone(tp_sha)
            self.assertIn("finance:2026-12-30", mr_data["uploads"])
            self.assertIn("tech-pulse:2026-12-30", tp_data["uploads"])
            self.assertEqual(root_legacy["uploads"]["finance:2026-12-23"]["video_id"], "old1")

            # Verify every commit on upload-state modified only a single file.
            commits = _git_checked(["rev-list", "upload-state"], bare).stdout.splitlines()
            self.assertEqual(len(commits), 3)
            for sha in commits:
                changed = _git_checked(
                    ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha], bare
                ).stdout.splitlines()
                self.assertEqual(len(changed), 1, f"Commit {sha} touched multiple files: {changed}")

    def test_write_json_file_bootstraps_missing_branch_and_handles_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "empty.git"
            bare.mkdir()
            _git_checked(["init", "--bare"], bare)

            sha1 = state_sync.write_json_file(
                "state/new-channel.json",
                {"version": 1, "uploads": {"new-channel:2026-12-30": {"status": "pending"}}},
                "Init new-channel ledger",
                branch="upload-state",
                remote_url=str(bare),
            )
            sha2 = state_sync.write_json_file(
                "state/new-channel.json",
                {"version": 1, "uploads": {"new-channel:2026-12-30": {"status": "pending"}}},
                "No-op rewrite",
                branch="upload-state",
                remote_url=str(bare),
            )
            self.assertEqual(sha1, sha2)
            commits = _git_checked(["rev-list", "upload-state"], bare).stdout.splitlines()
            self.assertEqual(len(commits), 1)


class YouTubeChannelLockTests(unittest.TestCase):
    def _mock_youtube_client(self, items: list[dict] | None) -> mock.Mock:
        yt = mock.Mock()
        yt.channels.return_value.list.return_value.execute.return_value = {"items": items}
        return yt

    def test_verify_expected_channel_matches(self) -> None:
        yt = self._mock_youtube_client([{"id": "UC_EXPECTED_1234567890"}])
        with mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_EXPECTED_1234567890"}, clear=False):
            verified = youtube_upload.verify_expected_channel(yt)
        self.assertEqual(verified, "UC_EXPECTED_1234567890")
        yt.channels.return_value.list.assert_called_once_with(part="id", mine=True)

    def test_verify_expected_channel_mismatch_fails_closed(self) -> None:
        yt = self._mock_youtube_client([{"id": "UC_OTHER_CHANNEL_99999"}])
        with mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_EXPECTED_1234567890"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "channel ID mismatch"):
                youtube_upload.verify_expected_channel(yt)
        yt.channels.return_value.list.assert_called_once_with(part="id", mine=True)

    def test_verify_expected_channel_empty_or_multiple_items_fails_closed(self) -> None:
        for items in ([], None, [{"id": "UC_EXPECTED"}, {"id": "UC_SECOND"}]):
            yt = self._mock_youtube_client(items)
            with mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_EXPECTED"}, clear=False):
                with self.assertRaisesRegex(RuntimeError, "channel ID mismatch"):
                    youtube_upload.verify_expected_channel(yt)

    def test_verify_expected_channel_missing_or_conflicting_id_fails_closed(self):
        yt = self._mock_youtube_client([{"id": "UC_ANY"}])
        for env in ({}, {"EXPECTED_YOUTUBE_CHANNEL_ID": " "}, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_OTHER"}):
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(RuntimeError, "EXPECTED_YOUTUBE_CHANNEL_ID"):
                    youtube_upload.verify_expected_channel(yt, "UC_ANY")
        yt.channels.assert_not_called()

    @mock.patch.object(youtube_upload, "MediaFileUpload")
    def test_upload_response_must_match_verified_channel_and_privacy(self, media):
        yt = mock.Mock()
        request = yt.videos.return_value.insert.return_value
        for channel, privacy in [("other", "public"), ("right", "private"), (None, None), ("right", "public")]:
            response = {"id": "video", "snippet": {"channelId": channel}, "status": {"privacyStatus": privacy}}
            request.next_chunk.return_value = (None, response)
            args = (yt, Path("test.mp4"), "title", "description", "public")
            if channel == "right" and privacy == "public":
                self.assertEqual(youtube_upload.upload_video(*args, expected_channel_id="right"), "video")
            else:
                with self.assertRaisesRegex(RuntimeError, "channelId=.*privacyStatus="):
                    youtube_upload.upload_video(*args, expected_channel_id="right")

    def _prepare_upload_fixture(self, root: Path) -> tuple[Path, Path]:
        data_path = root / "latest_data.json"
        data_path.write_text(json.dumps({"market_date": "2026-12-30", "signals": {}, "trend": {}}), encoding="utf-8")
        media_dir = root / "media"
        media_dir.mkdir()
        (media_dir / "Market Risk Monitor 2026-12-30.mp4").write_bytes(b"fake-mp4")
        (media_dir / "title_description.txt").write_text(
            "TITLE\nDaily Short #Shorts\n\nDESCRIPTION\nBody #Shorts",
            encoding="utf-8",
        )
        return data_path, media_dir

    def test_main_blocks_pending_write_and_upload_on_channel_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path, media_dir = self._prepare_upload_fixture(Path(tmp))
            yt = self._mock_youtube_client([{"id": "UC_WRONG_CHANNEL"}])

            with mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_RIGHT_CHANNEL"}, clear=False):
                with mock.patch.object(youtube_upload, "inspect_short_format"):
                    with mock.patch.object(youtube_upload, "build_youtube_client", return_value=yt):
                        with mock.patch.object(
                            youtube_upload,
                            "load_upload_state",
                            return_value=({"version": 1, "uploads": {}}, None),
                        ):
                            with mock.patch.object(state_sync, "update_json_file") as save_mock:
                                with mock.patch.object(youtube_upload, "upload_video") as upload_mock:
                                    with self.assertRaisesRegex(RuntimeError, "channel ID mismatch"):
                                        youtube_upload.main(
                                            [
                                                "--channel",
                                                "channel-3",
                                                "--data-path",
                                                str(data_path),
                                                "--media-dir",
                                                str(media_dir),
                                            ]
                                        )

            save_mock.assert_not_called()
            upload_mock.assert_not_called()

    def test_main_verifies_channel_before_writing_pending_and_uploading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path, media_dir = self._prepare_upload_fixture(Path(tmp))
            events: list[str] = []

            yt = mock.Mock()

            def fake_execute():
                events.append("verify_channel")
                return {"items": [{"id": "UC_RIGHT_CHANNEL"}]}

            yt.channels.return_value.list.return_value.execute.side_effect = fake_execute

            def fake_save(path, updater, message, **kwargs):
                state = updater(None)
                status = state["uploads"]["channel-3:2026-12-30"]["status"]
                events.append(f"save:{status}")
                return state, f"sha-{status}"

            def fake_upload(*args, **kwargs):
                events.append("upload")
                return "vid-ok-123"

            with mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": "UC_RIGHT_CHANNEL"}, clear=False):
                with mock.patch.object(youtube_upload, "inspect_short_format"):
                    with mock.patch.object(youtube_upload, "build_youtube_client", return_value=yt):
                        with mock.patch.object(
                            youtube_upload,
                            "load_upload_state",
                            return_value=({"version": 1, "uploads": {}}, None),
                        ):
                            with mock.patch.object(state_sync, "update_json_file", side_effect=fake_save):
                                with mock.patch.object(youtube_upload, "upload_video", side_effect=fake_upload):
                                    youtube_upload.main(
                                        [
                                            "--channel",
                                            "channel-3",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                        ]
                                    )

            self.assertEqual(events, ["verify_channel", "save:pending", "upload", "save:confirmed"])

    def test_missing_expected_channel_stops_before_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path, media_dir = self._prepare_upload_fixture(Path(tmp))
            with (
                mock.patch.dict(os.environ, {"EXPECTED_YOUTUBE_CHANNEL_ID": ""}),
                mock.patch.object(youtube_upload, "inspect_short_format"),
                mock.patch.object(youtube_upload, "build_youtube_client"),
                mock.patch.object(youtube_upload, "load_upload_state", return_value=({"uploads": {}}, None)),
                mock.patch.object(state_sync, "update_json_file") as save,
                mock.patch.object(youtube_upload, "upload_video") as upload,
                self.assertRaisesRegex(RuntimeError, "EXPECTED_YOUTUBE_CHANNEL_ID"),
            ):
                youtube_upload.main(["--channel", "market-risk", "--data-path", str(data_path),
                                     "--media-dir", str(media_dir)])
            save.assert_not_called()
            upload.assert_not_called()

    def test_upload_state_mutates_only_target_key(self):
        key = "ch4:2026-12-30"
        confirmed = {"status": "confirmed", "video_id": "abc"}
        current = {"uploads": {"other": confirmed}}

        def update(path, updater, message, **kwargs):
            nonlocal current
            self.assertEqual(path, "state/ch4.json")
            self.assertIsNone(kwargs["fallback_rel_path"])
            current = updater(current)
            return current, "blob-sha-9"

        with mock.patch.object(state_sync, "update_json_file", side_effect=update):
            _, sha = youtube_upload.update_upload_state_entry(key, confirmed, "confirm", channel="ch4")
            self.assertEqual(sha, "blob-sha-9")
            youtube_upload.delete_upload_state_entry(key, "rollback", channel="ch4")
            with self.assertRaises(RuntimeError):
                youtube_upload.update_upload_state_entry(key, {"status": "pending"}, "claim", channel="ch4")
        self.assertEqual(current["uploads"], {"other": confirmed, key: confirmed})

    def test_build_credentials_omits_scopes_for_refresh_compatibility(self) -> None:
        fake_creds = mock.Mock()
        with mock.patch.dict(
            os.environ,
            {
                "YOUTUBE_REFRESH_TOKEN": "ref",
                "YOUTUBE_CLIENT_ID": "cid",
                "YOUTUBE_CLIENT_SECRET": "csec",
            },
            clear=False,
        ):
            with mock.patch.object(youtube_upload, "Credentials", return_value=fake_creds) as creds_cls:
                with mock.patch.object(youtube_upload, "Request", return_value="req-obj"):
                    result = youtube_upload.build_credentials()
        self.assertIs(result, fake_creds)
        self.assertIsNone(creds_cls.call_args.kwargs["scopes"])
        fake_creds.refresh.assert_called_once_with("req-obj")

    @mock.patch.object(youtube_upload, "MediaFileUpload")
    def test_upload_video_rejects_empty_or_non_string_video_id(self, _media) -> None:
        yt = mock.Mock()
        request = yt.videos.return_value.insert.return_value
        for bad_id in ("", "   ", None, 12345):
            request.next_chunk.return_value = (
                None,
                {"id": bad_id, "snippet": {"channelId": "UC_RIGHT"}, "status": {"privacyStatus": "public"}},
            )
            with self.assertRaisesRegex(youtube_upload.UploadResponseVerificationError, "valid video ID"):
                youtube_upload.upload_video(yt, Path("test.mp4"), "title", "desc", "public", expected_channel_id="UC_RIGHT")

    def test_definitive_pre_upload_rejection_fails_closed_on_malformed_403_payloads(self) -> None:
        def make_http_err(status: int, body: bytes) -> youtube_upload.HttpError:
            resp = mock.Mock()
            resp.status = status
            resp.reason = "Error"
            return youtube_upload.HttpError(resp, body)

        valid_403 = make_http_err(403, json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}]}}).encode())
        self.assertTrue(youtube_upload._is_definitive_pre_upload_rejection(valid_403))
        self.assertTrue(youtube_upload._is_definitive_pre_upload_rejection(make_http_err(400, b"{}")))
        self.assertTrue(youtube_upload._is_definitive_pre_upload_rejection(make_http_err(401, b"{}")))
        self.assertFalse(youtube_upload._is_definitive_pre_upload_rejection(make_http_err(500, b"{}")))

        for bad_body in (
            b"",
            b"<html>proxy 403</html>",
            json.dumps({"error": {"errors": []}}).encode(),
            json.dumps({"error": {"errors": "quotaExceeded"}}).encode(),
            json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}, {}]}}).encode(),
            json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}, {"reason": "unknownReason"}]}}).encode(),
            json.dumps({"error": {"errors": [{"reason": "   "}]}}).encode(),
            b"x" * 131073,
        ):
            self.assertFalse(
                youtube_upload._is_definitive_pre_upload_rejection(make_http_err(403, bad_body)),
                f"Expected fail-closed False for {bad_body[:60]!r}",
            )

    def test_malformed_or_incomplete_ledger_entries_fail_closed_in_check_and_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path, media_dir = self._prepare_upload_fixture(Path(tmp))
            bad_entries = [
                None,
                {"status": "confirmed", "video_id": ""},
                {"status": "confirmed", "video_id": "   "},
                {"status": "confirmed"},
                {"status": "failed"},
                {"status": ""},
                "corrupted-non-dict",
            ]
            for bad in bad_entries:
                ledger = {"version": 1, "uploads": {"daily-book:2026-12-30": bad}}
                with (
                    mock.patch.object(youtube_upload, "load_upload_state", return_value=(ledger, "sha")),
                    mock.patch.object(youtube_upload, "build_youtube_client") as auth,
                    mock.patch.object(youtube_upload, "upload_video") as upload,
                ):
                    with self.assertRaisesRegex(RuntimeError, "reconcil"):
                        youtube_upload.check_upload_ledger(data_path, channel="daily-book")
                    with self.assertRaisesRegex(RuntimeError, "reconcil"):
                        youtube_upload.main(
                            [
                                "--channel",
                                "daily-book",
                                "--data-path",
                                str(data_path),
                                "--media-dir",
                                str(media_dir),
                            ]
                        )
                    auth.assert_not_called()
                    upload.assert_not_called()

    def test_upload_ledger_distinguishes_absent_null_and_pending_keys(self) -> None:
        key = "daily-book:2026-12-30"
        pending = {"status": "pending", "claim_id": "old-claim", "run_id": "old-run"}
        claim = {"status": "pending", "claim_id": "new-claim"}
        with tempfile.TemporaryDirectory() as tmp:
            data_path, _ = self._prepare_upload_fixture(Path(tmp))
            with mock.patch.object(youtube_upload, "load_upload_state", return_value=({"uploads": {}}, "sha")):
                self.assertEqual(
                    youtube_upload.check_upload_ledger(data_path, channel="daily-book")["status"], "new"
                )
            with mock.patch.object(youtube_upload, "load_upload_state", return_value=({"uploads": {key: pending}}, "sha")):
                with self.assertRaisesRegex(RuntimeError, "pending"):
                    youtube_upload.check_upload_ledger(data_path, channel="daily-book")

        # A corrupt null may also appear during the atomic claim, after a
        # successful preflight read. It and a competing pending must survive.
        for value in (None, pending):
            state = {"uploads": {key: value}}
            def fake_update(path, updater, message, **kwargs):
                return updater(state), "sha"
            with mock.patch.object(state_sync, "update_json_file", side_effect=fake_update):
                with self.assertRaises(RuntimeError):
                    youtube_upload.update_upload_state_entry(
                        key, claim, "claim", channel="daily-book"
                    )
            self.assertIn(key, state["uploads"])
            self.assertEqual(state["uploads"][key], value)

    def test_delete_upload_state_entry_requires_nonempty_matching_claim_id_for_pending(self) -> None:
        key = "daily-book:2026-12-30"
        legacy_pending = {"uploads": {key: {"status": "pending"}}}
        owned_pending = {"uploads": {key: {"status": "pending", "claim_id": "claim-abc"}}}

        def run_delete(state_box: dict, claim_id: str | None) -> dict:
            def _update(_path, updater, _message, **_kwargs):
                updated = updater(state_box)
                state_box.clear()
                state_box.update(updated)
                return updated, "sha-1"

            with mock.patch.object(state_sync, "update_json_file", side_effect=_update):
                youtube_upload.delete_upload_state_entry(key, "rollback", channel="daily-book", claim_id=claim_id)
            return state_box

        with self.assertRaisesRegex(RuntimeError, "Refusing to roll back"):
            run_delete(dict(legacy_pending), None)
        with self.assertRaisesRegex(RuntimeError, "Refusing to roll back"):
            run_delete(dict(owned_pending), "")
        with self.assertRaisesRegex(RuntimeError, "Refusing to roll back"):
            run_delete(dict(owned_pending), "claim-other")

        cleaned = run_delete({"uploads": dict(owned_pending["uploads"])}, "claim-abc")
        self.assertNotIn(key, cleaned["uploads"])


class HttpUtilsTests(unittest.TestCase):
    def test_get_sends_polite_user_agent_and_timeout_and_preserves_custom_ua(self) -> None:
        ok = _make_response(200, text="hello")
        with mock.patch.object(http_utils.requests, "request", return_value=ok) as req_mock:
            resp = http_utils.get("https://example.com/feed", timeout=12.5)
        self.assertIs(resp, ok)
        kwargs = req_mock.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 12.5)
        self.assertEqual(kwargs["headers"]["User-Agent"], http_utils.DEFAULT_USER_AGENT)

        with mock.patch.object(http_utils.requests, "request", return_value=ok) as req_mock:
            http_utils.get("https://example.com/feed", headers={"user-agent": "CustomBot/2.0"})
        passed_headers = req_mock.call_args.kwargs["headers"]
        self.assertEqual(passed_headers, {"user-agent": "CustomBot/2.0"})

    def test_retries_429_5xx_and_network_errors_with_exponential_backoff(self) -> None:
        resp_429 = _make_response(429)
        resp_503 = _make_response(503)
        resp_ok = _make_response(200, json_data={"ok": True})

        with mock.patch.object(
            http_utils.requests,
            "request",
            side_effect=[requests.ConnectionError("dns blip"), resp_429, resp_503, resp_ok],
        ) as req_mock:
            with mock.patch.object(http_utils.time, "sleep") as sleep_mock:
                data = http_utils.get_json(
                    "https://api.example.com/items",
                    max_attempts=4,
                    backoff_seconds=1.0,
                    max_backoff_seconds=16.0,
                )

        self.assertEqual(data, {"ok": True})
        self.assertEqual(req_mock.call_count, 4)
        self.assertEqual(
            sleep_mock.call_args_list,
            [mock.call(1.0), mock.call(2.0), mock.call(4.0)],
        )

    def test_honors_numeric_retry_after_clamped_to_max_backoff(self) -> None:
        resp_429_short = _make_response(429, headers={"Retry-After": "3"})
        resp_429_long = _make_response(429, headers={"Retry-After": "999"})
        resp_ok = _make_response(200, text="ok")

        with mock.patch.object(
            http_utils.requests,
            "request",
            side_effect=[resp_429_short, resp_429_long, resp_ok],
        ):
            with mock.patch.object(http_utils.time, "sleep") as sleep_mock:
                text = http_utils.get_text(
                    "https://api.example.com/text",
                    max_attempts=3,
                    max_backoff_seconds=10.0,
                )

        self.assertEqual(text, "ok")
        self.assertEqual(sleep_mock.call_args_list, [mock.call(3.0), mock.call(10.0)])

    def test_does_not_retry_non_retryable_4xx_statuses(self) -> None:
        for status in (400, 401, 403, 404, 422):
            resp = _make_response(status)
            with mock.patch.object(http_utils.requests, "request", return_value=resp) as req_mock:
                with mock.patch.object(http_utils.time, "sleep") as sleep_mock:
                    with self.assertRaises(requests.HTTPError):
                        http_utils.get(f"https://api.example.com/{status}", max_attempts=4)
            self.assertEqual(req_mock.call_count, 1, f"HTTP {status} must not be retried")
            sleep_mock.assert_not_called()

    def test_exhausted_retries_raise_underlying_error(self) -> None:
        resp_502 = _make_response(502)
        with mock.patch.object(http_utils.requests, "request", return_value=resp_502) as req_mock:
            with mock.patch.object(http_utils.time, "sleep") as sleep_mock:
                with self.assertRaises(requests.HTTPError):
                    http_utils.get("https://api.example.com/bad", max_attempts=3)
        self.assertEqual(req_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

        with mock.patch.object(
            http_utils.requests, "request", side_effect=requests.Timeout("timed out")
        ) as req_mock:
            with mock.patch.object(http_utils.time, "sleep") as sleep_mock:
                with self.assertRaises(requests.Timeout):
                    http_utils.get("https://api.example.com/slow", max_attempts=3)
        self.assertEqual(req_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_get_text_get_json_post_json_and_invalid_json(self) -> None:
        text_resp = _make_response(200, text="你好世界")
        with mock.patch.object(http_utils.requests, "request", return_value=text_resp):
            self.assertEqual(http_utils.get_text("https://example.com/cn", encoding="utf-8"), "你好世界")
        self.assertEqual(text_resp.encoding, "utf-8")

        post_resp = _make_response(200, json_data={"saved": 1})
        with mock.patch.object(http_utils.requests, "request", return_value=post_resp) as req_mock:
            self.assertEqual(
                http_utils.post_json("https://example.com/submit", json_body={"x": 1}),
                {"saved": 1},
            )
        self.assertEqual(req_mock.call_args.args[0], "POST")
        self.assertEqual(req_mock.call_args.kwargs["json"], {"x": 1})

        bad_json = _make_response(200, text="not-json", json_error=ValueError("Expecting value"))
        with mock.patch.object(http_utils.requests, "request", return_value=bad_json):
            with self.assertRaisesRegex(ValueError, "Failed to parse JSON response"):
                http_utils.get_json("https://example.com/broken")


class HistoryStoreTests(unittest.TestCase):
    def test_history_file_path_and_validation(self) -> None:
        self.assertEqual(history_store.history_file_path("ai-news"), "history/ai-news.json")
        with self.assertRaises(ValueError):
            history_store.history_file_path("../bad")
        with self.assertRaises(ValueError):
            history_store.HistoryStore("ai-news", ttl_days=-1)

    def test_permanent_mode_never_prunes_old_entries(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        existing = {
            "version": 1,
            "channel": "science-facts",
            "updated_at": "2024-01-01T00:00:00+00:00",
            "entries": {
                "fact-001": {"recorded_at": "2024-01-01T00:00:00+00:00"},
            },
        }
        store = history_store.HistoryStore("science-facts", ttl_days=None)
        with mock.patch.object(state_sync, "read_json_file", return_value=(existing, "sha1")):
            loaded = store.load(now=now)
        self.assertIn("fact-001", loaded["entries"])
        self.assertTrue(store.contains("fact-001", data=loaded, now=now))

    def test_ttl_mode_prunes_expired_and_keeps_fresh_and_permanent_entries(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        existing = {
            "version": 1,
            "channel": "daily-news",
            "updated_at": "2026-12-29T12:00:00+00:00",
            "entries": {
                "expired-id": {"recorded_at": "2026-12-20T12:00:00+00:00"},
                "fresh-id": {"recorded_at": "2026-12-26T12:00:00+00:00"},
                "pinned-old-id": {"recorded_at": "2025-01-01T00:00:00+00:00", "permanent": True},
            },
        }
        store = history_store.HistoryStore("daily-news", ttl_days=7)
        with mock.patch.object(state_sync, "read_json_file", return_value=(existing, "sha1")):
            loaded = store.load(now=now)

        self.assertNotIn("expired-id", loaded["entries"])
        self.assertIn("fresh-id", loaded["entries"])
        self.assertIn("pinned-old-id", loaded["entries"])

        candidates = [
            {"id": "expired-id", "title": "Can repeat"},
            {"id": "fresh-id", "title": "Duplicate"},
            {"id": "pinned-old-id", "title": "Permanent"},
            {"id": "brand-new", "title": "New"},
        ]
        unseen = store.filter_unseen(candidates, key=lambda x: x["id"], data=existing, now=now)
        self.assertEqual([item["id"] for item in unseen], ["expired-id", "brand-new"])

    def test_record_invokes_state_sync_update_json_file_and_prunes_before_saving(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        captured: dict = {}

        def fake_update(rel_path, updater, message, **kwargs):
            captured["rel_path"] = rel_path
            captured["message"] = message
            captured["branch"] = kwargs["branch"]
            before = {
                "version": 1,
                "channel": "crypto-daily",
                "entries": {
                    "old-id": {"recorded_at": "2026-11-01T00:00:00+00:00"},
                    "recent-id": {"recorded_at": "2026-12-28T00:00:00+00:00"},
                },
            }
            updated = updater(before)
            return updated, "blob-sha-2"

        store = history_store.HistoryStore("crypto-daily", branch="upload-state", ttl_days=14)
        with mock.patch.object(state_sync, "update_json_file", side_effect=fake_update):
            updated = store.record(
                ["new-1", "new-2"],
                meta={"source": "rss"},
                meta_by_id={"new-1": {"title": "Headline 1"}},
                now=now,
            )

        self.assertEqual(captured["rel_path"], "history/crypto-daily.json")
        self.assertEqual(captured["branch"], "upload-state")
        self.assertNotIn("old-id", updated["entries"])
        self.assertIn("recent-id", updated["entries"])
        self.assertEqual(updated["entries"]["new-1"]["meta"], {"source": "rss", "title": "Headline 1"})
        self.assertEqual(updated["entries"]["new-2"]["meta"], {"source": "rss"})

        with self.assertRaises(ValueError):
            store.record(["  ", ""])

    def test_history_store_end_to_end_on_local_bare_repo_shares_upload_state_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            bare.mkdir()
            _git_checked(["init", "--bare"], bare)

            # Existing upload ledger for another channel on upload-state.
            state_sync.write_json_file(
                "state/market-risk.json",
                {"version": 1, "uploads": {"finance:2026-12-30": {"status": "confirmed"}}},
                "Write market-risk state",
                branch="upload-state",
                remote_url=str(bare),
            )

            t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
            t1 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

            store_a = history_store.HistoryStore("channel-a", ttl_days=10, remote_url=str(bare))
            store_b = history_store.HistoryStore("channel-b", ttl_days=None, remote_url=str(bare))

            store_a.record("topic-old", now=t0)
            store_a.record("topic-perm", permanent=True, now=t0)
            store_b.record("story-1", now=t0)

            # At t1 (19 days later), store_a prunes topic-old (>10d) but keeps topic-perm;
            # store_b (permanent mode) keeps story-1; state/market-risk.json remains untouched.
            store_a.record("topic-new", now=t1)
            self.assertEqual(store_a.seen_ids(now=t1), {"topic-perm", "topic-new"})
            self.assertEqual(store_b.seen_ids(now=t1), {"story-1"})

            mr_state, _ = state_sync.read_json_file(
                "state/market-risk.json", branch="upload-state", remote_url=str(bare)
            )
            self.assertIn("finance:2026-12-30", mr_state["uploads"])


class BindYouTubeChannelTests(unittest.TestCase):
    def test_prefix_and_secret_var_name_derivation(self) -> None:
        self.assertEqual(
            bind_youtube_channel.secret_and_var_names("tech-pol-odds"),
            ("TECH_POL_ODDS", "TECH_POL_ODDS_REFRESH_TOKEN", "TECH_POL_ODDS_CHANNEL_ID"),
        )
        self.assertEqual(
            bind_youtube_channel.secret_and_var_names("tech-pol-odds", prefix_override="custom_ch"),
            ("CUSTOM_CH", "CUSTOM_CH_REFRESH_TOKEN", "CUSTOM_CH_CHANNEL_ID"),
        )
        for bad in ("", "---", "123bad"):
            with self.assertRaises(ValueError):
                bind_youtube_channel.derive_prefix(bad)

    def test_load_client_credentials_from_installed_and_web_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "desktop.json"
            p1.write_text(
                json.dumps({"installed": {"client_id": "cid-1", "client_secret": "csec-1"}}),
                encoding="utf-8",
            )
            self.assertEqual(bind_youtube_channel.load_client_credentials_from_file(p1), ("cid-1", "csec-1"))

            p2 = Path(tmp) / "web.json"
            p2.write_text(
                json.dumps({"web": {"client_id": "cid-2", "client_secret": "csec-2"}}),
                encoding="utf-8",
            )
            self.assertEqual(bind_youtube_channel.load_client_credentials_from_file(p2), ("cid-2", "csec-2"))

    def test_build_auth_url_includes_pkce_offline_consent_select_account_and_scopes(self) -> None:
        verifier, challenge = bind_youtube_channel.generate_pkce_pair()
        self.assertTrue(len(verifier) >= 43)
        self.assertNotEqual(verifier, challenge)
        url = bind_youtube_channel.build_auth_url(
            "cid-shared",
            "http://127.0.0.1:45678/callback",
            state="st-123",
            code_challenge=challenge,
        )
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent+select_account", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("youtube.upload", url)
        self.assertIn("youtube.readonly", url)
        self.assertIn("state=st-123", url)

    def test_fetch_authenticated_channel_parses_single_channel_and_fails_closed_otherwise(self) -> None:
        valid_cid = "UC" + "A" * 22

        class _FakeResp:
            def __init__(self, body: dict):
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        good_payload = {
            "items": [
                {"id": valid_cid, "snippet": {"title": "科技政经吐槽局", "customUrl": "@techpolodds"}}
            ]
        }
        with mock.patch.object(bind_youtube_channel, "urlopen", return_value=_FakeResp(good_payload)):
            info = bind_youtube_channel.fetch_authenticated_channel("tok-123")
        self.assertEqual(info, {"id": valid_cid, "title": "科技政经吐槽局", "custom_url": "@techpolodds"})

        for bad_payload in ({"items": []}, {"items": [{"id": valid_cid}, {"id": valid_cid}]}):
            with mock.patch.object(bind_youtube_channel, "urlopen", return_value=_FakeResp(bad_payload)):
                with self.assertRaisesRegex(RuntimeError, "Expected exactly 1 YouTube channel"):
                    bind_youtube_channel.fetch_authenticated_channel("tok-123")

    def test_write_to_github_passes_secrets_via_stdin_never_argv(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("input")))
            return _completed(cmd, returncode=0)

        with mock.patch.object(bind_youtube_channel.subprocess, "run", side_effect=fake_run):
            bind_youtube_channel.write_to_github(
                repo="owner/repo",
                secret_name="TECH_POL_ODDS_REFRESH_TOKEN",
                refresh_token="1//super-secret-refresh-token",
                var_name="TECH_POL_ODDS_CHANNEL_ID",
                channel_id="UC" + "B" * 22,
                shared_client=("shared-cid", "shared-csec"),
            )

        self.assertEqual(len(calls), 4)
        for cmd, stdin_val in calls[:3]:
            self.assertEqual(cmd[:3], ["gh", "secret", "set"])
            self.assertNotIn("1//super-secret-refresh-token", cmd)
            self.assertNotIn("shared-csec", cmd)
            self.assertTrue(stdin_val)
        self.assertEqual(
            calls[2],
            (["gh", "secret", "set", "TECH_POL_ODDS_REFRESH_TOKEN", "--repo", "owner/repo"], "1//super-secret-refresh-token"),
        )
        self.assertEqual(
            calls[3][0],
            ["gh", "variable", "set", "TECH_POL_ODDS_CHANNEL_ID", "--repo", "owner/repo", "--body", "UC" + "B" * 22],
        )

    def test_main_confirmation_writes_on_yes_and_aborts_on_no(self) -> None:
        valid_cid = "UC" + "C" * 22
        with mock.patch.object(bind_youtube_channel, "ensure_gh_authenticated"):
            with mock.patch.object(bind_youtube_channel, "resolve_github_repo", return_value="owner/repo"):
                with mock.patch.object(
                    bind_youtube_channel,
                    "wait_for_oauth_callback",
                    return_value=("auth-code", "http://127.0.0.1:9999/callback", "verifier-1"),
                ):
                    with mock.patch.object(
                        bind_youtube_channel,
                        "exchange_code_for_tokens",
                        return_value={"access_token": "acc-1", "refresh_token": "ref-1"},
                    ):
                        with mock.patch.object(
                            bind_youtube_channel,
                            "fetch_authenticated_channel",
                            return_value={"id": valid_cid, "title": "科技政经吐槽局", "custom_url": "@tpo"},
                        ):
                            with mock.patch.object(bind_youtube_channel, "write_to_github") as write_mock:
                                rc_cancel = bind_youtube_channel.main(
                                    ["tech-pol-odds", "--client-id", "cid", "--client-secret", "csec"],
                                    prompt_input=lambda _p: "n",
                                )
                                self.assertEqual(rc_cancel, 1)
                                write_mock.assert_not_called()

                                rc_ok = bind_youtube_channel.main(
                                    ["tech-pol-odds", "--client-id", "cid", "--client-secret", "csec"],
                                    prompt_input=lambda _p: "y",
                                )
                                self.assertEqual(rc_ok, 0)
                                write_mock.assert_called_once_with(
                                    repo="owner/repo",
                                    secret_name="TECH_POL_ODDS_REFRESH_TOKEN",
                                    refresh_token="ref-1",
                                    var_name="TECH_POL_ODDS_CHANNEL_ID",
                                    channel_id=valid_cid,
                                    shared_client=None,
                                )


if __name__ == "__main__":
    unittest.main()

