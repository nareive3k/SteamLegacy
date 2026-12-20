"""Read-only, bounded observation of Steam-owned game sessions.
Never infers normal exit from a disappearing PID. Unknown log formats fail closed.
Only an explicitly armed launch may be observed; no credentials or save bytes.
"""
import hashlib, json, os, re, stat, sys, time
from pathlib import Path

MAX_LOG=4*1024*1024
MAX_START=180
MAX_SESSION=12*3600

def log_path(home):
    return home/'Library/Application Support/Steam/logs/gameprocess_log.txt'

def arm(home):
    """Pin source and file identity at launch; fall back only if primary is absent."""
    primary=log_path(home)
    try:
        return json.dumps([primary.name,cursor(primary)],separators=(',',':'))
    except FileNotFoundError:
        alternate=primary.with_name('console_log.txt')
        return json.dumps([alternate.name,cursor(alternate)],separators=(',',':'))


def open_log(path):
    if any(p.is_symlink() for p in (path,*path.parents)):raise ValueError('linked log')
    # A FIFO at the optional log path must never block game launch.
    return os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb')


def cursor(path):
    with open_log(path) as f:
        a=os.fstat(f.fileno())
        if not stat.S_ISREG(a.st_mode):raise ValueError('invalid log')
        offset=a.st_size;f.seek(max(0,offset-256));tail=f.read(min(256,offset))
        if offset and not tail.endswith(b'\n'):raise ValueError('incomplete log')
        return json.dumps([a.st_dev,a.st_ino,offset,hashlib.sha256(tail).hexdigest()],separators=(',',':'))

def appended(path,token):
    dev,ino,offset,digest=json.loads(token)
    if type(offset) is not int or offset<0:raise ValueError('bad cursor')
    with open_log(path) as f:
        a=os.fstat(f.fileno())
        if not stat.S_ISREG(a.st_mode) or (a.st_dev,a.st_ino)!=(dev,ino) or not offset<=a.st_size<=offset+MAX_LOG:raise ValueError('log changed')
        f.seek(max(0,offset-256))
        if hashlib.sha256(f.read(min(256,offset))).hexdigest()!=digest:raise ValueError('log replaced')
        f.seek(offset);data=f.read(MAX_LOG+1)
    if len(data)>MAX_LOG:raise ValueError('log limit')
    # Ignore incomplete final lines until Steam flushes them.
    return data[:data.rfind(b'\n')+1].decode('utf-8','replace')

def classify(text,app,observed_pids=None):
    """With a process sample, require coverage of every observed game PID.

    Steam may additionally track launchers that exit between samples. These
    still need a clean exit. Explicit crashes and relaunches veto the upload
    even if a different event was missing or malformed.
    """
    app=str(app)
    if not re.fullmatch(r'[1-9][0-9]{0,9}',app):raise ValueError('invalid app')
    prefix=r'^\[[^\]\r\n]+\]\s*'
    add=re.compile(prefix+r'AppID '+app+r' adding PID (\d+) as a tracked process(?:\s|$)')
    end=re.compile(prefix+r'AppID '+app+r' no longer tracking PID (\d+), exit code (-?\d+)\s*$')
    remove=re.compile(prefix+r'Remove '+app+r' from running list\s*$')
    lines=text.splitlines()
    if observed_pids is not None:
        removed=False
        for line in lines:
            m=end.match(line)
            if m and m[2]!='0':return 'failed'
            if removed and (add.match(line) or remove.match(line)):return 'failed'
            if remove.match(line):removed=True
    active=set();seen=set();finished=False
    for line in lines:
        m=add.match(line)
        if m:
            if finished or m[1] in seen:return 'unknown'
            active.add(m[1]);seen.add(m[1]);continue
        m=end.match(line)
        if m:
            if finished or m[1] not in active or m[2]!='0':return 'unknown'
            active.remove(m[1]);continue
        if remove.match(line):
            if not seen or active or finished:return 'unknown'
            finished=True
    if finished:
        if observed_pids is not None and (not observed_pids or not set(map(str,observed_pids))<=seen):
            return 'unknown'
        return 'normal'
    return 'running' if seen else 'waiting'

def classify_console(text,app):
    """Mojave Steam console records process lifetime, not exit status."""
    app=str(app)
    if not re.fullmatch(r'[1-9][0-9]{0,9}',app):raise ValueError('invalid app')
    prefix=r'^\[[^\]\r\n]+\]\s*'
    add=re.compile(prefix+r'Game process added\s*:\s*AppID '+app+r' ProcID ([1-9][0-9]*)\s*$')
    end=re.compile(prefix+r'Game process removed\s*:\s*AppID '+app+r' ProcID ([1-9][0-9]*)\s*$')
    completed=re.compile(prefix+r'GameAction \[AppID '+app+r', ActionID [0-9]+\] : LaunchApp changed task to Completed\s*$')
    active=set();seen=set();complete=False;finished=False
    for line in text.splitlines():
        m=add.match(line)
        if m:
            if finished or m[1] in seen:return 'unknown'
            active.add(m[1]);seen.add(m[1]);continue
        m=end.match(line)
        if m:
            if finished or m[1] not in active:return 'unknown'
            active.remove(m[1]);finished=not active;continue
        if completed.match(line):
            if finished or not active or complete:return 'unknown'
            complete=True
    if finished:return 'ended' if complete else 'unknown'
    return 'running' if seen else 'waiting'


def observe(home,app,token):
    source=json.loads(token)
    if not isinstance(source,list):raise ValueError('invalid source')
    if len(source)==4: # old tokens always refer to the original primary log
        return classify(appended(log_path(home),token),app)
    if len(source)!=2 or source[0] not in ('gameprocess_log.txt','console_log.txt') or not isinstance(source[1],str):raise ValueError('invalid source')
    text=appended(log_path(home).with_name(source[0]),source[1])
    return (classify_console if source[0]=='console_log.txt' else classify)(text,app)


def exit_authorized(home,app,token,confirmed=False):
    state=observe(home,app,token)
    return state=='normal' or (confirmed is True and state=='ended')

def watch(home,app,token,owner):
    start=time.monotonic()
    while time.monotonic()-start<MAX_SESSION:
        try:
            os.kill(owner,0);state=observe(home,app,token)
        except (OSError,ValueError,TypeError):return 2
        if state=='normal':return 0
        if state=='ended':return 3 # process removed, exit code unavailable; ask user
        if state=='unknown' or (state=='waiting' and time.monotonic()-start>MAX_START):return 2
        time.sleep(2)
    return 2

if __name__=='__main__':
    import process_session, subprocess
    try:sys.exit(process_session.watch(Path.home()/'Library/Application Support/SteamLegacy',sys.argv[1],sys.argv[2],int(sys.argv[3])))
    except (IndexError,ValueError,OSError,TypeError,KeyError,subprocess.SubprocessError):sys.exit(2)
