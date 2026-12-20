"""Apply the existing optimization profile before a cold Steam launch only.
Never writes a live client's config; never terminates Steam or edits binaries.
Global cloud key is a pilot based on the roaming Steam configuration format.
"""
import json, os, re, stat, sys, tempfile
from pathlib import Path
import onboarding as o
import native_bridge as nb
from cloud_slot import safe, need, Stop
from backend import official_steam_running

GLOBAL='UserRoamingConfigStore/Software/Valve/Steam/CloudEnabled'
FRIEND_FLAGS=('StartupState.Friends','AutoSignIntoFriends','SignIntoFriends','Notifications_ShowIngame','Notifications_ShowOnline','Notifications_ShowMessage','Notifications_EventsAndAnnouncements','Sounds_PlayIngame','Sounds_PlayOnline','Sounds_PlayMessage','Sounds_EventsAndAnnouncements')
LOCAL_PROFILE=[('UserLocalConfigStore/Software/Valve/Steam/StartupPage','1')]+[('UserLocalConfigStore/friends/'+key,'0') for key in FRIEND_FLAGS]
ROAM_PROFILE=[(GLOBAL,'0'),('UserRoamingConfigStore/Software/Valve/Steam/SteamDefaultDialog','#app_games')]
LOCAL='UserLocalConfigStore/Software/Valve/Steam/CloudEnabled'


# The newer Friends & Chat UI stores its preferences as an escaped JSON scalar.
# Only touch an existing well-formed object; preserve all unrelated values.
FRIEND_JSON_FLAGS=('bSignIntoFriends','bRememberOpenChats','bNotifications_EventsAndAnnouncements',
    'bNotifications_ShowChatRoomNotification','bNotifications_ShowIngame','bNotifications_ShowMessage',
    'bNotifications_ShowOnline','bSounds_EventsAndAnnouncements','bSounds_PlayChatRoomNotification',
    'bSounds_PlayIngame','bSounds_PlayMessage','bSounds_PlayOnline')

def friends_json(raw):
    bom=b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
    text=raw.decode('utf-8-sig');nodes=o.scan(text)
    matches=[(k,v) for k,v in nodes.items() if k[-1:] == ('friendsuijson',) and 'friendsui' in k and v[0]=='value']
    for key,_ in matches:
        _,a,b=o.scan(text)[key]
        if a<1 or text[a-1]!='"' or text[b:b+1]!='"':continue
        try:
            data=json.loads(json.loads('"'+text[a:b]+'"'))
        except (ValueError,TypeError):continue
        if not isinstance(data,dict):continue
        new=dict(data)
        for k in FRIEND_JSON_FLAGS:new[k]=False
        if new==data:continue
        scalar=json.dumps(json.dumps(new,ensure_ascii=True,separators=(',',':')),ensure_ascii=True)[1:-1]
        text=text[:a]+scalar+text[b:]
        o.scan(text)
    return bom+text.encode('utf-8')


def atomic_config(path, data, mode):
    fd,tmp=tempfile.mkstemp(prefix='.sl-profile-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),mode);f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def apply(home, root, sid, running=official_steam_running, account=nb.official_account, dry_run=False):
    if not dry_run and running():return 'DEFERRED_RUNNING'
    if not re.fullmatch(r'\d{17}',str(sid)):return 'WAIT_ACCOUNT'
    account(home,str(sid))
    aid=int(sid)-76561197960265728
    need(0<aid<2**32,'Invalid account')
    base=nb.steam_base(home);user=base/'userdata'/str(aid)
    registry=base/'registry.vdf';local=user/'config/localconfig.vdf';roaming=user/'7/remote/sharedconfig.vdf'
    if not all(p.is_file() for p in (registry,local,roaming)):return 'WAIT_CONFIG'
    plans=[]
    for path,targets in ((registry,o.REG),(local,o.USER+LOCAL_PROFILE),(roaming,ROAM_PROFILE)):
        safe(path,home);st=path.lstat();need(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_uid==os.getuid(),'Unsafe configuration')
        raw=o.read(str(path))
        # If localconfig also contains the global key, keep both stores consistent.
        if path==local and tuple(LOCAL.lower().split('/')) in o.scan(raw.decode('utf-8-sig')):
            targets=list(targets)+[(LOCAL,'0')]
        new,_,_=o.transform(raw,targets)
        if path!=registry:new=friends_json(new)
        if new!=raw:plans.append((path,raw,new,st.st_mode&0o777))
    if not plans:return 'MATCH'
    if dry_run:return 'NEEDS_PROFILE'
    # All transformations validated before writes. Keep a private configuration backup,
    # not a copy of saves. Never print contents or credentials.
    backup=safe(root/'RuntimeProfileBackups',root);backup.mkdir(mode=0o700,exist_ok=True)
    need(backup.stat().st_uid==os.getuid() and backup.stat().st_mode&0o077==0,'Unsafe backup directory')
    batch=Path(tempfile.mkdtemp(prefix='profile-',dir=backup));records=[]
    for path,raw,new,mode in plans:
        name=str(len(records))+'.vdf';atomic_config(batch/name,raw,0o600)
        records.append(dict(path=str(path.relative_to(home)),backup=name,mode=mode,applied_sha=o.digest(new)))
    atomic_config(batch/'index.json',json.dumps(records).encode(),0o600)
    for path,raw,new,mode in plans:
        need(not running() and o.read(str(path))==raw,'Configuration changed; deferred')
        atomic_config(path,new,mode)
        need(o.read(str(path))==new,'Configuration verification failed')
    return 'APPLIED'


def main():
    try:
        home=Path.home();root=home/'Library/Application Support/SteamLegacy'
        sid=json.loads((root/'library.json').read_text()).get('steamid','')
        print(apply(home,root,sid,dry_run=sys.argv[1:]==['--check']))
    except FileNotFoundError:print('WAIT_ACCOUNT')
    except (OSError,ValueError,TypeError,Stop,o.Stop,nb.Stop):print('REVIEW_CONFIG')

if __name__=='__main__':main()
