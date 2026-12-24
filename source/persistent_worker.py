"""Private Unix socket bridge. GUI still sees one NSTask per operation."""
import os, sys, json, signal, time, subprocess, fcntl
from pathlib import Path
ROOT = Path.home() / 'Library/Application Support/SteamLegacy'

def endpoint(owner):
    return str(ROOT / ('cm44-%d.sock' % owner))

def proxy():
    import socket
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = os.getppid()
    path = endpoint(owner)
    lock = (ROOT/'worker.lock').open('a')
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: return 75
    def connect():
        s = socket.socket(socket.AF_UNIX)
        try: s.connect(path); return s
        except OSError: s.close(); return None
    s = connect()
    if s is None:
        child = subprocess.Popen([sys.executable, __file__, '--server', str(owner)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(100):
            time.sleep(.1)
            s = connect()
            if s is not None: break
            if child.poll() is not None: break
    if s is None: return 1
    cancelled = False
    def stop(*_):
        nonlocal cancelled
        cancelled = True
        try: s.sendall(b'!')
        except OSError: pass
    signal.signal(signal.SIGTERM, stop)
    with s:
        s.sendall(json.dumps({'args':sys.argv[1:], 'state':os.environ.get('STEAMLEGACY_STATE_ID'), 'limit':'0'}).encode()+b'\n')
        if cancelled: s.sendall(b'!')
        result = s.recv(16)
        return 1 if cancelled else int(result or b'1')

def preview_listener(owner,active,cache):
    import gevent
    from gevent import socket as gs
    from parallel_actions import endpoint,probe,TRANSFER_OPS
    path=endpoint(ROOT,owner)
    listener=gs.socket(gs.AF_UNIX)
    try:
        try:os.unlink(path)
        except FileNotFoundError:pass
        listener.bind(path);os.chmod(path,0o600);listener.listen(1)
        while True:
            conn,_=listener.accept()
            with conn:
                out=dict(ok=False,message='Нет активной загрузки или сессии Valve.')
                try:
                    conn.settimeout(4)
                    line=b''
                    while b'\n' not in line and len(line)<4096:
                        part=conn.recv(1024)
                        if not part:break
                        line+=part
                    args=json.loads(line)
                    if active.get('operation') in TRANSFER_OPS and cache.session is not None:
                        # Keep a reference to the transfer epoch. The primary
                        # server kills this preview before releasing its job.
                        active['preview']=gevent.spawn(probe,ROOT,cache.session,args)
                        job=active['preview']
                        job.join()
                        if job.successful() and isinstance(job.value,dict):out=job.value
                        else:out=dict(ok=False,message='Анализ завершён без результата. Повтори проверку.')
                except Exception:
                    out=dict(ok=False,message='Параллельный анализ не завершён.')
                finally:
                    active.pop('preview',None)
                try:conn.sendall(json.dumps(out,ensure_ascii=False).encode())
                except OSError:pass
    finally:
        listener.close()
        try:os.unlink(path)
        except FileNotFoundError:pass

def server(owner):
    # Import package before gevent sockets, as required by its transport.
    from pydepotdownloader import steam3_session
    import gevent
    from gevent import socket as gs
    import backend as b
    from session_cache import SessionCache
    b.CACHE = SessionCache()
    path = endpoint(owner)
    os.umask(0o077)
    active={}
    side=gevent.spawn(preview_listener,owner,active,b.CACHE)
    listener = gs.socket(gs.AF_UNIX)
    try:
        try: os.unlink(path)
        except FileNotFoundError: pass
        listener.bind(path); os.chmod(path,0o600); listener.listen(1); listener.settimeout(1)
        while True:
            try: os.kill(owner,0)
            except OSError: break
            try: conn,_ = listener.accept()
            except gs.timeout: continue
            with conn:
                conn.settimeout(5)
                try:
                    data=b''
                    while b'\n' not in data and len(data)<65536:
                        part=conn.recv(4096)
                        if not part: break
                        data+=part
                    line,extra=data.split(b'\n',1)
                    req=json.loads(line)
                    b.STATE=b.state_path(ROOT,req['state'])
                    sys.argv=[str(Path(__file__).with_name('backend.pyc'))]+req['args']
                    os.environ['STEAMLEGACY_LIMIT_KIB']='0'
                    b.PHASE='startup'; b.STARTED=time.monotonic(); b._PHASE_LAST[:]=[b.PHASE,b.STARTED]; b._PHASE_TIMES.clear()
                    conn.settimeout(None)
                    active['operation']=req['args'][0] if req['args'] else ''
                    job=gevent.spawn(b.run_operation)
                    def watch():
                        try: conn.recv(1)
                        finally:
                            if not job.ready(): job.kill(InterruptedError,block=False)
                    watcher=gevent.spawn(watch) if not extra else None
                    if extra: job.kill(InterruptedError,block=False)
                    job.join()
                    active.pop('operation',None)
                    probe_job=active.get('preview')
                    if probe_job is not None and not probe_job.ready():probe_job.kill(block=True)
                    if watcher: watcher.kill()
                    if not job.successful(): b.CACHE.clear()
                    conn.sendall(str(job.value if job.successful() else 1).encode())
                except Exception:
                    active.pop('operation',None)
                    probe_job=active.get('preview')
                    if probe_job is not None and not probe_job.ready():probe_job.kill(block=True)
                    b.CACHE.clear()
    finally:
        probe_job=active.get('preview')
        if probe_job is not None and not probe_job.ready():probe_job.kill(block=True)
        side.kill(block=True)
        listener.close()
        try: os.unlink(path)
        except FileNotFoundError: pass
        b.CACHE.clear()

if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--server': server(int(sys.argv[2]))
    else: sys.exit(proxy())
