"""Future Tech Shorts. Compose type and charts at 1080p and stream frames to FFmpeg."""
import base64, io, json, os, math, sys, subprocess as sp
from functools import lru_cache
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont,ImageChops
from boards import TITLES,METRICS

REPO_ROOT=Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import audio_pool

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
FACES=['/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
       '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
       '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf']
@lru_cache(160)
def font(i,n):
    return ImageFont.truetype(FACES[i],n,index=2 if i==0 else 0)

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

def model(im,x,y,s,width,size,height):
    if font(1 if s.isascii() else 0,size).getlength(s)<width*1.23:
        label(im,x,y,s,size,WHITE,width,1)
        return
    options=[i for i,c in enumerate(s) if c in ' /-'] or [len(s)//2]
    i=min(options,key=lambda k:abs(k-len(s)/2))
    if s[i]!=' ': i+=1
    for j,line in enumerate((s[:i],s[i:])):
        label(im,x,y+(j-.5)*height,line.strip(),min(size,int(height*.91)),WHITE,width,1)

def fmt(v):
    return f'{v:.6f}'.rstrip('0').rstrip('.')

def ease(x):
    return 1-(1-max(0,min(1,x)))**4

def slashes(im,x,y,n=3,scale=1,col=LIME):
    d=ImageDraw.Draw(im)
    for i in range(n):
        a=x+int(i*24*scale)
        d.polygon([(a,y+22*scale),(a+19*scale,y-22*scale),(a+36*scale,y-22*scale),(a+17*scale,y+22*scale)],col)

@lru_cache(4)
def backdrop(j):
    # Precompute a soft, off-axis pool of light.
    small=Image.new('RGB',(135,240))
    pixels=[]
    for y in range(240):
        for x in range(135):
            v=math.exp(-((x-131)/68)**2-((y-[88,5,64,188][j])/75)**2)
            u=math.exp(-((x+12)/85)**2-((y-205)/60)**2)
            pixels.append((9+int(46*v+14*u),9+int(34*v+12*u),18+int(107*v+29*u)))
    small.putdata(pixels)
    return small.resize((W,H),Image.Resampling.BICUBIC)

def trim(v):
    return f'{v:.2f}'.rstrip('0').rstrip('.')

PROGRESS_Y=1368
METRIC_Y=1426
ATTRIBUTION_Y=1488

def ribbon(im,y,text):
    ImageDraw.Draw(im).polygon([(72,y-48),(896,y-48),(860,y+48),(72,y+48)],LIME)
    label(im,100,y,text,44,INK,740)

def track(im,y,ratio,progress,hot=False):
    d=ImageDraw.Draw(im)
    x=166
    end=x+int(714*ratio*progress)
    d.rectangle((x,y,880,y+24),'#2a2a40')
    if end<=x:return
    d.rectangle((x,y,end,y+24),LIME if hot else VIOLET)
    for dx in (19,35,51):
        if end-dx>x+16:d.line((end-dx,y,end-dx-11,y+24),INK,5)

class Design:
    def __init__(self,b,date,news,demo,old=None):
        self.b,self.date,self.demo,self.news=b,date,demo,news
        self.t=t=b['t']
        self.rows=b['rows'][:5]
        self.first,self.second=self.rows[:2]
        self.tie=self.second['rank']==1
        self.metric=METRICS[t]+(' v'+b['v'] if b['v'] else '')
        self.title=['全球智能榜','模型输出速度榜','国产模型智能榜','高分低价榜','开放权重榜','AI 文生图榜','AI 文生视频榜'][t]
        self.unit=['智能分','Token / 秒','智能分','美元 / 百万 Token','智能分','Elo','Elo'][t]
        self.note=['综合智能分','平均每秒输出的 Token 数','已收录中国厂商的模型配置','智能分达最高分九成，按价格升序','已收录的开放权重配置','文生图盲选评分','文生视频盲选评分'][t]
        self.old=old
        past={x['id']:x['rank'] for x in old['rows']} if old else {}
        self.change=max(((past[x['id']]-x['rank'],x) for x in self.rows if x['id'] in past and past[x['id']]!=x['rank']),default=None,key=lambda a:abs(a[0]))
        self.logo=None
        if not demo and os.getenv('AA_LOGO'):
            self.logo=Image.open(io.BytesIO(base64.b64decode(os.environ['AA_LOGO']))).convert('RGBA')
            self.logo.thumbnail((240,60))
        self.bases=[self.base(j) for j in range(4)]

    def val(self,r):
        return ('$' if self.t==3 else '')+fmt(r['c'] or r['s'])

    def base(self,j):
        im=backdrop(j).copy()
        d=ImageDraw.Draw(im)
        slashes(im,73,167)
        label(im,176,167,'未来科技',39)
        label(im,366,167,'AI DAILY',30,VIOLET,220,2)
        label(im,890,167,self.date.replace('-','.'),33,WHITE,290,2,True)
        d.line((74,229,890,229),EDGE,2)
        for k in range(4):
            x=74+k*207
            d.rectangle((x,PROGRESS_Y,x+193,PROGRESS_Y+5),EDGE)
            if k<j:d.rectangle((x,PROGRESS_Y,x+193,PROGRESS_Y+5),LIME)
        label(im,74,METRIC_Y,self.metric,30,SOFT,815,2)
        if self.demo:
            label(im,74,ATTRIBUTION_Y,'模拟数据   /   仅供预览',30,SOFT,815)
        else:
            label(im,74,ATTRIBUTION_Y,'Source: Artificial Analysis',28,WHITE,505,1)
            if self.logo: im.paste(self.logo,(890-self.logo.width,ATTRIBUTION_Y-self.logo.height//2),self.logo)
        return im

    def hero(self,im,orb):
        if orb:
            im.paste(orb,(391,274),orb)
        a,z=self.first,self.second
        label(im,68,360,self.title,107)
        label(im,74,497,self.news or ('并列第一' if self.tie else '今日榜首'),46,LIME,460)
        label(im,60,712,self.val(a),222,WHITE,518,1)
        label(im,78,888,self.unit,53,VIOLET,447)
        model(im,69,1072,a['name'],815,104,78)
        text=self.note
        if self.t==1 and not self.tie: text=f"比第二名每秒多输出 {fmt(a['s']-z['s'])} 个 Token"
        if self.t==3: text='每百万 Token · 输入 80% + 输出 20%'
        ribbon(im,1258,text)

    def standings(self,im,s):
        label(im,72,346,self.title,86,WHITE,635)
        label(im,892,346,'TOP 5',47,LIME,175,1,True)
        label(im,74,454,self.note+'   /   '+self.unit if self.t!=1 else self.note,36,SOFT,815)
        peak=max(x['c'] or x['s'] for x in self.rows)
        for i,x in enumerate(self.rows):
            y=574+158*i
            hot=x['rank']==1
            label(im,72,y,str(x['rank']).zfill(2),49,LIME if hot else VIOLET,81,2)
            model(im,165,y,x['name'],512,56,46)
            label(im,886,y,self.val(x),58,LIME if hot else WHITE,189,1,True)
            track(im,y+64,(x['c'] or x['s'])/peak,ease((s-i*.11)/1.1),hot)

    def compare(self,im,s):
        a,z=self.first,self.second
        av,zv=(x['c'] or x['s'] for x in (a,z))
        gap=abs(av-zv)
        text='前两名相差多少？'
        if self.t==1:text='第一名快多少？'
        if self.t==3:text='最低价能省多少？'
        label(im,70,350,text,93)
        label(im,73,482,self.title+'   /   '+self.unit,39,VIOLET,815)
        for i,x in enumerate((a,z)):
            y=616+220*i
            label(im,73,y,str(x['rank']).zfill(2),50,LIME if not i else VIOLET,80,2)
            model(im,165,y,x['name'],494,57,52)
            label(im,880,y,self.val(x),64,LIME if not i else WHITE,198,1,True)
            track(im,y+78,(x['c'] or x['s'])/max(av,zv),ease(s/1.55),not i)
        if self.tie:
            label(im,72,1118,'两者并列第一',98,LIME,815)
        elif self.t in (1,3):
            label(im,67,1110,f"{gap/zv:.1%}",149,LIME,822,1)
            label(im,74,1268,('每百万 Token 省 $' if self.t==3 else '每秒多输出 ')+fmt(gap)+(' 个 Token' if self.t==1 else ''),48,WHITE,815)
        else:
            label(im,68,1118,fmt(gap),156,LIME,808,1)
            label(im,73,1272,'前两名的'+self.unit+'差距',49,WHITE,815)

    def finish(self,im,s):
        a,z=self.first,self.rows[-1]
        if self.change:
            delta,x=self.change
            label(im,70,354,'前五名次变化',94)
            label(im,75,494,self.old['date']+'  →  '+self.date,40,SOFT,815)
            model(im,70,692,x['name'],824,95,82)
            label(im,70,948,f"第 {x['rank']+delta} 名   →   第 {x['rank']} 名",86,LIME,820)
            ribbon(im,1246,('上升' if delta>0 else '下降')+str(abs(delta))+' 位   /   '+self.title)
        elif self.t==1:
            label(im,70,346,'输出 1,000 个 Token',82)
            label(im,73,480,'要等多久？',92,LIME)
            for i,x in enumerate((a,z)):
                y=656+i*284
                label(im,75,y,str(x['rank']).zfill(2),48,VIOLET,80,2)
                model(im,166,y,x['name'],707,59,49)
                label(im,161,y+118,trim(1000/x['s'])+' 秒',80,LIME if not i else WHITE,720)
                track(im,y+198,z['s']/x['s'],ease(s/1.35),not i)
            label(im,75,1284,'按平均速度估算，不含首个 Token 等待时间',36,SOFT,815)
        else:
            label(im,73,356,'前五门槛',106)
            label(im,73,490,f"{self.title}   /   共比较 {self.b['n']} 个配置",42,SOFT,815)
            label(im,68,742,self.val(z),188,LIME,821,1)
            label(im,75,912,self.unit,47,VIOLET,815)
            model(im,69,1078,z['name'],822,90,78)
            ribbon(im,1258,'输入 80% + 输出 20%   /   按价格升序' if self.t==3 else self.note)

    def frame(self,j,i,orb=None):
        im=self.bases[j].copy()
        if j==0:self.hero(im,orb)
        else:(self.standings,self.compare,self.finish)[j-1](im,i/30)
        x=74+j*207
        ImageDraw.Draw(im).rectangle((x,PROGRESS_Y,x+int(193*(i+1)/CARD_FRAMES),PROGRESS_Y+5),LIME)
        return im

    def metadata(self):
        return dict(title=f"{self.news or TITLES[self.t]}｜{self.first['name']} {'并列' if self.tie else ''}第一 · {self.date} #Shorts",
                    description=f"{self.metric} · {self.date}\n{self.note}\n"+('频道自算，百万 Token 按输入八成、输出两成计价，按价格升序。\n' if self.t==3 else '')+"Source: Artificial Analysis (https://artificialanalysis.ai/)\n#未来科技 #AI")

def cards(*args):
    OUT.mkdir(exist_ok=True)
    design=Design(*args)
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

def wipe(im,previous,i):
    if i>=15 or previous is None:return im
    x=round(-430+1900*(.5-.5*math.cos(i/15*math.pi)))
    canvas=previous.copy()
    mask=Image.new('1',im.size,0)
    ImageDraw.Draw(mask).polygon([(-500,0),(x+325,0),(x,H),(-500,H)],1)
    canvas.paste(im,(0,0),mask)
    d=ImageDraw.Draw(canvas)
    for off,w,col in [(0,90,LIME),(90,25,INK),(115,14,VIOLET)]:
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


def render(*args, music_file=None, last_track=None):
    OUT.mkdir(exist_ok=True)
    design=Design(*args)
    meta=design.metadata()
    (OUT/'metadata.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2))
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
                    ImageDraw.Draw(im).rectangle((x,PROGRESS_Y,x+int(193*(i+1)/CARD_FRAMES),PROGRESS_Y+5),LIME)
                im=wipe(im,previous,i)
                if i==105:im.save(OUT/f'{j}.png')
                enc.stdin.write(im.tobytes())
            previous=im
        enc.stdin.close()
        if enc.wait() or scene.wait():raise RuntimeError('video export failed')
    validate_media(f)
    return meta
