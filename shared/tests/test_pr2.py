import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from shared import audio_pool, history_store as history, state_sync


class PublicationTests(unittest.TestCase):
    def test_toronto_ttl_expires_at_midnight_after_seven_cooldown_days(self):
        # Mar 7, 23:55 EST. Midnight on Mar 15 is already EDT.
        data = {"entries": {"event": {"recorded_at": "2026-03-08T04:55:00Z"}}}
        midnight = datetime.fromisoformat("2026-03-15T04:00:00+00:00")
        self.assertEqual(history.prune_entries(data, ttl_days=7, now=midnight-timedelta(seconds=1)), 0)
        self.assertEqual(history.prune_entries(data, ttl_days=7, now=midnight), 1)

    def test_only_fourteen_toronto_dates_survive(self):
        now = datetime.fromisoformat("2026-12-31T02:00:00+00:00")
        doc = {"snapshots": {f"2026-12-{n:02}": {} for n in range(1, 31)}}
        self.assertEqual(history.prune_snapshots(doc, now=now), 16)
        self.assertEqual(set(doc["snapshots"]), {f"2026-12-{n}" for n in range(17, 31)})

    def test_missing_invalid_and_dry_run_never_publish(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state_sync, "update_json_file") as write:
            root = Path(tmp)
            slug = "world-anomalies"
            receipt = root / "upload_receipt.json"
            day = "2026-12-30"
            h = history.stage_pending_history(root / "pending_history.json", channel=slug,
                                              item_ids=["event"], market_date=day)
            s = history.stage_pending_snapshot(root / "pending_snapshot.json", channel=slug,
                                               snapshot={"count": 1}, market_date=day)
            def commit(**kwargs):
                return history.commit_after_upload(slug, receipt_path=receipt,
                    pending_history_path=h, pending_snapshot_path=s, **kwargs)

            with self.assertRaises(FileNotFoundError):
                commit()
            valid = history.build_upload_receipt(channel=slug, video_id="vid", market_date=day)
            for changes in ({"status": "pending"}, {"video_id": ""}, {"video_id": 42},
                            {"channel": "other"}, {"state_channel": "other"},
                            {"market_date": "2026-12-29"}, {"uploaded_at": "bad"},
                            {"date_toronto": "invalid"}, {"date_toronto": "1999-01-01"}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    receipt.write_text(json.dumps(valid | changes))
                    commit()
            for field in ("channel", "video_id", "date_toronto", "uploaded_at", "status"):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    receipt.write_text(json.dumps({k: v for k, v in valid.items() if k != field}))
                    commit()
            receipt.write_text(json.dumps(valid))
            self.assertTrue(commit(dry_run=True)["dry_run"])
            with self.assertRaises(ValueError):
                commit(history_file=root / "local.json")
            write.assert_not_called()
            write.return_value = ({}, "sha")
            commit()
            self.assertEqual([call.args[0] for call in write.call_args_list],
                             [f"history/{slug}.json", f"snapshots/{slug}.json"])

    def test_audio_pool_fallback_and_avoid_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp)
            (pool / "README.txt").touch()
            self.assertEqual(audio_pool.pick_track(pool_dir=pool), audio_pool.FALLBACK_MUSIC_FILE)
            for name in ("one.MP3", "two.wav", "three.m4a", "four.aac"):
                (pool / name).touch()
            tracks = audio_pool.list_pool_tracks(pool)
            self.assertEqual(len(tracks), 4)
            with patch.object(audio_pool.random, "choice", side_effect=lambda values: values[0]) as choose:
                for last in tracks:
                    self.assertNotEqual(audio_pool.pick_track(pool_dir=pool, last_track=last), last)
                    self.assertEqual(set(choose.call_args.args[0]), set(tracks) - {last})

    def test_retryable_transport_statuses(self):
        for reason in ("HTTP 409", "HTTP 422", "HTTP 503", "Connection reset by peer", "timed out"):
            with self.subTest(reason=reason):
                self.assertTrue(state_sync.is_retryable_git_error(reason))
