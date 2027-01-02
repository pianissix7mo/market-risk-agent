"""Future Tech Shorts. Compose type and charts at 1080p and stream frames to FFmpeg."""
import base64, io, json, os, math, re, sys, subprocess as sp
from datetime import date as dt_date
from functools import lru_cache
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont,ImageChops
from boards import TITLES,METRICS,OPEN

REPO_ROOT=Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import audio_pool, history_store, video_utils

OUT=Path('out')
MUSIC=audio_pool.FALLBACK_MUSIC_FILE
FPS=30
CARD_FRAMES=4*FPS
DURATION=16
W,H=1080,1920
INK='#090912'
WHITE='#f9f9ff'
SOFT='#bdbdd5'
VIOLET='#b4a2ff'
LIME='#d0ff49'
EDGE='#393847'

THEMES = {
    'cyan': {
        'name': '深空青蓝',
        'tag': 'DEEP CYAN',
        'ink': '#06111c',
        'white': '#f2fbff',
        'soft': '#9ec4d8',
        'accent': '#22d3ee',
        'secondary': '#7dd3fc',
        'edge': '#214158',
        'track_bg': '#132a3d',
        'badge_bg': '#0c2c42',
        'badge_ink': '#67e8f9',
        'bg_base': (6, 17, 28),
        'bg_v': (16, 78, 122),
        'bg_u': (10, 44, 78),
        'frame': 'bevel',
    },
    'amber': {
        'name': '终端琥珀金',
        'tag': 'AMBER TERM',
        'ink': '#100c07',
        'white': '#fffaf0',
        'soft': '#cbbca4',
        'accent': '#fbbf24',
        'secondary': '#f59e0b',
        'edge': '#4a3b28',
        'track_bg': '#2b2218',
        'badge_bg': '#3b2810',
        'badge_ink': '#fde68a',
        'bg_base': (16, 12, 7),
        'bg_v': (98, 64, 14),
        'bg_u': (50, 31, 10),
        'frame': 'terminal',
    },
    'violet': {
        'name': '极夜紫霓虹',
        'tag': 'POLAR NEON',
        'ink': '#090912',
        'white': '#f9f9ff',
        'soft': '#bdbdd5',
        'accent': '#d0ff49',
        'secondary': '#b4a2ff',
        'edge': '#393847',
        'track_bg': '#2a2a40',
        'badge_bg': '#241b47',
        'badge_ink': '#d0ff49',
        'bg_base': (9, 9, 18),
        'bg_v': (46, 34, 107),
        'bg_u': (14, 12, 29),
        'frame': 'neon',
    },
    'emerald': {
        'name': '量子翡翠绿',
        'tag': 'QUANTUM GRID',
        'ink': '#051411',
        'white': '#f2fffb',
        'soft': '#9ccfc3',
        'accent': '#34d399',
        'secondary': '#a3e635',
        'edge': '#1b473d',
        'track_bg': '#103028',
        'badge_bg': '#0c2b23',
        'badge_ink': '#6ee7b7',
        'bg_base': (5, 20, 17),
        'bg_v': (14, 92, 70),
        'bg_u': (10, 48, 38),
        'frame': 'matrix',
    },
    'crimson': {
        'name': '瑞式锋芒红',
        'tag': 'SWISS EDGE',
        'ink': '#100b0d',
        'white': '#fdf8f5',
        'soft': '#cbb8b8',
        'accent': '#ff4d5a',
        'secondary': '#f8c568',
        'edge': '#4a2a30',
        'track_bg': '#2c191e',
        'badge_bg': '#3b161e',
        'badge_ink': '#fda4af',
        'bg_base': (16, 11, 13),
        'bg_v': (106, 24, 38),
        'bg_u': (54, 16, 22),
        'frame': 'swiss',
    },
}
THEME_ORDER = ('cyan', 'amber', 'violet', 'emerald', 'crimson')

FACES=['/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
       '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
       '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf']
@lru_cache(160)
def font(i,n):
    return ImageFont.truetype(FACES[i],n,index=2 if i==0 else 0)

def resolve_theme(date_str, style_override=None):
    try:
        doy = dt_date.fromisoformat(str(date_str)[:10]).timetuple().tm_yday
    except ValueError:
        doy = 0
    slug, idx = video_utils.resolve_style(THEME_ORDER, doy % len(THEME_ORDER), override=style_override)
    return slug, idx, THEMES[slug]

def label(im,x,y,s,size,col=WHITE,width=825,face=0,right=False):
    # Ink bounds, not advances, keep mixed scripts and large figures aligned.
    s=str(s)
    if not s:return
    if not s.isascii():face=0
    while True:
        f=font(face,size)
        l,t,r,b=f.getbbox(s)
        if r-l<=width:break
        if size<=20: raise ValueError('Label exceeds safe width')
        size=max(20,min(size-1,int(size*width/(r-l))))
    ImageDraw.Draw(im).text((x-(r if right else l),round(y-(t+b)/2)),s,font=f,fill=col)
    return r-l

def model(im,x,y,s,width,size,height,col=WHITE):
    if font(1 if s.isascii() else 0,size).getlength(s)<width*1.23:
        label(im,x,y,s,size,col,width,1)
        return
    options=[i for i,c in enumerate(s) if c in ' /-'] or [len(s)//2]
    i=min(options,key=lambda k:abs(k-len(s)/2))
    if s[i]!=' ': i+=1
    for j,line in enumerate((s[:i],s[i:])):
        label(im,x,y+(j-.5)*height,line.strip(),min(size,int(height*.91)),col,width,1)

def fmt(v):
    return f'{v:.6f}'.rstrip('0').rstrip('.')

def ease(x):
    return 1-(1-max(0,min(1,x)))**4

def slashes(im,x,y,n=3,scale=1,col=LIME):
    d=ImageDraw.Draw(im)
    for i in range(n):
        a=x+int(i*24*scale)
        d.polygon([(a,y+22*scale),(a+19*scale,y-22*scale),(a+36*scale,y-22*scale),(a+17*scale,y+22*scale)],col)

def draw_theme_mark(im,x,y,theme):
    d=ImageDraw.Draw(im)
    frame=theme['frame']
    acc=theme['accent']
    sec=theme['secondary']
    if frame=='bevel':
        d.polygon([(x,y+18),(x+14,y-18),(x+64,y-18),(x+50,y+18)],acc)
        d.polygon([(x+62,y+18),(x+76,y-18),(x+86,y-18),(x+72,y+18)],sec)
    elif frame=='terminal':
        d.rectangle((x,y-20,x+84,y+20),outline=acc,width=3)
        d.rectangle((x+8,y-12,x+28,y+12),fill=acc)
        d.rectangle((x+38,y-12,x+74,y-2),fill=sec)
        d.rectangle((x+38,y+4,x+62,y+12),fill=sec)
    elif frame=='matrix':
        for row_i in range(3):
            for col_i in range(4):
                cx=x+8+col_i*20
                cy=y-14+row_i*14
                col=acc if (row_i+col_i)%2==0 else sec
                d.rectangle((cx,cy,cx+10,cy+8),fill=col)
    elif frame=='swiss':
        d.rectangle((x,y-20,x+44,y+20),fill=acc)
        d.rectangle((x+52,y-20,x+68,y+20),fill=sec)
        d.rectangle((x+74,y-20,x+84,y+20),fill=theme['white'])
    else:
        slashes(im,x,y,3,1,acc)

def draw_rank_badge(im,x,y,text,theme,is_new=False):
    if not text: return
    d=ImageDraw.Draw(im)
    fill=theme['accent'] if is_new else theme['badge_bg']
    outline=theme['accent']
    ink=theme['ink'] if is_new else theme['badge_ink']
    box=(x,y,x+82,y+30)
    if theme['frame'] in ('terminal', 'swiss'):
        d.rectangle(box,fill=fill,outline=outline,width=2)
    else:
        d.rounded_rectangle(box,radius=8,fill=fill,outline=outline,width=2)
    label(im,x+41,y+15,text,20,ink,74,2)

@lru_cache(24)
def backdrop(j,theme_key='violet'):
    # Precompute a soft, off-axis pool of light.
    th=THEMES.get(theme_key,THEMES['violet'])
    br,bg_,bb=th['bg_base']
    vr,vg,vb=th['bg_v']
    ur,ug,ub=th['bg_u']
    small=Image.new('RGB',(135,240))
    pixels=[]
    for y in range(240):
        for x in range(135):
            v=math.exp(-((x-131)/68)**2-((y-[88,5,64,188][j])/75)**2)
            u=math.exp(-((x+12)/85)**2-((y-205)/60)**2)
            pixels.append((
                min(255,br+int(vr*v+ur*u)),
                min(255,bg_+int(vg*v+ug*u)),
                min(255,bb+int(vb*v+ub*u)),
            ))
    small.putdata(pixels)
    return small.resize((W,H),Image.Resampling.BICUBIC)

def trim(v):
    return f'{v:.2f}'.rstrip('0').rstrip('.')

PROGRESS_Y=1368
METRIC_Y=1426
ATTRIBUTION_Y=1488

def ribbon(im,y,text,theme=None):
    th=theme or THEMES['violet']
    d=ImageDraw.Draw(im)
    if th['frame']=='terminal':
        d.rectangle((72,y-48,890,y+48),fill=th['accent'])
        d.rectangle((72,y-48,84,y+48),fill=th['secondary'])
    elif th['frame']=='bevel':
        d.polygon([(72,y-48),(896,y-48),(876,y+48),(72,y+48)],th['accent'])
        d.line((72,y-48,896,y-48),th['white'],3)
    elif th['frame']=='matrix':
        d.polygon([(88,y-48),(892,y-48),(892,y+32),(876,y+48),(72,y+48),(72,y-32)],th['accent'])
        d.line((88,y-48,892,y-48),th['secondary'],4)
    elif th['frame']=='swiss':
        d.rectangle((72,y-48,892,y+48),fill=th['accent'])
        d.rectangle((72,y-48,892,y-42),fill=th['secondary'])
    else:
        d.polygon([(72,y-48),(896,y-48),(860,y+48),(72,y+48)],th['accent'])
    label(im,100,y,text,44,th['ink'],740)

def track(im,y,ratio,progress,hot=False,theme=None):
    th=theme or THEMES['violet']
    d=ImageDraw.Draw(im)
    x=166
    end=x+int(714*ratio*progress)
    d.rectangle((x,y,880,y+24),th['track_bg'])
    if end<=x:return
    d.rectangle((x,y,end,y+24),th['accent'] if hot else th['secondary'])
    for dx in (19,35,51):
        if end-dx>x+16:d.line((end-dx,y,end-dx-11,y+24),th['ink'],5)

def _extract_prior_board_snapshots(snapshots, board_type, current_date, board_version=''):
    """Return sorted prior (date_str, snap_data) entries matching ``board_type``."""
    if not isinstance(snapshots, dict):
        return []
    matched = []
    for day_key, entry in sorted(snapshots.items()):
        d_str = str(day_key).strip()[:10]
        if current_date and d_str >= current_date:
            continue
        data = entry.get('data') if isinstance(entry, dict) and isinstance(entry.get('data'), dict) else entry
        if not isinstance(data, dict):
            continue
        if data.get('board_type') != board_type:
            continue
        sv = str(data.get('board_version') or '')
        if board_version and sv and sv != str(board_version):
            continue
        if isinstance(data.get('top5'), list) and data['top5']:
            matched.append((d_str, data))
    return matched

def _is_open_model_name(name):
    base = re.sub(r'\s*\([^()]*\)', '', str(name or '')).strip().lower()
    return base in OPEN

class Design:
    def __init__(self,b,date,news,demo,old=None,*,snapshots=None,style=None):
        self.b,self.date,self.demo,self.news=b,date,demo,news
        self.t=t=b['t']
        self.all_rows=list(b['rows'])
        self.rows=self.all_rows[:5]
        self.first,self.second=self.rows[:2]
        self.tie=self.second['rank']==1
        self.metric=METRICS[t]+(' v'+b['v'] if b['v'] else '')
        self.title=['全球智能榜','模型输出速度榜','国产模型智能榜','高分低价榜','开放权重榜','AI 文生图榜','AI 文生视频榜'][t]
        self.unit=['智能分','Token / 秒','智能分','美元 / 百万 Token','智能分','Elo','Elo'][t]
        self.note=['综合智能分','平均每秒输出的 Token 数','已收录中国厂商的模型配置','智能分达最高分九成，按价格升序','已收录的开放权重配置','文生图盲选评分','文生视频盲选评分'][t]
        self.theme_key,self.style_index,self.theme=resolve_theme(date,style_override=style)
        self.old=old

        loaded_snaps = snapshots
        if loaded_snaps is None and not demo:
            loaded_snaps = history_store.load_recent_snapshots_safe('ai-ranking')
        self.snapshots = loaded_snaps if isinstance(loaded_snaps, dict) else {}
        self.prior_snaps = _extract_prior_board_snapshots(self.snapshots, t, str(date), b.get('v', ''))

        # Build previous rank map from explicit `old` or latest matching snapshot in snapshots/ai-ranking.json
        past = {}
        self.prev_date = None
        prev_top_rows = None
        if old and isinstance(old.get('rows'), list):
            past = {x['id']: x['rank'] for x in old['rows'] if x.get('id') is not None}
            self.prev_date = old.get('date') or ''
            prev_top_rows = old['rows']
        elif self.prior_snaps:
            self.prev_date, prev_snap = self.prior_snaps[-1]
            prev_top_rows = prev_snap.get('top5') or []
            past = {x['id']: x['rank'] for x in prev_top_rows if x.get('id') is not None}

        self.row_badges = {}
        for x in self.rows:
            if not past:
                self.row_badges[x['id']] = ''
            elif x['id'] not in past:
                self.row_badges[x['id']] = 'NEW'
            else:
                delta = past[x['id']] - x['rank']
                self.row_badges[x['id']] = f'+{delta}' if delta > 0 else ''

        self.change=max(((past[x['id']]-x['rank'],x) for x in self.rows if x['id'] in past and past[x['id']]!=x['rank']),default=None,key=lambda a:abs(a[0]))
        self.has_rank_movement = bool(self.change) or any(v == 'NEW' for v in self.row_badges.values())
        self.flat_insight = self._compute_flat_insight(prev_top_rows)

        self.logo=None
        if not demo and os.getenv('AA_LOGO'):
            self.logo=Image.open(io.BytesIO(base64.b64decode(os.environ['AA_LOGO']))).convert('RGBA')
            self.logo.thumbnail((240,60))
        self.bases=[self.base(j) for j in range(4)]

    def _compute_flat_insight(self, prev_top_rows):
        """Pure-code rotating highlight when the board is flat:
        1) #1 consecutive crown days; 2) #6 gatekeeper gap to Top 5; 3) top open-weights model or #1/#2 gap change.
        """
        # 1) #1 consecutive crown days from snapshots (including today)
        streak = 1
        lead_id = self.first.get('id')
        for _d, sdata in reversed(self.prior_snaps):
            s_top = sdata.get('top5') or []
            if s_top and s_top[0].get('id') == lead_id:
                streak += 1
            else:
                break
        if streak == 1 and isinstance(self.snapshots, dict) and self.t == 0:
            for d_key in sorted(self.snapshots.keys(), reverse=True):
                if str(d_key)[:10] >= str(self.date):
                    continue
                entry = self.snapshots[d_key]
                sdata = entry.get('data') if isinstance(entry, dict) and isinstance(entry.get('data'), dict) else entry
                ol = (sdata or {}).get('overall_leader') if isinstance(sdata, dict) else None
                if isinstance(ol, dict) and ol.get('id') == lead_id:
                    streak += 1
                else:
                    break
        insight_streak = f"榜首 {self.first['name']} 已连续 {streak} 天领跑" if streak >= 2 else f"今日榜首 {self.first['name']} 稳居第 1"

        # 2) #6 gatekeeper vs Top 5 score/cost gap
        insight_gatekeeper = None
        if len(self.all_rows) >= 6:
            r5, r6 = self.rows[-1], self.all_rows[5]
            v5, v6 = (r5['c'] or r5['s']), (r6['c'] or r6['s'])
            diff6 = abs(v5 - v6)
            if self.t == 3:
                insight_gatekeeper = f"#6 守门员 {r6['name']} 仅差前五 ${fmt(diff6)}"
            else:
                insight_gatekeeper = f"#6 守门员 {r6['name']} 距前五仅差 {fmt(diff6)}"

        # 3) Top open-weights model in board OR #1/#2 gap change vs prior snapshot
        insight_open_or_gap = None
        av, zv = (self.first['c'] or self.first['s']), (self.second['c'] or self.second['s'])
        cur_gap = abs(av - zv)
        if prev_top_rows and len(prev_top_rows) >= 2:
            p0, p1 = prev_top_rows[0], prev_top_rows[1]
            pv0 = p0.get('cost') if p0.get('cost') is not None else (p0.get('c') or p0.get('score') or p0.get('s'))
            pv1 = p1.get('cost') if p1.get('cost') is not None else (p1.get('c') or p1.get('score') or p1.get('s'))
            if pv0 is not None and pv1 is not None:
                prev_gap = abs(float(pv0) - float(pv1))
                gap_delta = round(cur_gap - prev_gap, 4)
                if abs(gap_delta) >= 0.01:
                    verb = '扩大' if gap_delta > 0 else '缩小'
                    insight_open_or_gap = f"前二差距较上期{verb} {fmt(abs(gap_delta))}"

        if insight_open_or_gap is None and self.t != 4:
            top_open = next((r for r in self.all_rows if _is_open_model_name(r.get('name'))), None)
            if top_open is not None:
                insight_open_or_gap = f"榜内最高开源：#{top_open['rank']} {top_open['name']}"

        if insight_open_or_gap is None:
            insight_open_or_gap = f"前两名差距 {fmt(cur_gap)} {self.unit.split('/')[0].strip()}"

        pool = [x for x in (insight_streak, insight_gatekeeper, insight_open_or_gap) if x]
        try:
            doy = dt_date.fromisoformat(str(self.date)[:10]).timetuple().tm_yday
        except ValueError:
            doy = 0
        return pool[(doy + self.t) % len(pool)]

    def val(self,r):
        return ('$' if self.t==3 else '')+fmt(r['c'] or r['s'])

    def base(self,j):
        th=self.theme
        im=backdrop(j,self.theme_key).copy()
        d=ImageDraw.Draw(im)
        if th['frame']=='matrix':
            # Subtle quantum corner reticles inside outer margin
            for (cx,cy,dx,dy) in ((36,88,1,1),(1044,88,-1,1),(36,1560,1,-1),(1044,1560,-1,-1)):
                d.line((cx,cy,cx+dx*34,cy),th['accent'],3)
                d.line((cx,cy,cx,cy+dy*34),th['accent'],3)
        elif th['frame']=='swiss':
            d.rectangle((0,0,W,12),fill=th['accent'])
            d.rectangle((0,12,W,18),fill=th['secondary'])
        draw_theme_mark(im,73,167,th)
        label(im,176,167,'未来科技',39,th['white'])
        if th['frame']=='terminal':
            d.rectangle((354,145,560,189),fill=th['badge_bg'],outline=th['accent'],width=2)
            label(im,370,167,th['tag'],26,th['badge_ink'],180,2)
        elif th['frame']=='bevel':
            d.rounded_rectangle((354,145,560,189),radius=10,fill=th['badge_bg'],outline=th['secondary'],width=2)
            label(im,370,167,'AI DAILY',26,th['secondary'],180,2)
        elif th['frame']=='matrix':
            d.rounded_rectangle((354,145,574,189),radius=6,fill=th['badge_bg'],outline=th['accent'],width=2)
            label(im,370,167,th['tag'],24,th['badge_ink'],190,2)
        elif th['frame']=='swiss':
            d.rectangle((354,145,560,189),fill=th['accent'])
            label(im,370,167,th['tag'],25,th['ink'],180,2)
        else:
            label(im,366,167,'AI DAILY',30,th['secondary'],220,2)
        label(im,890,167,self.date.replace('-','.'),33,th['white'],290,2,True)
        d.line((74,229,890,229),th['edge'],2)
        if th['frame']=='bevel':
            d.line((74,229,240,229),th['accent'],4)
        elif th['frame']=='terminal':
            d.rectangle((74,225,134,233),fill=th['accent'])
        elif th['frame']=='matrix':
            d.line((74,229,300,229),th['accent'],4)
            d.line((312,229,360,229),th['secondary'],4)
        elif th['frame']=='swiss':
            d.rectangle((74,224,220,234),fill=th['accent'])
            d.rectangle((228,224,288,234),fill=th['secondary'])
        for k in range(4):
            x=74+k*207
            d.rectangle((x,PROGRESS_Y,x+193,PROGRESS_Y+5),th['edge'])
            if k<j:d.rectangle((x,PROGRESS_Y,x+193,PROGRESS_Y+5),th['accent'])
        label(im,74,METRIC_Y,self.metric,30,th['soft'],815,2)
        if self.demo:
            label(im,74,ATTRIBUTION_Y,'模拟数据   /   仅供预览',30,th['soft'],815)
        else:
            label(im,74,ATTRIBUTION_Y,'Source: Artificial Analysis',28,th['white'],505,1)
            if self.logo: im.paste(self.logo,(890-self.logo.width,ATTRIBUTION_Y-self.logo.height//2),self.logo)
        return im

    def hero(self,im,orb):
        th=self.theme
        if orb:
            im.paste(orb,(391,274),orb)
        a,z=self.first,self.second
        label(im,68,360,self.title,107,th['white'])
        sub_kicker = self.news or ('榜单有变' if self.has_rank_movement else ('并列第一' if self.tie else '今日榜首'))
        label(im,74,497,sub_kicker,46,th['accent'],460)
        label(im,60,712,self.val(a),222,th['white'],518,1)
        label(im,78,888,self.unit,53,th['secondary'],447)
        model(im,69,1072,a['name'],815,104,78,th['white'])
        text=self.note
        if self.t==1 and not self.tie: text=f"比第二名每秒多输出 {fmt(a['s']-z['s'])} 个 Token"
        elif self.t==3: text='每百万 Token · 输入 80% + 输出 20%'
        elif not self.has_rank_movement and self.flat_insight:
            text=self.flat_insight
        ribbon(im,1258,text,th)

    def standings(self,im,s):
        th=self.theme
        label(im,72,346,self.title,86,th['white'],635)
        label(im,892,346,'TOP 5',47,th['accent'],175,1,True)
        sub_line = self.flat_insight if (not self.has_rank_movement and self.flat_insight) else (self.note+'   /   '+self.unit if self.t!=1 else self.note)
        label(im,74,454,sub_line,36,th['soft'],815)
        peak=max(x['c'] or x['s'] for x in self.rows)
        for i,x in enumerate(self.rows):
            y=574+158*i
            hot=x['rank']==1
            label(im,72,y,str(x['rank']).zfill(2),49,th['accent'] if hot else th['secondary'],81,2)
            model(im,165,y,x['name'],512,56,46,th['white'])
            label(im,886,y,self.val(x),58,th['accent'] if hot else th['white'],189,1,True)
            badge = self.row_badges.get(x['id'], '')
            if badge:
                draw_rank_badge(im,72,y+61,badge,th,is_new=(badge=='NEW'))
            track(im,y+64,(x['c'] or x['s'])/peak,ease((s-i*.11)/1.1),hot,th)

    def compare(self,im,s):
        th=self.theme
        a,z=self.first,self.second
        av,zv=(x['c'] or x['s'] for x in (a,z))
        gap=abs(av-zv)
        text='前两名相差多少？'
        if self.t==1:text='第一名快多少？'
        if self.t==3:text='最低价能省多少？'
        label(im,70,350,text,93,th['white'])
        label(im,73,482,self.title+'   /   '+self.unit,39,th['secondary'],815)
        for i,x in enumerate((a,z)):
            y=616+220*i
            label(im,73,y,str(x['rank']).zfill(2),50,th['accent'] if not i else th['secondary'],80,2)
            model(im,165,y,x['name'],494,57,52,th['white'])
            label(im,880,y,self.val(x),64,th['accent'] if not i else th['white'],198,1,True)
            track(im,y+78,(x['c'] or x['s'])/max(av,zv),ease(s/1.55),not i,th)
        if self.tie:
            label(im,72,1118,'两者并列第一',98,th['accent'],815)
        elif self.t in (1,3):
            label(im,67,1110,f"{gap/zv:.1%}",149,th['accent'],822,1)
            label(im,74,1268,('每百万 Token 省 $' if self.t==3 else '每秒多输出 ')+fmt(gap)+(' 个 Token' if self.t==1 else ''),48,th['white'],815)
        else:
            label(im,68,1118,fmt(gap),156,th['accent'],808,1)
            label(im,73,1272,'前两名的'+self.unit+'差距',49,th['white'],815)

    def finish(self,im,s):
        th=self.theme
        a,z=self.first,self.rows[-1]
        if self.change:
            delta,x=self.change
            label(im,70,354,'前五名次变化',94,th['white'])
            prev_lbl = self.prev_date or (self.old or {}).get('date') or '上期'
            label(im,75,494,prev_lbl+'  →  '+self.date,40,th['soft'],815)
            model(im,70,692,x['name'],824,95,82,th['white'])
            label(im,70,948,f"第 {x['rank']+delta} 名   →   第 {x['rank']} 名",86,th['accent'],820)
            ribbon(im,1246,('上升' if delta>0 else '下降')+str(abs(delta))+' 位   /   '+self.title,th)
        elif self.t==1:
            label(im,70,346,'输出 1,000 个 Token',82,th['white'])
            label(im,73,480,'要等多久？',92,th['accent'])
            for i,x in enumerate((a,z)):
                y=656+i*284
                label(im,75,y,str(x['rank']).zfill(2),48,th['secondary'],80,2)
                model(im,166,y,x['name'],707,59,49,th['white'])
                label(im,161,y+118,trim(1000/x['s'])+' 秒',80,th['accent'] if not i else th['white'],720)
                track(im,y+198,z['s']/x['s'],ease(s/1.35),not i,th)
            label(im,75,1284,self.flat_insight or '按平均速度估算，不含首个 Token 等待时间',36,th['soft'],815)
        else:
            label(im,73,356,'前五门槛',106,th['white'])
            label(im,73,490,f"{self.title}   /   共比较 {self.b['n']} 个配置",42,th['soft'],815)
            label(im,68,742,self.val(z),188,th['accent'],821,1)
            label(im,75,912,self.unit,47,th['secondary'],815)
            model(im,69,1078,z['name'],822,90,78,th['white'])
            foot_text = self.flat_insight if (not self.has_rank_movement and self.flat_insight) else ('输入 80% + 输出 20%   /   按价格升序' if self.t==3 else self.note)
            ribbon(im,1258,foot_text,th)

    def frame(self,j,i,orb=None):
        im=self.bases[j].copy()
        if j==0:self.hero(im,orb)
        else:(self.standings,self.compare,self.finish)[j-1](im,i/30)
        x=74+j*207
        ImageDraw.Draw(im).rectangle((x,PROGRESS_Y,x+int(193*(i+1)/CARD_FRAMES),PROGRESS_Y+5),self.theme['accent'])
        return im

    def metadata(self):
        return dict(title=f"{self.news or TITLES[self.t]}｜{self.first['name']} {'并列' if self.tie else ''}第一 · {self.date} #Shorts",
                    description=f"{self.metric} · {self.date}\n{self.note}\n"+('频道自算，百万 Token 按输入八成、输出两成计价，按价格升序。\n' if self.t==3 else '')+"Source: Artificial Analysis (https://artificialanalysis.ai/)\n#未来科技 #AI")

def cards(*args,**kwargs):
    OUT.mkdir(exist_ok=True)
    design=Design(*args,**kwargs)
    for j in range(4):design.frame(j,105).save(OUT/f'{j}.png')
    return design.metadata()

def sculpture(raw):
    im=Image.frombytes('RGBA',(980,980),raw)
    im=im.resize((810,810),Image.Resampling.LANCZOS)
    mask=Image.new('L',im.size)
    draw=ImageDraw.Draw(mask)
    for y in range(810):draw.line((0,y,809,y),int(255*min(ease((y-151)/290),ease((780-y)/285))))
    h=Image.new('L',im.size)
    d=ImageDraw.Draw(h)
    for x in range(810):d.line((x,0,x,809),int(255*ease((x-136)/250)))
    im.putalpha(ImageChops.multiply(im.getchannel('A'),ImageChops.multiply(mask,h)))
    return im

def wipe(im,previous,i,theme=None):
    if i>=15 or previous is None:return im
    th=theme or THEMES['violet']
    x=round(-430+1900*(.5-.5*math.cos(i/15*math.pi)))
    canvas=previous.copy()
    mask=Image.new('1',im.size,0)
    ImageDraw.Draw(mask).polygon([(-500,0),(x+325,0),(x,H),(-500,H)],1)
    canvas.paste(im,(0,0),mask)
    d=ImageDraw.Draw(canvas)
    for off,w,col in [(0,90,th['accent']),(90,25,th['ink']),(115,14,th['secondary'])]:
        p=x+off
        d.polygon([(p,H),(p+w,H),(p+325+w,0),(p+325,0)],col)
    return canvas

def validate_media(path):
    streams=json.loads(sp.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)]))['streams']
    video=[s for s in streams if s['codec_type']=='video']
    audio=[s for s in streams if s['codec_type']=='audio']
    if len(video)!=1 or len(audio)!=1:
        raise ValueError('Required one video stream and one music stream')
    v,a=video[0],audio[0]
    if (v['width'],v['height'],v['codec_name'],int(v['nb_frames']))!=(1080,1920,'h264',DURATION*FPS):
        raise ValueError('Video validation failed')
    if v.get('pix_fmt') != 'yuv420p' or any(
            v.get(k) != 'bt709' for k in ('color_space', 'color_primaries', 'color_transfer')):
        raise ValueError('Video must be yuv420p with BT.709 metadata')
    if (a['codec_name'],int(a['sample_rate']),a['channels'])!=('aac',48000,2):
        raise ValueError('Music encoding mismatch')
    for stream in (v,a):
        if abs(float(stream['duration'])-DURATION)>.05 or abs(float(stream['start_time']))>.05:
            raise ValueError('Music and video must both span 16 seconds')
    # Decode the finished file. An AAC stream can be present but silent.
    pcm=sp.check_output(['ffmpeg','-v','error','-xerror','-i',str(path),'-map','0:a:0',
                         '-ar','8000','-ac','1','-f','s16le','pipe:1'])
    import array
    samples=array.array('h',pcm)
    if len(samples)<(DURATION*8000-400) or any(
            max(map(abs,samples[i:i+16000]),default=0)<200 for i in range(0,8000*DURATION,16000)):
        raise ValueError('Missing or silent music segment')

def resolve_music_file(music_file=None, *, last_track=None):
    selected = (
        Path(music_file)
        if music_file is not None
        else audio_pool.pick_track(fallback=MUSIC, last_track=last_track)
    )
    if not selected.is_file():
        raise FileNotFoundError(selected)
    return selected


def build_ffmpeg_cmd(selected_music, output_path):
    audio_filter=audio_pool.build_audio_filter(duration_seconds=DURATION)
    return [
        'ffmpeg','-loglevel','error','-y',
        '-f','rawvideo','-pixel_format','rgb24','-video_size','1080x1920','-framerate',str(FPS),'-i','pipe:0',
        *audio_pool.audio_input_args(selected_music),
        '-map','0:v:0','-map','1:a:0',
        '-vf','scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1,setdar=9/16',
        '-af',audio_filter,'-c:a','aac','-b:a','160k','-ar','48000','-ac','2',
        '-t',str(DURATION),
        '-pix_fmt','yuv420p',
        '-colorspace','bt709','-color_primaries','bt709','-color_trc','bt709','-color_range','tv',
        '-c:v','libx264','-x264-params','colorprim=bt709:transfer=bt709:colormatrix=bt709',
        '-threads','4','-preset','veryfast','-crf','16','-movflags','+faststart',
        str(output_path),
    ]


def render(*args, music_file=None, last_track=None, snapshots=None, style=None):
    OUT.mkdir(exist_ok=True)
    design=Design(*args, snapshots=snapshots, style=style)
    meta=design.metadata()
    orbit_src=str(Path(__file__).resolve().parent/'orbit.cpp')
    orbit_bin=str(OUT/'orbit')
    sp.run(['g++','-O3','-std=c++17',orbit_src,'-o',orbit_bin],check=True)
    f=str(OUT/'short.mp4')
    selected_music=resolve_music_file(music_file, last_track=last_track)
    cmd=build_ffmpeg_cmd(selected_music, f)
    with sp.Popen(cmd,stdin=sp.PIPE) as enc, sp.Popen([orbit_bin,str(CARD_FRAMES)],stdout=sp.PIPE) as scene:
        previous=None
        for j in range(4):
            settled=None
            for i in range(CARD_FRAMES):
                if j==0:
                    im=design.frame(j,i,sculpture(scene.stdout.read(980*980*4)))
                elif settled is None:
                    im=design.frame(j,i)
                    if i>=94:settled=im
                else:
                    im=settled.copy()
                    x=74+j*207
                    ImageDraw.Draw(im).rectangle((x,PROGRESS_Y,x+int(193*(i+1)/CARD_FRAMES),PROGRESS_Y+5),design.theme['accent'])
                im=wipe(im,previous,i,design.theme)
                if i==105:im.save(OUT/f'{j}.png')
                enc.stdin.write(im.tobytes())
            previous=im
        enc.stdin.close()
        if enc.wait() or scene.wait():raise RuntimeError('video export failed')
    validate_media(f)
    meta['music_track']=selected_music.name
    (OUT/'metadata.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2))
    return meta
