from datetime import datetime,timedelta,timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json, os, sys
from urllib.error import HTTPError
from boards import fetch,select,fingerprint
from render import render
from delivery import State,authorize,upload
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


def record_published_snapshot(date, video_id, mode, main_board, shown_board, news='', *, out_dir=Path('out'), music_track=None):
    if mode != 'public':
        return None
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    uploaded_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    snapshot = build_compact_snapshot(date, main_board, shown_board, news)
    if music_track:
        snapshot.update(music_track=music_track, music_privacy=mode)
    pending_snapshot_path = history_store.stage_pending_snapshot(
        out_path / 'pending_snapshot.json',
        channel='ai-ranking',
        snapshot=snapshot,
        market_date=str(date),
        message=f'Record ai-ranking snapshot for {date}',
    )
    receipt = history_store.build_upload_receipt(
        channel='ai-ranking',
        video_id=str(video_id),
        date_toronto=history_store.toronto_date_str(datetime.fromisoformat(uploaded_at)),
        uploaded_at=uploaded_at,
        market_date=str(date),
        extra={'mode': mode, 'privacy': mode, 'delivery_outcome': 'newly_uploaded',
               'pending_sha256': history_store.pending_payload_digests(snapshot_path=pending_snapshot_path)},
    )
    receipt_path = out_path / 'upload_receipt.json'
    receipt_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    has_remote = bool(
        (os.getenv('GH_TOKEN') or os.getenv('GITHUB_TOKEN'))
        and os.getenv('GITHUB_REPOSITORY')
    )
    if has_remote or os.getenv('GITHUB_ACTIONS') == 'true':
        return history_store.commit_after_upload(
            'ai-ranking',
            receipt_path=receipt_path,
            pending_snapshot_path=pending_snapshot_path,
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
        state['pending']={'date':date,'mode':mode,'board':b}
        store.save()
        try:
            vid=upload(token,info,mode)
        except HTTPError as exc:
            if exc.code in (400,401,403):
                del state['pending']
                store.save()
            raise
        state.setdefault('sent',{})[date]=vid
        state.setdefault('sent_modes',{})[date]=mode
        if mode == 'private' and isinstance(info.get('music_track'), str):
            state['last_private_music'] = {'date': date, 'video_id': vid, 'track': info['music_track']}
        del state['pending']
    state['last'][key]=b
    store.save()
    if mode=='public' and vid:
        record_published_snapshot(date,vid,mode,main,b,news,music_track=info.get('music_track'))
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
