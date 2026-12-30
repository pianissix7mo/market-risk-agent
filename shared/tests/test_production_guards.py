"""Offline regressions at the real publishing CLI and workflow boundaries."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock

from shared import history_store as history, state_sync, youtube_upload as uploader

ROOT = Path(__file__).resolve().parents[2]


class ProductionGuards(unittest.TestCase):
    def test_workflows_require_each_dedicated_binding_before_upload(self):
        stems = ('daily-risk', 'anime-atlas', 'daily-book', 'global-cities',
                 'health-planet', 'space-archive', 'tech-pol-odds', 'world-anomalies')
        for stem in stems:
            prefix = ('market-risk' if stem == 'daily-risk' else stem).replace('-', '_').upper()
            text = (ROOT / '.github/workflows' / f'{stem}.yml').read_text()
            with self.subTest(channel=stem):
                self.assertIn(f'YOUTUBE_REFRESH_TOKEN: ${{{{ secrets.{prefix}_REFRESH_TOKEN }}}}', text)
                self.assertIn(f'EXPECTED_YOUTUBE_CHANNEL_ID: ${{{{ vars.{prefix}_CHANNEL_ID }}}}', text)
                self.assertNotIn('secrets.YOUTUBE_REFRESH_TOKEN', text)
                self.assertNotIn('vars.EXPECTED_YOUTUBE_CHANNEL_ID', text)
                block = text.split('- name: Upload Short to YouTube', 1)[1].split('run: |\n', 1)[1]
                guard = block.split('          python -u shared/youtube_upload.py', 1)[0]
                for token, channel_id in (('', 'correct-id'), ('fake-token', '')):
                    env = {'PATH': os.environ['PATH'], 'YOUTUBE_REFRESH_TOKEN': token,
                           'EXPECTED_YOUTUBE_CHANNEL_ID': channel_id}
                    result = subprocess.run(['bash', '-c', guard], env=env,
                                            capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('Missing', result.stdout)
        stock = (ROOT / '.github/workflows/daily-risk.yml').read_text()
        self.assertIn("if: steps.publish.outputs.delivery_outcome == 'newly_uploaded'", stock)
        ai = (ROOT / '.github/workflows/ai-ranking.yml').read_text()
        self.assertIn('AI_RANKING_REFRESH_TOKEN: ${{ github.event_name != \'push\' && inputs.demo != true && secrets.AI_RANKING_REFRESH_TOKEN', ai)
        self.assertIn('AI_RANKING_CHANNEL_ID: ${{ vars.AI_RANKING_CHANNEL_ID }}', ai)
        self.assertNotIn('secrets.YOUTUBE_REFRESH_TOKEN', ai)

    def test_check_only_legacy_ledger_is_exactly_json_on_stdout(self):
        day = history.toronto_date_str()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'latest_data.json'
            data.write_text(json.dumps({'market_date': day}))
            stdout, stderr = io.StringIO(), io.StringIO()
            ledger = {'uploads': {f'finance:{day}': {'status': 'confirmed', 'video_id': 'fixture'}}}
            with patch.dict(os.environ, {}, clear=True), patch.object(state_sync, 'read_json_file', return_value=(ledger, None)), redirect_stdout(stdout), redirect_stderr(stderr):
                uploader.main(['--check-only', '--channel', 'market-risk', '--data-path', str(data)])
            self.assertEqual(json.loads(stdout.getvalue())['status'], 'confirmed')
            self.assertIn('loaded legacy', stderr.getvalue())
            legacy = {'status': 'confirmed', 'video_id': 'fixture',
                      'updated_at': '2026-12-29T21:30:00+00:00'}
            receipt = Path(tmp) / 'legacy_receipt.json'
            uploader._write_receipt(legacy, receipt, channel='market-risk',
                                    market_date='2026-12-29', delivery_outcome='already_confirmed')
            self.assertEqual(history.validate_upload_receipt(receipt, expected_channel='market-risk')['date_toronto'], '2026-12-29')
            self.assertFalse(history.commit_after_upload('market-risk', receipt_path=receipt)['history_committed'])
            with self.assertRaisesRegex(ValueError, 'no upload-bound'):
                history.commit_after_upload('market-risk', receipt_path=receipt, recover_confirmed=True)

    def test_confirmed_rerun_never_commits_new_topics_and_recovery_requires_exact_pending(self):
        day = history.toronto_date_str()
        channel = 'health-planet'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, media = root/'latest_data.json', root/'media'
            media.mkdir()
            data.write_text(json.dumps({'market_date': day}))
            (media/'Health Planet fixture.mp4').write_bytes(b'not a real video')
            (media/'title_description.txt').write_text('TITLE\nFixture #Shorts\n\nDESCRIPTION\nscore > 74 #Shorts')
            h, s, receipt = root/'pending_history.json', root/'pending_snapshot.json', root/'upload_receipt.json'
            def stage(topic):
                history.stage_pending_history(h, channel=channel, item_ids=[topic], permanent=True, market_date=day)
                history.stage_pending_snapshot(s, channel=channel, snapshot={'topic': topic}, market_date=day)
            stage('A-published')
            original_h, original_s = h.read_bytes(), s.read_bytes()
            state = {'uploads': {}}
            def save(key, entry, message, **kwargs):
                state['uploads'][key] = dict(entry)
                return state, 'fixture-sha'
            args = ['--channel', channel, '--data-path', str(data), '--media-dir', str(media),
                    '--video-glob', 'Health Planet *.mp4', '--receipt-path', str(receipt)]
            local_h, local_s = root/'committed_history.json', root/'committed_snapshot.json'
            commit_args = ['commit', '--channel', channel, '--receipt', str(receipt),
                           '--pending-history', str(h), '--pending-snapshot', str(s),
                           '--history-file', str(local_h), '--snapshot-file', str(local_s)]
            yt = Mock()
            yt.channels.return_value.list.return_value.execute.return_value = {'items': [{'id': 'fixture-channel'}]}
            with patch.dict(os.environ, {'EXPECTED_YOUTUBE_CHANNEL_ID':'fixture-channel'}, clear=True), patch.object(uploader, 'load_upload_state', return_value=(state, 'sha')), patch.object(uploader, 'update_upload_state_entry', side_effect=save), patch.object(uploader, 'inspect_short_format'), patch.object(uploader, 'build_youtube_client', return_value=yt), patch.object(uploader, 'upload_video', return_value='fixture-video') as upload, redirect_stdout(io.StringIO()):
                uploader.main(args)
                new_receipt = json.loads(receipt.read_text())
                self.assertEqual(new_receipt['delivery_outcome'], 'newly_uploaded')
                self.assertEqual(new_receipt['pending_sha256'], history.pending_payload_digests(history_path=h, snapshot_path=s))
                history.main(commit_args)
                before = (local_h.read_bytes(), local_s.read_bytes())
                stage('B-unpublished')
                uploader.main(args)
                self.assertEqual(json.loads(receipt.read_text())['delivery_outcome'], 'already_confirmed')
                history.main(commit_args)
                self.assertEqual((local_h.read_bytes(), local_s.read_bytes()), before)
                with self.assertRaisesRegex(ValueError, 'exact files'):
                    history.main(commit_args+['--recover-confirmed'])
                self.assertEqual((local_h.read_bytes(), local_s.read_bytes()), before)
                # An explicit recovery can replay only the exact original content; no live upload.
                h.write_bytes(original_h); s.write_bytes(original_s)
                history.main(commit_args+['--recover-confirmed'])
                self.assertEqual(set(json.loads(local_h.read_text())['entries']), {'A-published'})
                self.assertEqual(json.loads(local_s.read_text())['snapshots'][day]['data']['topic'], 'A-published')
                upload.assert_called_once()
                self.assertNotIn('>', upload.call_args.args[3])

    def test_metadata_constraints_fail_before_auth_or_pending_claim(self):
        day = history.toronto_date_str()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); data=root/'latest_data.json'; media=root/'media'; media.mkdir()
            data.write_text(json.dumps({'market_date':day}))
            (media/'Market Risk Monitor fixture.mp4').write_bytes(b'fixture')
            meta=media/'title_description.txt'
            meta.write_text('TITLE\n<Title> #Shorts\n\nDESCRIPTION\nscore > 70 #Shorts')
            title, desc=uploader.parse_metadata(meta)
            self.assertNotIn('<', title); self.assertNotIn('>', title+desc)
            with patch.object(uploader, 'inspect_short_format'), patch.object(uploader, 'load_upload_state', return_value=({'uploads':{}},None)), patch.object(uploader, 'build_youtube_client') as auth, patch.object(uploader, 'update_upload_state_entry') as save:
                for invalid in ('TITLE\n'+'X'*95+'\n\nDESCRIPTION\nBody', 'TITLE\nTitle #Shorts\n\nDESCRIPTION\n'+'中'*1700):
                    meta.write_text(invalid)
                    with self.assertRaisesRegex(ValueError, 'too long'):
                        uploader.main(['--data-path', str(data), '--media-dir', str(media)])
                auth.assert_not_called(); save.assert_not_called()
