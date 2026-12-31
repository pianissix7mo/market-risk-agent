"""Offline AI ledger state and manual recovery regressions."""
import base64
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import daily
import delivery
import recover

ENV = {'GH_TOKEN': 'fixture-gh-token', 'AA_API_KEY': 'fixture-aa-key',
       'GITHUB_REPOSITORY': 'fixture/fixture', 'GITHUB_ACTIONS': 'false'}
DAY = date(2026, 12, 28)
VID = 'ABCDEFgh123'


class FakeContents:
    """Minimal CAS store for exact GitHub Contents blob semantics."""
    def __init__(self):
        self.payload = None
        self.actions = []
        self.writes = []
        self.read_fail = False
        self.concurrent_payload = None

    def __call__(self, url, token, body=None, method=None, kind=None, timeout=None):
        if method != 'PUT':
            if self.read_fail:
                raise TimeoutError("fixture unavailable")
            if self.payload is None:
                raise delivery.HTTPError('fixture',404,'missing',{},None)
            return {'sha':delivery.blob_sha(self.payload), 'content':base64.b64encode(self.payload).decode()}
        data = json.loads(body)
        self.writes.append(body)
        action = self.actions.pop(0) if self.actions else 'ok'
        prior_sha = delivery.blob_sha(self.payload) if self.payload is not None else None
        if data.get('sha') != prior_sha:
            raise AssertionError("test received non-CAS update")
        if action == 'before':
            raise TimeoutError("fixture write not committed")
        if action == 'unreadable':
            self.read_fail = True
            raise TimeoutError("fixture unknown write")
        if action == 'conflict':
            self.payload = self.concurrent_payload
            raise delivery.HTTPError('fixture',409,'conflict',{},None)
        self.payload = base64.b64decode(data['content'])
        if action == 'after':
            raise TimeoutError("fixture committed, response lost")
        if action == 'malformed':
            return {}
        return {'content':{'sha':delivery.blob_sha(self.payload)}}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.remote = FakeContents()
        self.api = patch.object(delivery, 'api', side_effect=self.remote)
        self.api.start()
        self.addCleanup(self.api.stop)
        self.sleep = patch.object(delivery.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def test_exact_same_ciphertext_retry_and_accepted_lost_response(self):
        state = delivery.State()
        state.data = {'pending': {'date': str(DAY), 'claim_id': 'claim'}}
        self.remote.actions = ['before', 'after']
        state.save()
        self.assertEqual(len(self.remote.writes), 2)
        self.assertEqual(self.remote.writes[0], self.remote.writes[1])
        self.assertEqual(state.sha, delivery.blob_sha(self.remote.payload))
        self.assertEqual(delivery.State().data, state.data)
        # A malformed success response after commit is also read back safely.
        state.data['pending']['verified'] = True
        self.remote.actions = ['malformed']
        state.save()
        self.assertEqual(len(self.remote.writes), 3)
        self.assertEqual(delivery.State().data, state.data)

    def test_concurrent_state_never_overwritten_and_failed_read_never_retried(self):
        state = delivery.State()
        state.data = {'pending': {'date': str(DAY), 'claim_id': 'mine'}}
        self.remote.concurrent_payload = state.cipher.encrypt(b'{"pending":{"claim_id":"someone-else"}}')
        self.remote.actions = ['conflict']
        with self.assertRaisesRegex(RuntimeError,'Concurrent'):
            state.save()
        self.assertEqual(len(self.remote.writes), 1)
        self.assertEqual(self.remote.payload, self.remote.concurrent_payload)
        state = delivery.State()
        state.data['pending']['other'] = True
        self.remote.actions = ['unreadable']
        with self.assertRaisesRegex(RuntimeError,'Cannot verify'):
            state.save()
        self.assertEqual(len(self.remote.writes), 2)

    def test_daily_entry_does_not_upload_twice_after_commit_response_lost(self):
        state = delivery.State()
        self.remote.actions = ['ok','after']
        with patch.object(daily,'fetch',return_value=({}, [])), patch.object(
            daily,'select',return_value=({'t':1}, {'t':1,'v':'fixture'}, '')), patch.object(
            daily,'authorize',return_value='fake'), patch.object(daily,'render',return_value={
                'title':'fixture title', 'music_track':'fixture.mp3'}), patch.object(
            daily,'upload',return_value=VID) as upload:
            self.assertEqual(daily.run(DAY,state,'private'), 'Completed private')
            self.assertEqual(daily.run(DAY,delivery.State(),'private'), 'Already delivered')
        upload.assert_called_once()
        self.assertEqual(len(self.remote.writes), 2)
        self.assertEqual(delivery.State().data['sent'][str(DAY)], VID)

    def test_daily_entry_pending_stays_when_confirmation_cannot_commit(self):
        state = delivery.State()
        self.remote.actions = ['ok','before','before','before']
        with patch.object(daily,'fetch',return_value=({}, [])), patch.object(
            daily,'select',return_value=({'t':1}, {'t':1,'v':'fixture'}, '')), patch.object(
            daily,'authorize',return_value='fake'), patch.object(daily,'render',return_value={
                'title':'fixture title'}), patch.object(daily,'upload',return_value=VID) as upload:
            with self.assertRaisesRegex(RuntimeError,'exhausted'):
                daily.run(DAY,state,'private')
            with self.assertRaisesRegex(RuntimeError,'Uncertain upload'):
                daily.run(DAY,delivery.State(),'private')
        upload.assert_called_once()
        self.assertEqual(len(self.remote.writes), 4)
        self.assertTrue(delivery.State().data.get('pending'))
        self.assertNotIn('sent',delivery.State().data)

    def test_403_ambiguity_does_not_release_pending(self):
        def err(content):
            return delivery.HTTPError('fixture',403,'Forbidden',{},io.BytesIO(content))
        self.assertFalse(delivery.definitive_upload_rejection(err(b'<html>Forbidden</html>')))
        self.assertFalse(delivery.definitive_upload_rejection(err(b'{}')))
        self.assertFalse(delivery.definitive_upload_rejection(err(b'{"error":{"errors":[{"reason":"unknown"}]}}')))
        self.assertTrue(delivery.definitive_upload_rejection(err(b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')))


class RecoveryTests(unittest.TestCase):
    def test_private_recovery_and_ascii_id(self):
        store = Mock(data={'pending':{'date':str(DAY), 'mode':'private',
                                    'board':{'t':1}, 'music_track':'track.mp3'}})
        with patch.object(recover.history_store,'commit_after_upload') as commit:
            with self.assertRaisesRegex(ValueError, 'ASCII'):
                recover.recover(store, '中文中文中文中文中文中')
            store.save.assert_not_called()
            self.assertEqual(recover.recover(store,VID), 'Recovered confirmed upload')
            commit.assert_not_called()
        self.assertEqual(store.data['sent_modes'][str(DAY)], 'private')
        self.assertEqual(store.data['last_private_music'], {'date':str(DAY),'video_id':VID,'track':'track.mp3'})
        self.assertNotIn('pending',store.data)
        store.save.assert_called_once()

    def test_public_recovery_with_exact_receipt_and_snapshot_only(self):
        real_commit = recover.history_store.commit_after_upload
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = recover.history_store.stage_pending_snapshot(
                Path(tmp)/'pending_snapshot.json', channel='ai-ranking',
                snapshot={'market_date':str(DAY),'top5':[]}, market_date=str(DAY))
            digest = recover.history_store.pending_payload_digests(snapshot_path=snapshot)
            pending = {'date':str(DAY),'mode':'public','board':{'t':1},
                       'claim_id':'fixture-claim','pending_sha256':digest}
            receipt = daily.write_public_receipt(str(DAY),VID,pending,out_dir=Path(tmp))
            store = Mock(data={'pending':dict(pending)})
            def local_validation(*args, **kwargs):
                if kwargs.get('dry_run'):
                    return real_commit(*args, **kwargs)
                return {'snapshot_committed': True}
            with patch.object(recover.history_store,'commit_after_upload',side_effect=local_validation) as commit:
                original=receipt.read_text()
                doc=json.loads(original)
                doc['claim_id']='wrong-claim'
                receipt.write_text(json.dumps(doc))
                with self.assertRaisesRegex(ValueError,'exact confirmed'):
                    recover.recover(store,VID,receipt_path=receipt,snapshot_path=snapshot)
                store.save.assert_not_called()
                commit.assert_not_called()
                receipt.write_text(original)
                self.assertEqual(recover.recover(store,VID,receipt_path=receipt,snapshot_path=snapshot),
                                 'Recovered confirmed upload and verified public snapshot')
                self.assertEqual(store.data['sent_modes'][str(DAY)],'public')
                self.assertEqual(commit.call_count,2)
                # A subsequent verified snapshot-only retry is permitted even
                # after confirmation, but no unverifiable public reconstruction.
                self.assertEqual(recover.recover(store,VID,receipt_path=receipt,snapshot_path=snapshot),
                                 'Restored verified public snapshot')
                self.assertEqual(commit.call_count,4)

    def test_legacy_recovery_without_bound_artifact_never_guesses_snapshot(self):
        store = Mock(data={'pending':{'date':str(DAY),'mode':'public','board':{'t':1}}})
        with patch.object(recover.history_store,'commit_after_upload') as commit:
            self.assertEqual(recover.recover(store,VID), 'Recovered confirmed upload')
            commit.assert_not_called()
        self.assertEqual(store.data['sent_modes'][str(DAY)],'public')
        self.assertNotIn('last_public_claim',store.data)


if __name__ == '__main__':
    unittest.main()
