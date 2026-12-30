import sys,re
from delivery import State
if __name__=='__main__':
    _,vid=sys.argv
    store=State()
    pending=store.data.pop('pending')
    if vid!='NO_UPLOAD':
        if not re.fullmatch(r'[\w-]{11}',vid): raise ValueError('video id')
        store.data.setdefault('sent',{})[pending['date']]=vid
        b=pending['board']
        store.data['last'][pending['mode']+str(b['t'])]=b
    store.save()
