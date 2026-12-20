"""Optional macOS Keychain storage, no token in command line or logs."""
from pathlib import Path
import subprocess, os

HELPER=Path(__file__).with_name('sl-keychain')

def keycall(op, data=None, missing=False):
    p=subprocess.run([str(HELPER),op],input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=90)
    if p.returncode==44 and missing:return None
    if p.returncode:raise RuntimeError('Keychain unavailable')
    return p.stdout

def enable(root, account):
    flag=root/'keychain.enabled'
    if flag.exists() and not account.exists():return
    if account.is_symlink() or not account.is_file():raise ValueError('no existing local session')
    data=account.read_bytes()
    if not data or len(data)>1024*1024:raise ValueError('invalid session size')
    if keycall('read',missing=True) not in (None,data):raise ValueError('existing keychain session differs')
    keycall('write',data)
    if keycall('read')!=data:raise RuntimeError('keychain verification failed')
    # Marker precedes removal so interruption never forces plaintext use.
    flag.touch(mode=0o600);account.unlink()

def load(root, account, cls, proto):
    if not (root/'keychain.enabled').exists():return cls.load_from_file(str(account))
    if account.exists():raise ValueError('plaintext session conflicts with Keychain mode')
    store=cls();data=keycall('read',missing=True)
    if data:
        for number,value in proto.iter_fields(proto.deflate_decompress(data)):
            if number==2:
                k,v=proto.read_map(value,True,False);store.content_server_penalty[k]=v
            elif number in (4,5):
                k,v=proto.read_map(value,True,True);(store.login_tokens if number==4 else store.guard_data)[k]=v
    def save():
        raw=proto.write_map(2,store.content_server_penalty,True,False)
        raw+=proto.write_map(4,dict(store.login_tokens),True,True)
        raw+=proto.write_map(5,dict(store.guard_data),True,True)
        keycall('write',proto.deflate_compress(raw))
    store.save=save;store.file_name=str(account)
    return store

def logout(root, account):
    if (root/'keychain.enabled').exists():keycall('delete')
    account.unlink(missing_ok=True)
