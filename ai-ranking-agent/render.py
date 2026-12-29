import subprocess as sp, json, os, base64, io
from PIL import Image,ImageDraw,ImageFont
from functools import lru_cache
from pathlib import Path
from boards import TITLES,METRICS
OUT=Path('out')
@lru_cache(None)
def font(sz):
    return ImageFont.truetype('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',sz,index=2)
def fmt(v): return f'{v:.6f}'.rstrip('0').rstrip('.')
def cards(b,date,news,demo,old=None):
    OUT.mkdir(exist_ok=True)
    t=b['t']
    rows=b['rows'][:5]
    a,z=rows[:2]
    accent='#7ff7cf'
    light='#f4f7ff'
    grey='#acc0d4'
    blue='#8aafff'
    metric=METRICS[t]+(' v'+b['v'] if b['v'] else '')
    def value(x): return '$'+fmt(x['c']) if t==3 else fmt(x['s'])
    sub={2:'已收录中国厂商 · 按配置排名',3:'有报价样本中，得分达到最高分的 90%',4:'已收录的开放权重配置',5:'用户盲选 · Elo 评分',6:'用户盲选 · Elo 评分',1:'平均输出速度 · 每秒 Token 数'}.get(t,'按实测配置排名 · 分数越高越好')
    def label(x,y,s,size,color=light,w=835,right=False):
        while font(size).getlength(s)>w and size>22: size-=1
        if font(size).getlength(s)>w: raise ValueError('label too wide')
        d.text((x,y),s,font=font(size),fill=color,anchor='rm' if right else 'lm')
    def bar(x,y,w,frac,col):
        d.rounded_rectangle((x,y,x+w,y+18),9,'#243753')
        d.rounded_rectangle((x,y,x+max(3,w*frac),y+18),9,col)
    def model(y,s):
        if font(68).getlength(s)<820: label(78,y,s,68)
        else:
            words=s.split(' ')
            if len(words)==1: label(78,y,s,60)
            else:
                k=min(range(1,len(words)), key=lambda i:abs(len(' '.join(words[:i]))-len(s)/2))
                label(78,y-40,' '.join(words[:k]),59)
                label(78,y+40,' '.join(words[k:]),59)
    for j in range(4):
        im=Image.new('RGB',(1080,1920),'#091323')
        d=ImageDraw.Draw(im)
        for y in range(0,1920,80): d.line((0,y,1080,y),'#101e32')
        for x in range(0,1080,80): d.line((x,0,x,1920),'#101e32')
        for i in range(4): bar(78+i*212,144,194,1,accent if i<=j else '#26384f')
        label(78,237,'未来科技   /   AI DAILY',36,accent)
        label(910,237,date,33,grey,right=True)
        label(78,378,TITLES[t],100)
        label(78,492,sub,37,grey)
        d.rounded_rectangle((55,585,948,1405),46,'#11223a',outline='#2b425f',width=2)
        if j==0:
            label(85,675,news or ('并列第一' if z['rank']==1 else '今日榜首'),44,accent)
            model(881,a['name'])
            label(78,1110,value(a),164,accent)
            label(85,1300,'美元 / 百万 Token' if t==3 else metric,36,grey)
        elif j==1:
            peak=max(r['c'] or r['s'] for r in rows)
            for i,x in enumerate(rows):
                y=673+i*155
                col=accent if x['rank']==1 else blue
                label(87,y,str(x['rank']).zfill(2),38,col)
                label(167,y,x['name'],43,light,560)
                label(907,y,value(x),43,col,160,True)
                bar(167,y+54,735,(x['c'] or x['s'])/peak,col)
        elif j==2:
            label(86,675,'前两项对比',47,accent)
            for i,x in enumerate(rows[:2]):
                label(85,836+i*238,x['name'],54)
                label(85,934+i*238,value(x)+('   /   智能分 '+fmt(x['s']) if t==3 else ''),55,blue)
            gap=abs((a['c'] or a['s'])-(z['c'] or z['s']))
            label(85,1320,'差距   '+('$' if t==3 else '')+fmt(gap),44,accent)
        else:
            past={x['id']:x['rank'] for x in old['rows']} if old else {}
            changes=[(past[x['id']]-x['rank'],x) for x in rows if x['id'] in past and past[x['id']]!=x['rank']]
            if changes:
                delta,x=max(changes,key=lambda pair:abs(pair[0]))
                label(85,680,'与上次同榜记录相比',42,accent)
                model(900,x['name'])
                label(85,1160,('上升' if delta>0 else '下降')+str(abs(delta))+' 位',85,accent)
                label(85,1300,old['date']+'   →   '+date,37,grey)
            else:
                label(85,680,'前五门槛',47,accent)
                model(869,rows[-1]['name'])
                label(85,1085,value(rows[-1]),104,blue)
                label(85,1300,'本次共比较 '+str(b['n'])+' 个配置',40,grey)
        label(78,1482,'美元 / 百万 Token · 输入 80% + 输出 20%' if t==3 else metric,33,grey)
        if demo: label(78,1575,'模拟数据   /   仅供预览',37,'#ffbf78')
        else:
            label(78,1560,'Source: Artificial Analysis',31,grey,510)
            if os.getenv('AA_LOGO'):
                logo=Image.open(io.BytesIO(base64.b64decode(os.environ['AA_LOGO']))).convert('RGBA')
                logo.thumbnail((300,78))
                im.paste(logo,(610,1520),logo)
            else: label(78,1620,'内部预览',28,grey)
        im.save(OUT/f'{j}.png')
    return dict(title=f"{news or TITLES[t]}｜{a['name']} {'并列' if z['rank']==1 else ''}第一 · {date} #Shorts",
                description=f"{metric} · {date}\n{sub}\n"+('频道自算，百万 Token 按输入八成、输出两成计价，按价格升序。\n' if t==3 else '')+"Source: Artificial Analysis (https://artificialanalysis.ai/)\n#未来科技 #AI")

def render(*args):
    meta=cards(*args)
    (OUT/'metadata.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2))
    cmd=['ffmpeg','-loglevel','error','-y']
    for j in range(4): cmd+=['-loop','1','-framerate','30','-t','5','-i',str(OUT/f'{j}.png')]
    filters=''.join(f'[{i}:v]format=yuv420p[v{i}];' for i in range(4))
    filters+='[v0][v1][v2][v3]concat=n=4:v=1:a=0[base];color=c=0x7ff7cf:s=1080x8:r=30:d=20[line];[base][line]overlay=x=-1080+54*t:y=0:shortest=1'
    f=str(OUT/'short.mp4')
    sp.run(cmd+['-filter_complex',filters,'-c:v','libx264','-threads','4','-preset','veryfast','-crf','17','-movflags','+faststart',f],check=True)
    v=json.loads(sp.check_output(['ffprobe','-v','error','-show_streams','-of','json',f]))['streams'][0]
    if (v['width'],v['height'],v['codec_name'],int(v['nb_frames']))!=(1080,1920,'h264',600): raise ValueError('media validation')
    return meta
