"""Conservative local launch and download pacing helpers."""
import os, re, time, stat, errno
from pathlib import Path


def launch_appid(binary, root, app, managed):
    if not re.fullmatch(r'[1-9][0-9]{0,9}',str(app)) or int(app)>=2**32: raise ValueError('bad AppID')
    binary=Path(binary).resolve();root=Path(root).resolve()
    if not binary.is_relative_to(root):raise ValueError('binary outside installation')
    p=binary.parent/'steam_appid.txt'
    try:
        entry=p.lstat()
    except FileNotFoundError:
        if managed:
            # Never overwrite existing files or modify external installations.
            with p.open('x',encoding='ascii') as f:f.write(str(app)+'\n')
        return str(app)
    if stat.S_ISLNK(entry.st_mode):raise ValueError('linked AppID file')
    if not stat.S_ISREG(entry.st_mode):raise ValueError('not a regular AppID file')
    if entry.st_size>64:raise ValueError('oversized AppID file')
    # No symlink following; nonblocking open also avoids hanging on a FIFO
    # if another process replaces the file between lstat and open.
    try:
        fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except OSError as e:
        if e.errno==errno.ELOOP:raise ValueError('linked AppID file') from e
        raise
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):raise ValueError('not a regular AppID file')
        if info.st_size>64:raise ValueError('oversized AppID file')
        raw=f.read(65)
    if len(raw)>64:raise ValueError('oversized AppID file')
    # Valve depots may contain a C-string terminator after the line ending.
    # Accept only trailing NUL padding, never an embedded NUL or a second ID.
    value=raw.rstrip(b'\x00').strip()
    if not re.fullmatch(rb'[1-9][0-9]{0,9}',value) or int(value)>=2**32:
        raise ValueError('invalid AppID file format')
    if value!=str(app).encode('ascii'):raise ValueError('conflicting AppID file')
    return str(app)


class Pacer:
    """Shared approximate compressed-payload budget; no hard network cap."""
    def __init__(self, rate, clock=time.monotonic):self.rate=rate;self.clock=clock;self.next=0
    def reserve(self,n):
        now=self.clock(); start=max(now,self.next);self.next=start+max(0,n)/self.rate
        return max(0,start-now)
