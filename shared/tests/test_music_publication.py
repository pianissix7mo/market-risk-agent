"""BGM state must only advance with actual, matching upload confirmation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from shared import audio_pool, history_store


class MusicPublicationTests(unittest.TestCase):
    def test_receipt_binding_privacy_and_no_roll_forward_on_rerun(self):
        now = datetime(2026, 12, 30, 15, tzinfo=timezone.utc)
        channel = "world-anomalies"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pending = root / "pending_snapshot.json"
            committed = root / "snapshots.json"
            receipt = root / "upload_receipt.json"
            history_store.stage_pending_snapshot(pending, channel=channel, snapshot={"sample": 1},
                                                 market_date="2026-12-30")
            history_store.stage_rendered_music(pending, channel=channel, market_date="2026-12-30", music_track="one.mp3")
            bound = history_store.pending_payload_digests(snapshot_path=pending)

            def write_receipt(privacy="public", outcome="newly_uploaded", digest=bound):
                receipt.write_text(json.dumps(history_store.build_upload_receipt(
                    channel=channel, video_id="fixture-video", market_date="2026-12-30",
                    date_toronto="2026-12-30", uploaded_at=now.isoformat(),
                    extra={"privacy": privacy, "delivery_outcome": outcome, "pending_sha256": digest})))
            def commit(**kwargs):
                return history_store.commit_after_upload(channel, receipt_path=receipt, pending_snapshot_path=pending,
                                                         snapshot_file=committed, now=now, **kwargs)
            write_receipt(privacy="private")
            self.assertFalse(commit()["snapshot_committed"])
            self.assertFalse(committed.exists())
            write_receipt()
            self.assertTrue(commit()["snapshot_committed"])
            original = committed.read_bytes()
            snapshots = json.loads(original)["snapshots"]
            self.assertEqual(history_store.last_published_music_track(channel, "2026-12-31", snapshots=snapshots), "one.mp3")
            self.assertIsNone(history_store.last_published_music_track(channel, "2026-12-31", privacy="private", snapshots=snapshots))
            self.assertIsNone(history_store.last_published_music_track(channel, "2026-12-30", snapshots=snapshots))

            # Fake file paths only: no media copied/generated/downloaded.
            pool = root / "pool"
            pool.mkdir()
            for name in ("one.mp3", "two.mp3"):
                (pool / name).touch()
            self.assertEqual(audio_pool.pick_track(pool_dir=pool, last_track="one.mp3").name, "two.mp3")
            history_store.stage_rendered_music(pending, channel=channel, market_date="2026-12-30", music_track="two.mp3")
            write_receipt(outcome="already_confirmed")
            self.assertFalse(commit()["snapshot_committed"])
            self.assertEqual(committed.read_bytes(), original)
            with self.assertRaisesRegex(ValueError, "exact files"):
                commit(recover_confirmed=True)
            write_receipt()
            with self.assertRaisesRegex(ValueError, "exact files"):
                commit()
            self.assertEqual(committed.read_bytes(), original)

    def test_rendered_track_rejects_wrong_channel_or_date_and_missing_pending(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pending_snapshot.json"
            kwargs = dict(channel="daily-book", market_date="2026-12-30", music_track="one.mp3")
            history_store.stage_rendered_music(path, **kwargs)
            self.assertFalse(path.exists())
            history_store.stage_pending_snapshot(path, channel="space-archive", snapshot={}, market_date="2026-12-30")
            with self.assertRaisesRegex(ValueError, "channel/date"):
                history_store.stage_rendered_music(path, **kwargs)

    def test_each_shared_renderer_main_forwards_last_track_and_stages_actual_selection(self):
        # Execute real CLI wiring in isolated module namespaces; use fake selection
        # and encoder result, not a real MP3 or upload. The channel suites separately
        # exercise actual rendering/layout/codec assertions.
        repo = Path(__file__).resolve().parents[2]
        script = r"""
import importlib, json, sys, tempfile
from pathlib import Path
from unittest import mock
from shared import history_store
channel = sys.argv[1]
mod = importlib.import_module("generate_daily_short" if channel == "market-risk" else "generate_short")
select = "ensure_music" if channel == "market-risk" else "resolve_music_file"
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    data_path = root / "latest_data.json"
    date = "2026-12-30"
    data_path.write_text(json.dumps({"market_date": date, "source_mode": "live", "slot": "mon", "kind": "fixture", "source_ref": "fixture-reference"}))
    pending = root / "pending_snapshot.json"
    history_store.stage_pending_snapshot(pending, channel=channel, snapshot={}, market_date=date)
    args = [mod.__file__, "--input", str(data_path), "--output-dir", str(root / "media")]
    chosen = root / "two.mp3"
    with mock.patch.object(sys,"argv",args), mock.patch.object(mod.history_store,"last_published_music_track",return_value="one.mp3") as last, mock.patch.object(mod, select, return_value=chosen) as pick, mock.patch.object(mod, "validate_cards"), mock.patch.object(mod, "build_video_with_music",return_value={"music_track":chosen.name}) as encode, mock.patch.object(mod,"build_title_description",return_value=("title","desc","TITLE\nTitle\nDESCRIPTION\nDesc")):
        if channel == "market-risk":
            with mock.patch.object(mod.generate_media,"render",return_value=[]):
                assert mod.main() == 0
        else:
            with mock.patch.object(mod,"validate_input_data"), mock.patch.object(mod,"render",return_value=[]):
                assert mod.main() == 0
        last.assert_called_once_with(channel,date,privacy="public")
        pick.assert_called_once_with(None,last_track="one.mp3")
        assert encode.call_args.kwargs["music_file"] == chosen
    assert json.loads(pending.read_text())["snapshot"] == {"music_track": "two.mp3", "music_privacy":"public"}
"""
        for channel in ("market-risk","world-anomalies","space-archive","global-cities",
                        "daily-book","anime-atlas","tech-pol-odds","health-planet"):
            with self.subTest(channel=channel):
                env = dict(os.environ, YOUTUBE_PRIVACY_STATUS="public")
                env["PYTHONPATH"] = os.pathsep.join([str(repo), str(repo/"channels"/channel), env.get("PYTHONPATH","")])
                result = subprocess.run([sys.executable,"-c",script,channel], env=env, cwd=repo,
                                        text=True,capture_output=True,timeout=20)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
