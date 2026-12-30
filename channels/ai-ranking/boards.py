import os, json, math, re, time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

TITLES = ['全球智能榜','输出速度榜','国产模型榜','高分低价榜','开放权重榜','文生图榜','文生视频榜']
METRICS = ['Intelligence Index','Output Tokens / Second','Intelligence Index','Intelligence Index','Intelligence Index','Text-to-Image Arena · Elo','Text-to-Video Arena · Elo']
CN = set('deepseek|alibaba|alibaba cloud|qwen|moonshot ai|moonshot|kimi|inclusionai|zhipu ai|z.ai|minimax|baidu|bytedance|tencent|xiaomi|stepfun|doubao|ant group|kuaishou|modelbest|01.ai|baichuan|huawei|ling|meituan'.split('|'))
# Curated families only. Exact base names, allow AA reasoning suffixes in parentheses.
OPEN = {v.strip().lower() for v in (Path(__file__).resolve().parent / 'open.txt').read_text(encoding='utf-8').splitlines() if v.strip()}
def fetch(path):
    data = []
    for page in range(1, 41):
        url = 'https://artificialanalysis.ai/api/v2/'+path
        if page>1: url+='?page='+str(page)
        for k in range(3):
            try:
                with urlopen(Request(url,headers={'x-api-key':os.environ['AA_API_KEY']}),timeout=40) as r:
                    obj=json.load(r)
                break
            except (OSError,ValueError) as e:
                if k==2 or isinstance(e,HTTPError) and e.code<500: raise
                time.sleep(2**k)
        if page==1: meta={k:v for k,v in obj.items() if k!='data'}
        if obj.get('intelligence_index_version')!=meta.get('intelligence_index_version'): raise ValueError('mixed versions')
        p=obj.get('pagination') or {}
        if p.get('page',page)!=page: raise ValueError('pagination')
        data.extend(obj['data'])
        if not p.get('has_more',page<p.get('total_pages',1)):
            if len({x['id'] for x in data})!=len(data): raise ValueError('duplicate IDs')
            return meta,data
    raise ValueError('incomplete response')

def number(n):
    return type(n) in (float,int) and math.isfinite(n) and n>0

def board(t,meta,rows):
    version=meta.get('intelligence_index_version')
    if t in (5,6,1): version=meta.get('benchmark_version','')
    out=[]
    for x in rows:
        name=x.get('name')
        ev=x.get('evaluations') or {}
        score=ev.get('artificial_analysis_intelligence_index')
        cost=None
        if t==2 and (x.get('model_creator') or {}).get('name','').lower() not in CN: continue
        if t==4 and not x.get('open_weights_url') and re.sub(r'\s*\([^()]*\)','',name or '').strip().lower() not in OPEN: continue
        if t in (5,6): score=x.get('elo')
        if t==1: score=(x.get('performance_v3') or {}).get('mean_output_tokens_per_second')
        if not name or not number(score): continue
        if t==3:
            p=x.get('pricing') or {}
            a,b=p.get('price_1m_input_tokens'),p.get('price_1m_output_tokens')
            if not number(a) or not number(b): continue
            cost=round(.8*a+.2*b,6)
            if not cost: continue
        out.append(dict(id=x['id'],name=' '.join(name.split()),s=score,c=cost))
    if len(out)<5: raise ValueError(TITLES[t]+' 有效数据不足五条')
    if t==3:
        floor=.9*max(x['s'] for x in out)
        out=[x for x in out if x['s']>=floor]
        if len(out)<5: raise ValueError('不足五个高分且有报价的配置')
    out.sort(key=lambda x:(x['c'] or -x['s'],-x['s'],x['id']))
    for i,x in enumerate(out):
        key=x['c'] or x['s']
        x['rank']=out[i-1]['rank'] if i and key==prev else i+1
        prev=key
    return dict(t=t,v=str(version or '').lstrip('v'),n=len(out),rows=out[:10])

def select(day,meta,rows,old,get=fetch):
    main=board(0,meta,rows)
    t=day.weekday()
    if old and main['v'] and old['v']==main['v']:
        if main['n']<old['n']*.8: raise ValueError('样本骤减')
        a,b=main['rows'],old['rows']
        if b[0]['id'] in [x['id'] for x in a] and a[0]['id']!=b[0]['id'] and a[1]['rank']>1 and b[1]['rank']>1:
            return main,main,'综合榜换冠'
        if any(y['rank']-x['rank']>=5 for x in a[:3] for y in b if x['id']==y['id']):
            return main,main,'综合榜大幅跃升'
    if t in (5,6):
        path='media/text-to-'+('image' if t==5 else 'video')+'/models/free'
        return main,board(t,*get(path)),''
    return main,board(t,meta,rows),''

def fingerprint(b):
    return [b['v'],[[x['id'],x['s'],x['c']] for x in b['rows'][:5]]]
