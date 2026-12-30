from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
import os
from urllib.error import HTTPError
from boards import fetch,select,fingerprint
from render import render
from delivery import State,authorize,upload
from demo import demo

def run(day,store,mode):
    state=store.data
    date=str(day)
    if state.get('pending'): raise RuntimeError('Uncertain upload. Verify in Studio before retrying.')
    if date in state.get('sent',{}): return 'Already delivered'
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
    info=render(b,date,news,False,previous)
    b['date']=date
    if mode!='preview':
        if os.getenv('GITHUB_ACTIONS')=='true' and day!=datetime.now(ZoneInfo('America/Toronto')).date():
            raise RuntimeError('Toronto date changed during render')
        info['title']=info['title'].replace('<','').replace('>','').strip()[:100].rstrip()
        if not info['title']: raise ValueError('Empty YouTube title')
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
        del state['pending']
    state['last'][key]=b
    store.save()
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
