import json, os, base64, hashlib, re, sys, time
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from cryptography.fernet import Fernet
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared import youtube_metadata

def api(url,token,body=None,method=None,kind='application/json',timeout=120):
    headers={'Authorization':'Bearer '+token,'Content-Type':kind}
    with urlopen(Request(url,data=body,headers=headers,method=method),timeout=timeout) as r:
        return json.load(r)

STATE_ATTEMPTS = 3
STATE_TIMEOUT = 30


def blob_sha(payload):
    """GitHub Contents API identifies the exact stored Git blob."""
    return hashlib.sha1(b"blob " + str(len(payload)).encode() + b"\0" + payload).hexdigest()


def transient_state_error(exc):
    if isinstance(exc, HTTPError):
        return exc.code in (408, 409, 422, 429) or 500 <= exc.code < 600
    return isinstance(exc, (URLError, OSError, ValueError, KeyError, TypeError, AttributeError))


class State:
    branch='ai-ranking-state'

    def __init__(self):
        self.token=os.environ['GH_TOKEN']
        self.url='https://api.github.com/repos/'+os.environ['GITHUB_REPOSITORY']+'/contents/ai-history.enc'
        self.cipher=Fernet(base64.urlsafe_b64encode(hashlib.sha256(('future-tech-state:'+os.environ['AA_API_KEY']).encode()).digest()))
        self.sha, self._prior_payload, self.data = self._read_remote()

    def _read_remote(self):
        try:
            result=api(self.url+'?ref='+self.branch,self.token,timeout=STATE_TIMEOUT)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            return None, None, {}
        payload = base64.b64decode(result['content'])
        sha = result['sha']
        if sha != blob_sha(payload):
            raise ValueError("AI state blob checksum mismatch")
        data = json.loads(self.cipher.decrypt(payload))
        if not isinstance(data, dict):
            raise ValueError("AI state must be a JSON object")
        return sha, payload, data

    def _read_after_uncertain_write(self):
        # A failed read is not proof of permission to retry the write.
        for attempt in range(2):
            try:
                return self._read_remote()
            except Exception as exc:
                if attempt == 1 or not transient_state_error(exc):
                    raise RuntimeError("Cannot verify uncertain AI state write; reconcile before retry") from None
                time.sleep(1)

    def save(self):
        """Retry only the exact same CAS write, never merge a newer state.

        An encrypted payload is randomized; construct it once and retain its
        exact bytes. If GitHub accepted it but the response was lost, the
        readback proves that exact write committed. Otherwise retry only when
        the original SHA *and* bytes are still present.
        """
        prior_sha, prior_payload = self.sha, self._prior_payload
        payload=self.cipher.encrypt(json.dumps(self.data).encode())
        wanted_sha=blob_sha(payload)
        body=dict(branch=self.branch,message='Update encrypted Future Tech state',content=base64.b64encode(payload).decode())
        if prior_sha:
            body['sha']=prior_sha
        request_body=json.dumps(body).encode()
        for attempt in range(STATE_ATTEMPTS):
            try:
                result=api(self.url,self.token,request_body,'PUT',timeout=STATE_TIMEOUT)
                if result['content']['sha'] != wanted_sha:
                    raise ValueError("Unexpected AI state write checksum")
            except Exception as exc:
                if not transient_state_error(exc):
                    raise
                remote_sha, remote_payload, _ = self._read_after_uncertain_write()
                if remote_sha == wanted_sha and remote_payload == payload:
                    self.sha, self._prior_payload = wanted_sha, payload
                    return
                if remote_sha != prior_sha or remote_payload != prior_payload:
                    raise RuntimeError("Concurrent AI state change; reconcile before retry") from None
                if attempt == STATE_ATTEMPTS-1:
                    raise RuntimeError("AI state write exhausted; original claim remains; reconcile before retry") from None
                time.sleep(attempt+1)
            else:
                self.sha, self._prior_payload = wanted_sha, payload
                return


def definitive_upload_rejection(exc):
    # A malformed/empty 403 (e.g. intermediary response) does not establish
    # that a video was never created. Leave the pending lock in that case.
    if not isinstance(exc, HTTPError):
        return False
    if exc.code in (400, 401):
        return True
    if exc.code != 403:
        return False
    try:
        content = exc.read(65537)
        if len(content) > 65536:
            return False
        parsed = json.loads(content)
        reasons = {entry["reason"] for entry in parsed["error"]["errors"]}
        known = {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded",
                 "uploadLimitExceeded", "forbidden", "insufficientPermissions", "youtubeSignupRequired",
                 "accessNotConfigured", "channelNotFound"}
        return bool(reasons) and reasons <= known
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return False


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
