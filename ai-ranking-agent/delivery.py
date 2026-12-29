import json, os, base64, hashlib, re
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError
from cryptography.fernet import Fernet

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

def authorize():
    if os.environ.get('AI_RIGHTS')!='confirmed' or not os.environ.get('AA_LOGO'): raise ValueError('Confirm rights and configure AA logo')
    wanted=os.environ['AI_CHANNEL_ID']
    if not re.fullmatch(r'UC[\w-]{22}',wanted): raise ValueError('AI channel ID')
    oauth=json.loads(os.environ['AI_OAUTH'])
    form={k:oauth[k] for k in ('client_id','client_secret','refresh_token')}
    form['grant_type']='refresh_token'
    with urlopen('https://oauth2.googleapis.com/token',urlencode(form).encode(),timeout=30) as r:
        token=json.load(r)['access_token']
    channels=api('https://www.googleapis.com/youtube/v3/channels?part=id&mine=true',token)['items']
    if [c['id'] for c in channels]!=[wanted]: raise ValueError('Wrong channel')
    return token

def upload(token,meta,mode):
    if mode not in ('private','public'): raise ValueError('privacy')
    if len(meta['title'])>100 or any(c in meta['title'] for c in '<>'): raise ValueError('title')
    payload={'snippet':dict(meta,categoryId='28',defaultLanguage='zh-Hans'),'status':dict(privacyStatus=mode)}
    boundary='ftVideoAa819'
    body=(f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'+json.dumps(payload)+f'\r\n--{boundary}\r\nContent-Type: video/mp4\r\n\r\n').encode()+Path('out/short.mp4').read_bytes()+f'\r\n--{boundary}--\r\n'.encode()
    r=api('https://www.googleapis.com/upload/youtube/v3/videos?uploadType=multipart&part=snippet,status&notifySubscribers=false',token,body,'POST','multipart/related; boundary='+boundary)
    if r['snippet']['channelId']!=os.environ['AI_CHANNEL_ID'] or r['status']['privacyStatus']!=mode: raise ValueError('Check YouTube Studio')
    return r['id']
