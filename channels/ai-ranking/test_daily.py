import unittest, os, json, tempfile
from datetime import date,timedelta
from unittest.mock import Mock,patch
import daily,delivery
from boards import board,select,OPEN
from render import cards
M={'intelligence_index_version':'5.1'}
D=date(2026,12,28)
def fixture():
    return [dict(id=str(i),name=n,model_creator={'name':'DeepSeek'},evaluations={'artificial_analysis_intelligence_index':90-i},performance_v3={'mean_output_tokens_per_second':100+i},pricing={'price_1m_input_tokens':2+i,'price_1m_output_tokens':6},elo=1100+i) for i,n in enumerate(sorted(OPEN)[:9])]
@patch.dict(os.environ,GITHUB_ACTIONS='false')
class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(tmp.name)
        env = patch.dict(os.environ, GH_TOKEN='', GITHUB_TOKEN='')
        env.start()
        self.addCleanup(env.stop)

    def test_week(self):
        for i in range(7):
            get=Mock(return_value=({},fixture()))
            main,b,news=select(D+timedelta(days=i),M,fixture(),None,get)
            self.assertEqual(b['t'],i)
            self.assertFalse(news)
            if i==3: self.assertEqual(b['rows'][0]['c'],2.8)
            if i==1: self.assertEqual(b['rows'][0]['s'],108)
            if i>=5: self.assertEqual(b['rows'][0]['s'],1108)
            cards(b,str(D),'',True)
    def test_short(self):
        with self.assertRaises(ValueError): board(0,M,fixture()[:4])
    def test_tie(self):
        rows=fixture()
        rows[1]['evaluations']=rows[0]['evaluations']
        self.assertEqual([r['rank'] for r in board(0,M,rows)['rows'][:3]],[1,1,3])
    def test_override(self):
        old=board(0,M,fixture())
        r=fixture()
        r[1]['evaluations']['artificial_analysis_intelligence_index']=94
        self.assertEqual(select(D+timedelta(days=1),M,r,old)[1]['t'],0)
        old['v']='4'
        self.assertEqual(select(D+timedelta(days=1),M,r,old)[1]['t'],1)
    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render')
    def test_preview(self,render,fetch):
        store=Mock(data={})
        daily.run(D,store,'preview')
        self.assertEqual(daily.run(D+timedelta(days=7),store,'preview'),'Unchanged')
        render.assert_called_once()
    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render')
    @patch('daily.authorize')
    @patch('daily.upload',side_effect=TimeoutError)
    def test_uncertain(self,upload,authorize,render,fetch):
        # Match the production renderer contract; metadata normalization now
        # handles actual text rather than a chain of MagicMock attributes.
        render.return_value = {"title": "Fixture title", "description": "Fixture description"}
        store=Mock(data={})
        with self.assertRaises(TimeoutError): daily.run(D,store,'private')
        with self.assertRaises(RuntimeError): daily.run(D,store,'private')
        upload.assert_called_once()
    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render')
    @patch('daily.authorize',return_value='token')
    @patch('daily.upload')
    def test_clean_title_and_rollback(self,upload,authorize,render,fetch):
        for code in (400,401,403,500):
            store=Mock(data={})
            render.return_value={'title':'<榜>'+'单'*110}
            upload.side_effect=delivery.HTTPError('url',code,'rejected',{},None)
            with self.assertRaises(delivery.HTTPError): daily.run(D,store,'public')
            self.assertEqual(upload.call_args.args[1]['title'],'榜'+'单'*99)
            self.assertEqual('pending' in store.data,code in (403,500))
            self.assertEqual(store.save.call_count,1 if code in (403,500) else 2)
            self.assertNotIn('sent',store.data)
        render.return_value={'title':'< >'}
        store=Mock(data={})
        with self.assertRaises(ValueError): daily.run(D,store,'public')
        store.save.assert_not_called()
        self.assertNotIn('pending',store.data)
    def test_sent(self):
        self.assertEqual(daily.run(D,Mock(data={'sent':{str(D):'video'}}),'public'),'Already delivered')
        legacy_private={'sent':{str(D):'video'},'last':{'private0':{'date':str(D)}}}
        self.assertEqual(daily.run(D,Mock(data=legacy_private),'public'),'Already delivered privately; not published publicly')
    @patch.dict(os.environ,AI_CHANNEL_ID='UC'+'a'*22,AA_LOGO='logo',AI_OAUTH=json.dumps(dict(client_id='a',client_secret='b',refresh_token='c')))
    @patch('delivery.api',return_value={'items':[{'id':'different'}]})
    @patch('delivery.urlopen')
    def test_channel(self,op,api):
        op.return_value.__enter__.return_value.read.return_value=b'{"access_token":"test"}'
        with self.assertRaisesRegex(ValueError,'Wrong channel'): delivery.authorize()
    @patch('delivery.api',return_value={'items':[{'id':'UC'+'a'*22}]})
    @patch('delivery.urlopen')
    def test_dedicated_binding_and_partial_migration(self,op,api):
        legacy=json.dumps(dict(client_id='old-client',client_secret='old-secret',refresh_token='old-token'))
        new=dict(AI_RANKING_CHANNEL_ID='UC'+'a'*22,AI_RANKING_REFRESH_TOKEN='fixture-token',YOUTUBE_CLIENT_ID='client',YOUTUBE_CLIENT_SECRET='secret',AA_LOGO='logo',AI_OAUTH=legacy,AI_CHANNEL_ID='UC'+'b'*22)
        op.return_value.__enter__.return_value.read.return_value=b'{"access_token":"test"}'
        with patch.dict(os.environ,new,clear=True):
            self.assertEqual(delivery.authorize(),'test')
            self.assertIn(b'refresh_token=fixture-token',op.call_args.args[1])
        op.reset_mock()
        for missing in ('AI_RANKING_CHANNEL_ID','AI_RANKING_REFRESH_TOKEN'):
            with patch.dict(os.environ,{**new,missing:''},clear=True),self.assertRaises(ValueError):
                delivery.authorize()
        op.assert_not_called()

    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render',return_value={'title':'test','description':'score > 74'})
    @patch('daily.authorize',return_value='fake-token')
    @patch('daily.upload',return_value='fixture-private-video')
    @patch('daily.history_store.commit_after_upload')
    def test_private_upload_keeps_encrypted_state_only(self,commit,upload,authorize,render,fetch):
        store=Mock(data={})
        with patch.dict(os.environ,GH_TOKEN='fake-gh-token',GITHUB_REPOSITORY='fake/repo'):
            self.assertEqual(daily.run(D,store,'private'),'Completed private')
            self.assertEqual(store.data['sent'][str(D)],'fixture-private-video')
            self.assertEqual(store.data['sent_modes'][str(D)],'private')
            self.assertNotIn('>',upload.call_args.args[1]['description'])
            self.assertEqual(daily.run(D,store,'public'),'Already delivered privately; not published publicly')
        upload.assert_called_once()
        store.save.assert_called()
        commit.assert_not_called()
        self.assertFalse(os.path.exists('out/upload_receipt.json'))
        self.assertFalse(os.path.exists('out/pending_snapshot.json'))

    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render',return_value={'title':'test','music_track':'first.mp3'})
    @patch('daily.authorize',return_value='fake-token')
    @patch('daily.upload',return_value='first-video')
    @patch('daily.history_store.last_published_music_track',return_value='public-last.mp3')
    def test_last_music_only_from_matched_privacy_and_confirmed_upload(self,last,upload,authorize,render,fetch):
        store=Mock(data={})
        self.assertEqual(daily.run(D,store,'private'),'Completed private')
        last.assert_not_called()
        self.assertIsNone(render.call_args.kwargs['last_track'])
        render.return_value={'title':'test','music_track':'second.mp3'}
        upload.return_value='second-video'
        self.assertEqual(daily.run(D+timedelta(days=1),store,'private'),'Completed private')
        self.assertEqual(render.call_args.kwargs['last_track'],'first.mp3')
        render.return_value={'title':'test','music_track':'public.mp3'}
        self.assertEqual(daily.run(D+timedelta(days=2),store,'public'),'Completed public')
        self.assertEqual(render.call_args.kwargs['last_track'],'public-last.mp3')
        with open('out/pending_snapshot.json') as f:
            snap=json.load(f)['snapshot']
        self.assertEqual(snap['music_track'],'public.mp3')
        self.assertEqual(snap['music_privacy'],'public')
        receipt = daily.history_store.validate_upload_receipt(
            'out/upload_receipt.json', expected_channel='ai-ranking')
        self.assertEqual(receipt['pending_sha256'], daily.history_store.pending_payload_digests(snapshot_path='out/pending_snapshot.json'))
        self.assertEqual(store.data['last_private_music']['track'],'second.mp3')

    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.render',return_value={'title':'test'})
    @patch('daily.authorize',return_value='test')
    @patch('daily.upload',return_value='mock-id')
    def test_daily_public(self,upload,authorize,render,fetch):
        store=Mock(data={})
        self.assertEqual(daily.run(D,store,'public'),'Completed public')
        self.assertEqual(daily.run(D,store,'public'),'Already delivered')
        self.assertEqual(daily.run(D+timedelta(days=7),store,'public'),'Completed public')
        self.assertEqual(upload.call_count,2)
        receipt = daily.history_store.validate_upload_receipt(
            'out/upload_receipt.json', expected_channel='ai-ranking')
        self.assertEqual(receipt['video_id'], 'mock-id')
        self.assertEqual(receipt['delivery_outcome'], 'newly_uploaded')
        self.assertEqual(receipt['pending_sha256'], daily.history_store.pending_payload_digests(snapshot_path='out/pending_snapshot.json'))
        with open('out/pending_snapshot.json') as f:
            self.assertEqual(len(json.load(f)['snapshot']['top5']), 5)
        upload.assert_called_with('test',{'title':'test'},'public')
    @patch('daily.fetch',return_value=(M,fixture()))
    @patch('daily.authorize',side_effect=ValueError('Wrong channel'))
    @patch('daily.render')
    @patch('daily.upload')
    def test_refuse_channel(self,upload,render,authorize,fetch):
        with self.assertRaises(ValueError):daily.run(D,Mock(data={}), 'public')
        upload.assert_not_called()
        render.assert_not_called()

class SoundtrackTests(unittest.TestCase):
    def test_upload_omits_internal_music_field_from_youtube_snippet(self):
        from pathlib import Path
        Path('out').mkdir()
        Path('out/short.mp4').write_bytes(b'fixture-video')
        cid = 'UC' + 'a' * 22
        with patch('delivery.expected_channel_id', return_value=cid), patch(
            'delivery.api', return_value={'id':'fixture-id','snippet':{'channelId':cid},'status':{'privacyStatus':'public'}}
        ) as api:
            self.assertEqual(delivery.upload('fake-token', {'title':'AI board','music_track':'two.mp3'}, 'public'), 'fixture-id')
        multipart = api.call_args.args[2]
        self.assertNotIn(b'music_track', multipart)
        self.assertIn(b'AI board', multipart)

    def test_finished_audio_gate(self):
        import render
        video=dict(codec_type='video',pix_fmt='yuv420p',color_space='bt709',
                   color_primaries='bt709',color_transfer='bt709',width=1080,height=1920,codec_name='h264',nb_frames='480',duration='16',start_time='0')
        audio=dict(codec_type='audio',codec_name='aac',sample_rate='48000',channels=2,duration='16',start_time='0')
        def check(streams,pcm=b''):
            with patch('render.sp.check_output',side_effect=[json.dumps({'streams':streams}),pcm]):
                render.validate_media('out/test.mp4')
        with self.assertRaisesRegex(ValueError,'BT.709'):
            check([dict(video, color_transfer='unknown'),audio])
        with self.assertRaisesRegex(ValueError,'music stream'): check([video])
        with self.assertRaisesRegex(ValueError,'16 seconds'): check([video,dict(audio,duration='12')])
        with self.assertRaisesRegex(ValueError,'silent'): check([video,audio],bytes(256000))
        with self.assertRaisesRegex(ValueError,'silent'): check([video,audio],b'\x00\x05'*112000+bytes(32000))
        check([video,audio],b'\x00\x05'*128000)
    def test_shared_music_asset_exists(self):
        import render
        self.assertTrue(render.MUSIC.is_file(), render.MUSIC)
        self.assertEqual(render.MUSIC.parts[-3:], ('assets', 'audio', 'a_night_alone_16s.mp3'))
        self.assertEqual(render.MUSIC.parts[-4], 'shared')

    def test_pr3_themes_rank_deltas_and_flat_insights(self):
        import render
        b = board(0, M, fixture())
        top_snap = [{'id': r['id'], 'name': r['name'], 'score': r['s'], 'rank': r['rank']} for r in b['rows'][:5]]
        flat_snaps = {
            '2026-12-25': {'board_type': 0, 'top5': top_snap},
            '2026-12-26': {'board_type': 0, 'top5': top_snap},
            '2026-12-27': {'board_type': 0, 'top5': top_snap},
        }
        # Yesterday: today's #1 (id=top_snap[0]['id']) was #3, and today's #5 was absent
        changed_top = [
            {**top_snap[2], 'rank': 1},
            {**top_snap[1], 'rank': 2},
            {**top_snap[0], 'rank': 3},
            {**top_snap[3], 'rank': 4},
            {'id': 'old', 'name': 'OldModel', 'score': 70, 'rank': 5},
        ]
        changed_snaps = {'2026-12-27': {'board_type': 0, 'top5': changed_top}}
        # 3 themes via STYLE_OVERRIDE + first-run empty snapshot safety
        for ov, expected_key in (('1', 'cyan'), ('2', 'amber'), ('3', 'violet')):
            with patch.dict(os.environ, {'STYLE_OVERRIDE': ov}):
                d0 = render.Design(b, '2026-12-28', '', True, snapshots={})
                self.assertEqual(d0.theme_key, expected_key)
                self.assertEqual(d0.frame(0, 105).size, (1080, 1920))
                self.assertEqual(d0.frame(3, 105).size, (1080, 1920))
        # Flat board rotates 3 pure-code highlights across consecutive days
        insights = set()
        for day_str in ('2026-12-28', '2026-12-29', '2026-12-30'):
            d = render.Design(b, day_str, '', True, snapshots=flat_snaps)
            self.assertFalse(d.has_rank_movement)
            self.assertTrue(d.flat_insight)
            insights.add(d.flat_insight)
            self.assertEqual(d.frame(1, 105).size, (1080, 1920))
        self.assertGreaterEqual(len(insights), 2)
        # Rank changes show +N and NEW badges
        dc = render.Design(b, '2026-12-28', '', True, snapshots=changed_snaps)
        self.assertTrue(dc.has_rank_movement)
        self.assertEqual(dc.row_badges[b['rows'][0]['id']], '+2')
        self.assertEqual(dc.row_badges[b['rows'][4]['id']], 'NEW')
        self.assertEqual(dc.frame(1, 105).size, (1080, 1920))

