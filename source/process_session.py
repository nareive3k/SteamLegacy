"""Observe executables in the registered game directory.
Automatic upload requires a matching zero-exit Steam log in addition to the
process samples. Process disappearance alone requires explicit confirmation.
"""
import ctypes
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path
import cloud_session

MAX_START=180
MAX_SESSION=12*3600
QUIET=8
INTERVAL=2


def snapshot(folder):
    """Use macOS libproc executable paths; PID + start time distinguishes reuse."""
    folder=Path(folder).resolve(strict=True)
    lib=ctypes.CDLL('/usr/lib/libproc.dylib',use_errno=True)
    getpath=lib.proc_pidpath
    getpath.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.c_uint32]
    getpath.restype=ctypes.c_int
    probe=ctypes.create_string_buffer(4096)
    if getpath(os.getpid(),probe,len(probe))<=0 or not probe.value.startswith(b'/'):
        raise ValueError('libproc not available for current user')
    raw=subprocess.check_output(['/bin/ps','-ww','-axo','uid=,pid=,lstart=,comm='],
                                text=True,errors='surrogateescape',timeout=5,
                                env={**os.environ,'LC_ALL':'C'})
    result=set()
    for line in raw.splitlines():
        parts=line.split(None,7)
        # A dying process may already have an empty command. Its identity
        # still has to parse and libproc may still return the executable.
        if len(parts)<7:raise ValueError('invalid process snapshot')
        uid,pid=int(parts[0]),int(parts[1])
        if uid!=os.getuid() or pid<=0:continue
        buf=ctypes.create_string_buffer(4096)
        n=getpath(pid,buf,len(buf))
        # A process may disappear between ps and libproc. If ps already reports
        # an absolute executable use it conservatively (one extra poll at most).
        path=os.fsdecode(buf.value) if n>0 else (parts[7] if len(parts)==8 else '')
        if not path.startswith('/'):continue
        try:p=Path(path).resolve()
        except (OSError,RuntimeError):continue
        if folder in p.parents:result.add((pid,' '.join(parts[2:7]),str(p)))
    return result


def receipt_path(root,app):
    if not re.fullmatch(r'[1-9][0-9]{0,9}',str(app)):raise ValueError('invalid app')
    return Path(root)/('process-session-'+str(app)+'.json')


def write(path,data):
    fd,tmp=tempfile.mkstemp(prefix='.process-session-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:json.dump(data,f);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def read(root,app,token):
    path=receipt_path(root,app)
    if path.is_symlink():raise ValueError('linked receipt')
    data=json.loads(path.read_text())
    if not isinstance(data,dict) or data.get('app')!=str(app) or data.get('token')!=token:raise ValueError('invalid receipt')
    return data


def primary_log(root):
    # Steam and SteamLegacy are siblings in ~/Library/Application Support.
    # The Mojave console log reports removal but never proves exit code zero.
    return Path(root).parent/'Steam/logs/gameprocess_log.txt'


def exit_evidence(root,data):
    cursor=data.get('log_cursor')
    if not cursor:return 'unknown'
    try:
        text=cloud_session.appended(primary_log(root),cursor)
        return cloud_session.classify(text,data['app'],data.get('observed_pids',[]))
    except (OSError,ValueError,TypeError):
        return 'unknown'


def arm(root,app,folder,save_snapshot=None):
    folder=Path(folder).resolve(strict=True)
    if snapshot(folder):raise ValueError('game already running')
    token=secrets.token_hex(24)
    try:cursor=cloud_session.cursor(primary_log(root))
    except (OSError,ValueError):cursor=None
    write(receipt_path(root,app),dict(app=str(app),token=token,folder=str(folder),
          state='armed',created=time.time(),save_snapshot=save_snapshot,log_cursor=cursor))
    return token


def watch(root,app,token,owner):
    data=read(root,app,token)
    if data['state']!='armed' or not 0<=time.time()-data['created']<=MAX_START:return 2
    start=time.monotonic();last_seen=None;observations=0;observed={}
    while time.monotonic()-start<MAX_SESSION:
        os.kill(owner,0)
        current=snapshot(data['folder']);now=time.monotonic()
        if current:
            for pid,started,_ in current:
                # Steam's event records do not distinguish reused PID numbers.
                if observed.setdefault(pid,started)!=started:return 2
            observations+=1;last_seen=now
        elif last_seen is not None and now-last_seen>=QUIET:
            if observations<2:return 2
            result=dict(data,observed_pids=sorted(observed),ended=time.time())
            evidence=exit_evidence(root,result)
            if evidence=='failed':return 2
            if read(root,app,token)!=data:return 2
            result['state']='normal' if evidence=='normal' else 'ended'
            write(receipt_path(root,app),result)
            return 0 if evidence=='normal' else 3
        elif last_seen is None and now-start>MAX_START:return 2
        time.sleep(INTERVAL)
    return 2


def exit_authorized(root,app,token,folder,confirmed=False):
    data=read(root,app,token)
    if data.get('state') not in ('normal','ended'):return False
    if data['folder']!=str(Path(folder).resolve(strict=True)):return False
    if not 0<=time.time()-data['ended']<=MAX_SESSION or snapshot(folder):return False
    evidence=exit_evidence(root,data)
    if data['state']=='normal':return evidence=='normal'
    return confirmed is True and evidence!='failed'
