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
        s.sendall(json.dumps({'args':sys.argv[1:], 'state':os.environ.get('STEAMLEGACY_STATE_ID'), 'limit':os.environ.get('STEAMLEGACY_LIMIT_KIB','0')}).encode()+b'\n')
        if cancelled: s.sendall(b'!')
        result = s.recv(16)
        return 1 if cancelled else int(result or b'1')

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
                    os.environ['STEAMLEGACY_LIMIT_KIB']=req['limit']
                    b.PHASE='startup'; b.STARTED=time.monotonic(); b._PHASE_LAST[:]=[b.PHASE,b.STARTED]; b._PHASE_TIMES.clear()
                    conn.settimeout(None)
                    job=gevent.spawn(b.run_operation)
                    def watch():
                        try: conn.recv(1)
                        finally:
                            if not job.ready(): job.kill(InterruptedError,block=False)
                    watcher=gevent.spawn(watch) if not extra else None
                    if extra: job.kill(InterruptedError,block=False)
                    job.join()
                    if watcher: watcher.kill()
                    if not job.successful(): b.CACHE.clear()
                    conn.sendall(str(job.value if job.successful() else 1).encode())
                except Exception:
                    b.CACHE.clear()
    finally:
        listener.close()
        try: os.unlink(path)
        except FileNotFoundError: pass
        b.CACHE.clear()

if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--server': server(int(sys.argv[2]))
    else: sys.exit(proxy())
