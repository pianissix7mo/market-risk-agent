from datetime import datetime,timedelta,timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json, os, sys, uuid
from urllib.error import HTTPError
from boards import fetch,select,fingerprint
from render import render
from delivery import State,authorize,upload,definitive_upload_rejection
from demo import demo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, youtube_metadata


def build_compact_snapshot(day, main_board, shown_board, news=''):
    top5 = [
        {
            'id': r.get('id'),
            'rank': r.get('rank'),
            'name': r.get('name'),
            'score': r.get('s'),
            'cost': r.get('c'),
        }
        for r in (shown_board.get('rows') or [])[:5]
    ]
    overall_rows = (main_board or {}).get('rows') or []
    leader = overall_rows[0] if overall_rows else None
    return {
        'market_date': str(day),
        'board_type': shown_board.get('t'),
        'board_version': shown_board.get('v', ''),
        'news': news,
        'top5': top5,
        'overall_leader': (
            {'id': leader.get('id'), 'name': leader.get('name'), 'score': leader.get('s')}
            if leader
            else None
        ),
    }


def stage_public_snapshot(date, main_board, shown_board, news='', *, out_dir=Path('out'), music_track=None):
    snapshot = build_compact_snapshot(date, main_board, shown_board, news)
    track = history_store._music_name(music_track)
    if track:
        snapshot.update(music_track=track, music_privacy='public')
    return history_store.stage_pending_snapshot(
        Path(out_dir) / 'pending_snapshot.json',
        channel='ai-ranking',
        snapshot=snapshot,
        market_date=str(date),
        message=f'Record ai-ranking snapshot for {date}',
    )


def write_public_receipt(date, video_id, claim, *, out_dir=Path('out')):
    # Only called after upload() checks the actual response's channel/privacy.
    # These are compact publication outputs, never raw provider/model data.
    out_path = Path(out_dir)
    snapshot_path = out_path / 'pending_snapshot.json'
    digest = history_store.pending_payload_digests(snapshot_path=snapshot_path)
    if digest != claim['pending_sha256']:
        raise RuntimeError("AI public snapshot changed during upload")
    uploaded_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    receipt = history_store.build_upload_receipt(
        channel='ai-ranking', video_id=str(video_id),
        date_toronto=history_store.toronto_date_str(datetime.fromisoformat(uploaded_at)),
        uploaded_at=uploaded_at, market_date=str(date),
        extra={'mode': 'public', 'privacy': 'public', 'delivery_outcome': 'newly_uploaded',
               'claim_id': claim['claim_id'], 'pending_sha256': digest},
    )
    receipt_path = out_path / 'upload_receipt.json'
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return receipt_path


def commit_public_snapshot(*, out_dir=Path('out')):
    has_remote = bool(
        (os.getenv('GH_TOKEN') or os.getenv('GITHUB_TOKEN'))
        and os.getenv('GITHUB_REPOSITORY')
    )
    if has_remote or os.getenv('GITHUB_ACTIONS') == 'true':
        return history_store.commit_after_upload(
            'ai-ranking', receipt_path=Path(out_dir) / 'upload_receipt.json',
            pending_snapshot_path=Path(out_dir) / 'pending_snapshot.json',
        )
    return None


def run(day,store,mode):
    state=store.data
    date=str(day)
    if state.get('pending'): raise RuntimeError('Uncertain upload. Verify in Studio before retrying.')
    if date in state.get('sent',{}):
        sent_mode = state.get('sent_modes', {}).get(date)
        if sent_mode is None:
            # Older encrypted state stored mode in the dated last-board keys.
            if any(k.startswith('private') and isinstance(b,dict) and b.get('date') == date
                   for k,b in state.get('last',{}).items()):
                sent_mode = 'private'
        if mode == 'public' and sent_mode == 'private':
            return 'Already delivered privately; not published publicly'
        return 'Already delivered'
    meta,rows=fetch('language/models/free')
    past=state.setdefault('history',{})
    main,b,news=select(day,meta,rows,past.get(str(day-timedelta(days=1))))
    past[date]=main
    for k in sorted(past)[:-35]: del past[k]
    key=mode+str(b['t'])
    previous=state.setdefault('last',{}).get(key)
    if mode=='preview' and previous and fingerprint(previous)==fingerprint(b):
        store.save()
        return 'Unchanged'
    if previous and previous['v']!=b['v']: previous=None
    if b['t'] in (0,2,3,4) and not b['v']: raise ValueError('Missing index version')
    if mode!='preview':
        token=authorize()
    last_track = None
    if mode == 'public':
        last_track = history_store.last_published_music_track('ai-ranking', date, privacy=mode)
    elif mode == 'private':
        # Private confirmation is stored only in the existing encrypted AI state.
        prior = (state.get('last_private_music') or {})
        prior_date = prior.get('date', '')
        if (prior_date < date and prior.get('video_id')
                and state.get('sent', {}).get(prior_date) == prior['video_id']
                and state.get('sent_modes', {}).get(prior_date) == 'private'):
            last_track = prior.get('track')
    info=render(b,date,news,False,previous,last_track=last_track)
    b['date']=date
    vid=None
    if mode!='preview':
        if os.getenv('GITHUB_ACTIONS')=='true' and day!=datetime.now(ZoneInfo('America/Toronto')).date():
            raise RuntimeError('Toronto date changed during render')
        info['title']=info['title'].replace('<','').replace('>','').strip()[:100].rstrip()
        title,description=youtube_metadata.normalize(info['title'],info.get('description',''))
        info['title']=title
        if 'description' in info: info['description']=description
        claim={'date':date,'mode':mode,'board':b,'claim_id':uuid.uuid4().hex}
        if mode == 'private':
            track = history_store._music_name(info.get('music_track'))
            if track:
                claim['music_track'] = track
        if mode == 'public':
            snapshot_path = stage_public_snapshot(date,main,b,news,music_track=info.get('music_track'))
            claim['pending_sha256'] = history_store.pending_payload_digests(snapshot_path=snapshot_path)
        state['pending']=claim
        store.save()
        try:
            vid=upload(token,info,mode)
        except HTTPError as exc:
            if definitive_upload_rejection(exc):
                del state['pending']
                store.save()
            raise
        if mode == 'public':
            # Write the upload-bound receipt before confirmation: if the
            # state PUT is ambiguous, a trusted local recovery can verify it.
            write_public_receipt(date,vid,claim)
            state['last_public_claim'] = {'date': date,'video_id': vid,'claim_id': claim['claim_id'],
                                          'pending_sha256': claim['pending_sha256']}
        state.setdefault('sent',{})[date]=vid
        state.setdefault('sent_modes',{})[date]=mode
        if mode == 'private' and claim.get('music_track'):
            state['last_private_music'] = {'date': date, 'video_id': vid, 'track': claim['music_track']}
        del state['pending']
    state['last'][key]=b
    store.save()
    if mode=='public' and vid:
        commit_public_snapshot()
    return 'Completed '+mode

if __name__=='__main__':
    today=datetime.now(ZoneInfo('America/Toronto')).date()
    if os.getenv('DEMO')=='true':
        render(demo(),str(today),'',True)
    else:
        mode=os.getenv('AI_MODE') or 'preview'
        if mode not in ('preview','private','public'): raise ValueError('AI_MODE')
        if not os.getenv('AA_API_KEY'): raise ValueError('Missing AA_API_KEY')
        print(run(today,State(),mode))
