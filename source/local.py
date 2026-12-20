"""Offline catalog, safe paths, binary inspection and manifest verification."""
import hashlib, json, os, re, struct, posixpath, stat
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path


def read_json(p, default=None):
    try: return json.loads(p.read_text())
    except (OSError, ValueError): return default


def safe_path(root, name):
    root = root.resolve(); rel = Path(str(name).replace('\\', '/'))
    if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel.parts[0] == '.DepotDownloader':
        raise ValueError('unsafe manifest path')
    p = root / rel
    if not p.resolve().is_relative_to(root): raise ValueError('path outside game')
    return p


def sha1(p, on_bytes=lambda n:None):
    h = hashlib.sha1()
    with p.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024), b''):
            h.update(b);on_bytes(len(b))
    return h.digest()


def verify(root, entries, update=lambda *a:None, report=lambda detail:None, byte_update=None):
    bad=[]; total=len(entries); total_bytes=sum(e[1] for e in entries); checked=0
    def chunk(n):
        nonlocal checked
        checked+=n
        if byte_update:byte_update(checked,total_bytes)
    for i,entry in enumerate(entries):
        name,size,digest,executable=entry[:4]
        p=safe_path(root,name)
        if len(entry)==5:
            reason=None if p.is_symlink() and os.readlink(p)==entry[4] and p.is_file() and p.resolve()==entry_path(root,link_destination(name,entry[4])) else "link_mismatch"
            if reason:
                bad.append(name);report(dict(path=name,reason=reason,expected_link=entry[4]))
            if i%10==0 or i+1==total:update(i+1,total,len(bad))
            continue
        # Some Steam manifests encode an empty file with an all-zero SHA-1.
        # Only normalize this exact zero-length sentinel; never waive a nonempty hash.
        expected = hashlib.sha1(b'').digest() if size == 0 and digest == bytes(20) else digest
        reason=None; actual_size=None; actual_digest=None; before=checked
        if p.is_symlink():reason='symlink'
        elif not p.is_file():reason='missing_or_not_regular'
        else:
            actual_size=p.stat().st_size
            if actual_size!=size:reason='size_mismatch'
            else:
                actual_digest=sha1(p,chunk) if byte_update else sha1(p)
                if actual_digest!=expected:reason='sha1_mismatch'
        if reason:
            bad.append(name)
            report(dict(path=name,reason=reason,expected_size=size,actual_size=actual_size,
                        manifest_sha1=digest.hex(),expected_sha1=expected.hex(),
                        actual_sha1=actual_digest.hex() if actual_digest is not None else None))
        elif executable or (not p.stat().st_mode & stat.S_IXUSR and intel_executable(p)):
            grant_execute(p)
        if byte_update and checked-before<size:chunk(size-(checked-before))
        if i%10==0 or i+1==total: update(i+1,total,len(bad))
    return bad


def macho(p, bits=None):
    """Read Intel slices only, return min OS, chained fixups, file type. No mutation."""
    try:
        with (nullcontext(p) if hasattr(p,'read') else Path(p).open('rb')) as f:
            head=f.read(8); magic=head[:4]; off=0
            if magic in (b'\xca\xfe\xba\xbe',b'\xca\xfe\xba\xbf',b'\xbe\xba\xfe\xca',b'\xbf\xba\xfe\xca'):
                endian='>' if magic[0]==0xca else '<'; wide=magic in (b'\xca\xfe\xba\xbf',b'\xbf\xba\xfe\xca'); n=struct.unpack(endian+'I',head[4:])[0]; candidates=[]
                if n>64: return None
                for _ in range(n):
                    raw=f.read(32 if wide else 20); v=struct.unpack(endian+('IIQQII' if wide else 'IIIII'),raw)
                    if v[0] in (7,0x1000007) and (bits is None or v[0] == (7 if bits==32 else 0x1000007)): candidates.append((v[0],v[2]))
                if not candidates: return {'intel':False}
                off=sorted(candidates,reverse=True)[0][1]; f.seek(off); magic=f.read(4)
            else: f.seek(4)
            if magic not in (b'\xce\xfa\xed\xfe',b'\xcf\xfa\xed\xfe',b'\xfe\xed\xfa\xce',b'\xfe\xed\xfa\xcf'): return None
            endian='<' if magic[0] in (0xce,0xcf) else '>'; wide=magic in (b'\xcf\xfa\xed\xfe',b'\xfe\xed\xfa\xcf')
            cpu,sub,kind,n,sz,flags=struct.unpack(endian+'6I',f.read(24))
            if wide:f.read(4)
            if bits is not None and (cpu != (7 if bits==32 else 0x1000007) or wide != (bits==64)):return None
            if n>10000 or sz>16*1024*1024:return None
            minos=0; chained=False; platform_ok=True; unknown_required=[]; deps=[]; required_deps=[]
            for _ in range(n):
                cmd,length=struct.unpack(endian+'II',f.read(8))
                if length<8 or length>sz:return None
                data=f.read(length-8); sz-=length
                if len(data)!=length-8:return None
                if cmd==0x32 and len(data)>=16:
                    platform,ver=struct.unpack_from(endian+'II',data); minos=max(minos,ver) if platform==1 else minos; platform_ok=platform_ok and platform==1
                if cmd==0x24 and len(data)>=8:minos=max(minos,struct.unpack_from(endian+'I',data)[0])
                if cmd==0x80000034:chained=True
                if cmd in (0xc,0x80000018,0x8000001f,0x80000023,0x20):
                    if len(data)>=4:
                        off=struct.unpack_from(endian+'I',data)[0]-8
                        if 0<=off<len(data):
                            dep=data[off:].split(b'\0',1)[0].decode('utf-8','replace');deps.append(dep)
                            if cmd in (0xc,0x8000001f,0x80000023):required_deps.append(dep)
                if cmd & 0x80000000 and cmd not in (0x80000018,0x8000001c,0x8000001f,0x80000022,0x80000023,0x80000028,0x80000033,0x80000034):unknown_required.append(hex(cmd))
            return dict(intel=cpu in (7,0x1000007),cpu_subtype=sub & 0xffffff,kind=kind,minos=minos,chained=chained,bits=64 if wide else 32,platform_ok=platform_ok,unknown_required=unknown_required,deps=deps,required_deps=required_deps)
    except (OSError,ValueError,struct.error):return None


def intel_executable(p):
    """Recognize original native executables even if a depot omits Executable."""
    m=macho(p)
    return bool(m and m.get('intel') and m.get('kind')==2 and m.get('platform_ok'))


def grant_execute(p):
    # No changes to aliases, hardlinks, other users' files or group/world rights.
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=os.getuid():
            raise ValueError('unsafe executable permissions')
        if not st.st_mode & stat.S_IXUSR:
            os.fchmod(fd,stat.S_IMODE(st.st_mode)|stat.S_IXUSR)
    finally:os.close(fd)


def prepare_script_executables(root,entries):
    """Repair owner-execute on verified native/script helpers in existing installs.

    Only hash files that need a permission change; don't execute or parse shell code.
    """
    repaired=[]
    for entry in entries:
        if len(entry)!=4:continue
        name,size,digest,declared=entry
        p=entry_path(root,name)
        try:st=p.lstat()
        except FileNotFoundError:continue
        if not stat.S_ISREG(st.st_mode) or st.st_mode & stat.S_IXUSR:continue
        if not declared and not intel_executable(p):continue
        if st.st_nlink!=1 or st.st_uid!=os.getuid():raise ValueError('unsafe executable: '+name)
        if verify(root,[entry]):raise ValueError('executable differs from manifest: '+name)
        if not os.access(p,os.X_OK):raise ValueError('executable not accessible: '+name)
        repaired.append(name)
    return repaired


def version_string(v):return f'{v>>16}.{(v>>8)&255}.{v&255}'


def choose_executable(root, hints=()):
    root=Path(root)
    for hint in hints:
        try:
            p=safe_path(root,hint)
            if p.suffix=='.app' and p.is_dir():return p
            info=macho(p)
            if info and info.get('kind')==2 and info.get('intel'):return p
        except (OSError,ValueError):pass
    if (root/'deadcells').is_file():return root/'deadcells'
    candidates=[]
    for base, dirs, files in os.walk(root):
        rel=Path(base).relative_to(root)
        dirs[:]=[d for d in dirs if not d.startswith('.') and d not in ('save','saves','Frameworks')]
        for d in list(dirs):
            if d.endswith('.app'):candidates.append(Path(base)/d);dirs.remove(d)
        if len(rel.parts)>=2:dirs[:]=[]
        for name in files:
            if name.endswith(('.dylib','.so','.dll')):continue
            p=Path(base)/name; m=macho(p)
            if m and m.get('kind')==2 and m.get('intel'):candidates.append(p)
    return candidates[0] if len(candidates)==1 else None


def branch_rows(depots):
    rows=[]
    branches=depots.get('branches',{})
    for key,meta in branches.items():
        if not isinstance(meta,dict):continue
        if str(meta.get('pwdrequired','0'))=='1':continue
        for d,info in depots.items():
            if not str(d).isdigit() or not isinstance(info,dict):continue
            config=info.get('config',{}) or {}; oslist=str(config.get('oslist','')).split(',')
            if oslist!=[''] and 'macos' not in oslist:continue
            manifest=(info.get('manifests',{}) or {}).get(key)
            gid=manifest.get('gid') if isinstance(manifest,dict) else manifest
            if gid and str(gid).isdigit():rows.append(dict(branch=key,depot=str(d),manifest=str(gid),build=str(meta.get('buildid','')),time=str(meta.get('timeupdated',''))))
    return rows


def steam_roots(home):
    main=home/'Library/Application Support/Steam'; roots=[main]
    try:
        import vdf
        p=main/'steamapps/libraryfolders.vdf'
        with p.open() as f:data=vdf.load(f).get('libraryfolders',{})
        for k,v in data.items():
            x=v.get('path') if isinstance(v,dict) else v
            if str(k).isdigit() and isinstance(x,str):roots.append(Path(x).expanduser())
    except (OSError,ValueError,ImportError,AttributeError):pass
    return list(dict.fromkeys(roots))


def inventory(root, home):
    games=root/'Games'; rows=[]
    for p in sorted(games.iterdir()) if games.exists() else []:
        if not p.is_dir() or p.is_symlink():continue
        m=re.match(r'^(\d+)-',p.name); job=read_json(p/'.steamlegacy-job.json',{}) or {}
        if not m and not job:continue
        branch=job.get('branch') or (p.name.split('-')[1] if '-' in p.name else '?')
        try: stamp=datetime.fromtimestamp(int(p.name.rsplit('-',1)[1])/1e9).strftime('%d.%m %H:%M')
        except (ValueError,OverflowError,OSError,IndexError):stamp=p.name[-16:]
        label=f'{branch} • {stamp} • SteamLegacy'
        rows.append(dict(appid=str(job.get('app',m[1] if m else '')),folder=str(p),label=label,kind='managed',state=job.get('state','Не проверена'),size=job.get('size',0),progress=job.get('progress',0)))
    for base in steam_roots(home):
        common=base/'steamapps/common'
        for mf in (base/'steamapps').glob('appmanifest_*.acf'):
            try:
                text=mf.read_text(errors='replace'); app=re.search(r'"appid"\s*"(\d+)"',text); name=re.search(r'"installdir"\s*"([^"\n]+)"',text)
                if app and name:
                    p=safe_path(common,name[1]);
                    if p.is_dir():rows.append(dict(appid=app[1],folder=str(p),label=p.name+' • Steam',kind='steam',state='Внешняя'))
            except (OSError,ValueError):pass
        # Direct downloads live in the official library, not SteamLegacy/Games.
        if common.is_dir() and not common.is_symlink():
            for p in sorted(common.iterdir()):
                if not p.is_dir() or p.is_symlink() or any(x['folder']==str(p) for x in rows):continue
                j=p/'.steamlegacy-job.json'
                if j.is_symlink():continue
                job=read_json(j,{}) or {};app=str(job.get('app',''))
                if not re.fullmatch(r'[1-9]\d{0,9}',app):continue
                rows.append(dict(appid=app,folder=str(p),label=job.get('branch','?')+' • Steam',kind='managed',state=job.get('state','Не проверена'),size=job.get('size',0),progress=job.get('progress',0)))
    for r in read_json(root/'imports.json',[]) or []:
        if Path(r['folder']).is_dir() and not any(x['folder']==r['folder'] and x['appid']==r['appid'] for x in rows):rows.append(r)
    return rows


def entry_path(root,name):
    p=safe_path(root,name)
    root=root.resolve()
    if any(x.is_symlink() for x in p.parents if x!=root and x.is_relative_to(root)):
        raise ValueError('linked manifest parent')
    return p


def link_destination(name, value):
    # Only relative, internal aliases. Normalize lexical .. but reject escape.
    if not value or value.startswith('/') or '\\' in value or '\x00' in value:
        raise ValueError('unsafe link target')
    dest=posixpath.normpath(posixpath.join(posixpath.dirname(name),value))
    if dest in ('.','..','.steamlegacy-job.json') or dest.startswith(('../','.DepotDownloader/')) or dest=='.DepotDownloader':
        raise ValueError('unsafe link target')
    return dest


def link_entries(entries):
    by_name={e[0]:e for e in entries}
    links={e[0]:e[4] for e in entries if len(e)==5}
    for name,value in links.items():
        dest=link_destination(name,value)
        if dest not in by_name or len(by_name[dest])!=4:
            raise ValueError('link target not a regular manifest file')
        if any(other.startswith(name+'/') for other in by_name):
            raise ValueError('directory links unsupported')
    return links


def prepare_links_for_download(root, entries, validate_only=False):
    # The legacy downloader follows links when opening files. Remove ONLY exact
    # manifest-declared aliases before invoking it, after checking the whole tree.
    links=link_entries(entries)
    remove=[]
    for base,dirs,files in os.walk(root,followlinks=False):
        for name in dirs+files:
            p=Path(base)/name
            if p.is_symlink():
                rel=p.relative_to(root).as_posix()
                if rel not in links or os.readlink(p)!=links[rel]:raise ValueError('unapproved symlink')
                entry_path(root,rel);remove.append(p)
            elif p.is_file() and p.stat().st_nlink>1:raise ValueError('hardlinked file')
    if not validate_only:
        for p in remove:p.unlink()


def restore_links(root, entries):
    links=link_entries(entries)
    actions=[]
    for name,value in links.items():
        p=entry_path(root,name);dest=entry_path(root,link_destination(name,value))
        if dest.is_symlink() or not dest.is_file() or dest.stat().st_nlink!=1:raise ValueError('invalid link destination')
        if p.is_symlink():
            if os.readlink(p)!=value:raise ValueError('wrong link target')
            continue
        if p.exists():
            st=p.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size!=0 or st.st_nlink!=1:raise ValueError('not an empty link placeholder')
        actions.append((p,value))
    for p,value in actions:
        # Never overwrite nonempty data or follow a placeholder.
        if p.exists():p.unlink()
        p.symlink_to(value)


def load_entries(target, pairs, util, manifest_files, flags, sources=None):
    entries={}
    for depot,mid in pairs:
        mf=util.load_manifest_from_file(str(target/'.DepotDownloader'),int(depot),int(mid),True)
        if mf is None:raise ValueError('manifest missing or corrupt')
        for file in manifest_files(mf):
            is_link=bool(int(file.flags)&512)
            if file.flags & flags.Directory:
                if is_link:raise ValueError('directory link unsupported')
                continue
            name=file.file_name.replace('\\','/')
            if name in ('.steamlegacy-job.json',):raise ValueError('reserved path')
            entry_path(target,name)
            digest=bytes(file.file_hash)
            if len(digest)!=20:raise ValueError('unsupported manifest digest')
            entry=(name,int(file.total_size),digest,bool(file.flags & flags.Executable))
            if is_link:
                if entry[1]!=0 or digest!=bytes(20):raise ValueError('unexpected link metadata')
                value=str(file.mapping.linktarget).rstrip('\x00')
                entry=entry+(value,)
            entries[name]=entry
            if sources is not None:sources[name]=dict(depot=int(depot),manifest=str(mid))
    if not entries:raise ValueError('empty manifest')
    result=list(entries.values());link_entries(result);return result
