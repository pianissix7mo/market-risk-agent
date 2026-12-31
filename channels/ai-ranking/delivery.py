import json, os, base64, hashlib, re, sys
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError
from cryptography.fernet import Fernet
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared import youtube_metadata

def api(url,token,body=None,method=None,kind='application/json'):
    headers={'Authorization':'Bearer '+token,'Content-Type':kind}
    with urlopen(Request(url,data=body,headers=headers,method=method),timeout=120) as r:
        return json.load(r)

class State:
    branch='ai-ranking-state'
    def __init__(self):
        self.token=os.environ['GH_TOKEN']
        self.url='https://api.github.com/repos/'+os.environ['GITHUB_REPOSITORY']+'/contents/ai-history.enc'
        self.cipher=Fernet(base64.urlsafe_b64encode(hashlib.sha256(('future-tech-state:'+os.environ['AA_API_KEY']).encode()).digest()))
        self.sha=None
        try:
            r=api(self.url+'?ref='+self.branch,self.token)
        except HTTPError as e:
            if e.code!=404: raise
            self.data={}
        else:
            self.sha=r['sha']
            self.data=json.loads(self.cipher.decrypt(base64.b64decode(r['content'])))
    def save(self):
        payload=self.cipher.encrypt(json.dumps(self.data).encode())
        body=dict(branch=self.branch,message='Update encrypted Future Tech state',content=base64.b64encode(payload).decode())
        if self.sha: body['sha']=self.sha
        self.sha=api(self.url,self.token,json.dumps(body).encode(),'PUT')['content']['sha']

def _dedicated_binding_selected():
    return bool(os.getenv('AI_RANKING_CHANNEL_ID') or os.getenv('AI_RANKING_REFRESH_TOKEN'))


def expected_channel_id():
    # If either new binding field has been configured, require the entire new
    # binding. Never mix a new ID/token with even the AI-only legacy pair.
    name = 'AI_RANKING_CHANNEL_ID' if _dedicated_binding_selected() else 'AI_CHANNEL_ID'
    wanted = os.getenv(name, '').strip()
    if not re.fullmatch(r'UC[\w-]{22}', wanted): raise ValueError('Missing or invalid '+name)
    return wanted


def authorize():
    if not os.environ.get('AA_LOGO'): raise ValueError('Missing attribution logo')
    wanted=expected_channel_id()
    if _dedicated_binding_selected():
        oauth = dict(client_id=os.getenv('YOUTUBE_CLIENT_ID', ''),
                     client_secret=os.getenv('YOUTUBE_CLIENT_SECRET', ''),
                     refresh_token=os.getenv('AI_RANKING_REFRESH_TOKEN', ''))
    else:
        # AI_OAUTH and AI_CHANNEL_ID were already dedicated to this channel.
        oauth=json.loads(os.getenv('AI_OAUTH') or '{}')
    form={k:str(oauth.get(k) or '').strip() for k in ('client_id','client_secret','refresh_token')}
    if not all(form.values()): raise ValueError('Missing dedicated AI OAuth binding')
    form['grant_type']='refresh_token'
    with urlopen('https://oauth2.googleapis.com/token',urlencode(form).encode(),timeout=30) as r:
        token=json.load(r)['access_token']
    channels=api('https://www.googleapis.com/youtube/v3/channels?part=id&mine=true',token)['items']
    if [c['id'] for c in channels]!=[wanted]: raise ValueError('Wrong channel')
    return token

def upload(token,meta,mode):
    if mode not in ('private','public'): raise ValueError('privacy')
    meta=dict(meta)
    # Music is an internal publication-receipt field, not a YouTube snippet property.
    meta.pop('music_track', None)
    title,description=youtube_metadata.normalize(meta['title'],meta.get('description',''))
    meta['title']=title
    if 'description' in meta: meta['description']=description
    payload={'snippet':dict(meta,categoryId='28',defaultLanguage='zh-Hans'),'status':dict(privacyStatus=mode)}
    boundary='ftVideoAa819'
    body=(f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'+json.dumps(payload)+f'\r\n--{boundary}\r\nContent-Type: video/mp4\r\n\r\n').encode()+Path('out/short.mp4').read_bytes()+f'\r\n--{boundary}--\r\n'.encode()
    r=api('https://www.googleapis.com/upload/youtube/v3/videos?uploadType=multipart&part=snippet,status&notifySubscribers=false',token,body,'POST','multipart/related; boundary='+boundary)
    if r['snippet']['channelId']!=expected_channel_id() or r['status']['privacyStatus']!=mode: raise ValueError('Check YouTube Studio')
    return r['id']
