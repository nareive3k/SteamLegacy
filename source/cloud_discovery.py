"""Read-only Auto-Cloud discovery and revision planning. No save or cloud writes.
Explicit macOS roots and a conservative subset of cross-platform overrides are mapped; other cases fail closed.
A mapping is a candidate, not proof of game-version compatibility.
"""
import fnmatch
import hashlib
import re
import stat
import unicodedata
from pathlib import Path
from cloud_slot import Stop, rpc

ROOTS={'gameinstall':'GameInstall','machome':'MacHome','macappsupport':'MacAppSupport','macdocuments':'MacDocuments'}
SOURCE_ROOTS=dict(ROOTS, **{x.lower():x for x in ("WinAppDataLocalLow","WinAppDataLocal","WinAppDataRoaming","WinMyDocuments","WinSavedGames","LinuxHome","LinuxXdgDataHome","LinuxXdgConfigHome")})
MAX_FILES=1000
MAX_BYTES=16*1024*1024
FLAT_GAME_DATA={'.sav','.save','.dat','.json','.bin','.slot','.srm','.state'}

def parts(s,empty=False):
    if not isinstance(s,str) or len(s)>1024 or any(ord(c)<32 for c in s) or '\\' in s or ':' in s or '%' in s or '{' in s or '}' in s:
        raise ValueError('unsupported path')
    if not s and empty:return ()
    p=tuple(s.split('/'))
    if any(x in ('','.','..') for x in p):raise ValueError('unsafe relative path')
    return p

def list_remote(client,app,with_urls=False):
    rows={};index=0;total=None
    while True:
        r=rpc(client,'EnumerateUserFiles',dict(appid=int(app),extended_details=True,count=100,start_index=index))
        n=int(r.total_files)
        if not 0<=n<=MAX_FILES or (total is not None and n!=total):raise Stop('Cloud: unstable or oversized inventory')
        total=n
        for f in r.files:
            name=str(f.filename);size=int(f.file_size);sha=str(f.file_sha).lower()
            if int(f.appid) not in (0,int(app)) or name in rows or len(name)>1024 or any(ord(c)<32 for c in name) or not re.fullmatch('[0-9a-f]{40}',sha) or not 0<=size<=2**63-1:raise Stop('Cloud: invalid file metadata')
            rows[name]=((size,sha),str(f.url)) if with_urls else (size,sha)
        index+=len(r.files)
        if index==total:return rows
        if index>total or not r.files:raise Stop('Cloud: incomplete inventory')

def roots(folder,home):
    return dict(GameInstall=folder,MacHome=home,MacAppSupport=home/'Library/Application Support',MacDocuments=home/'Documents')

def directory_parts(value):
    # UFS directory declarations can use Windows separators. Remote filenames
    # are kept intact and still use the stricter parts() parser.
    if isinstance(value,str):
        value=value.replace('\\','/')
        if value in ('.','./'):return ()
        if value.endswith('/') and len(value)>1:value=value[:-1]
    return parts(value,True)

def override_parts(value,target):
    # Some published MacHome overrides begin with '/Library/'. This denotes
    # a directory *under* the new root, never the system-wide /Library.
    if target=='MacHome' and isinstance(value,str) and value.startswith(('/Library/','/Documents/')):
        value=value[1:]
    return directory_parts(value)

def path_key(value):
    # macOS volumes can return decomposed Unicode from directory listings.
    return unicodedata.normalize('NFC',str(value)).casefold()

def override_rows(ufs):
    if 'rootoverrides' in ufs and 'root_overrides' in ufs:raise ValueError('ambiguous override tables')
    table=ufs.get('rootoverrides',ufs.get('root_overrides',{}))
    if not isinstance(table,dict):raise ValueError('invalid override table')
    active={}
    for r in table.values():
        if not isinstance(r,dict):raise ValueError('invalid override')
        source=SOURCE_ROOTS.get(str(r.get('root','')).lower());oslist=str(r.get('os','')).lower()
        if not source or oslist not in ('macos','osx','windows','win32','linux','steamos'):raise ValueError('unknown override root or OS')
        if oslist not in ('macos','osx'):continue
        if set(r)-{'root','os','oscompare','useinstead','pathtransforms','addpath','replacepath'}:raise ValueError('unsupported override fields')
        if str(r.get('oscompare','='))!='=':raise ValueError('unsupported override comparator')
        target=ROOTS.get(str(r.get('useinstead','')).lower())
        if not target or source in active:raise ValueError('unsupported or duplicate override')
        transforms=r.get('pathtransforms',{})
        if not isinstance(transforms,dict):raise ValueError('unsupported path transforms')
        replace_path=str(r.get('replacepath','0'))
        addition=override_parts(r.get('addpath',''),target)
        if replace_path not in ('0','1') or (replace_path=='1' and not addition):raise ValueError('invalid replacement path')
        if transforms and addition:raise ValueError('ambiguous override path')
        replacements={}
        for t in transforms.values():
            if not isinstance(t,dict) or set(t)!={'find','replace'}:raise ValueError('invalid path transform')
            find=directory_parts(t['find']);replace=override_parts(t['replace'],target)
            if not find or find in replacements:raise ValueError('empty or duplicate transform source')
            replacements[find]=replace
        active[source]=(target,replacements,addition,replace_path=='1')
    return active

def validate_scope(target,path):
    """Keep broad wildcards and system paths out of home-directory scans."""
    if target=='GameInstall':return
    if not path:raise ValueError('broad home directory')
    prefix={'MacHome':(),'MacAppSupport':('library','application support'),'MacDocuments':('documents',)}[target]
    rel=prefix+tuple(path_key(x) for x in path)
    if rel in {('library',),('documents',),('desktop',),('downloads',),('movies',),('music',),('pictures',),
               ('.config',),('library','application support')}:
        raise ValueError('broad home directory')
    if rel[0].startswith('.') and rel[0]!='.config':raise ValueError('private home directory')
    if rel[0]=='library' and rel[1] in ('launchagents','preferences','keychains','mail','safari','cookies'):
        raise ValueError('system directory')
    if rel[:2]==('library','application support') and rel[2] in ('steam','steamlegacy'):
        raise ValueError('Steam directory')

def rule_rows(ufs):
    if not isinstance(ufs,dict):return [],['unknown metadata']
    source=ufs.get('savefiles',{})
    if not isinstance(source,dict):return [],['unsupported savefiles']
    try:overrides=override_rows(ufs)
    except ValueError as e:return [],[str(e)]
    rules=[];issues=[]
    for key,r in source.items():
        try:
            if not isinstance(r,dict):raise ValueError('invalid rule')
            root=SOURCE_ROOTS.get(str(r.get('root','')).lower());oslist=str(r.get('os','')).lower()
            if oslist not in ('','all','macos','osx'):raise ValueError('non-macOS or unknown OS')
            if not root:raise ValueError('unsupported root')
            path=override_parts(r.get('path',''),root);pattern=r.get('pattern','')
            if not isinstance(pattern,str) or not pattern or len(pattern)>255 or any(x in pattern for x in '/\\:%{}[]') or any(ord(x)<32 for x in pattern):raise ValueError('unsupported mask')
            rec=str(r.get('recursive','0'))
            if rec not in ('0','1'):raise ValueError('unknown recursion')
            target=root;local_path=path
            if root in overrides:
                if oslist not in ('','all'):raise ValueError('override requires cross-platform rule')
                target,replacements,addition,replace_path=overrides[root]
                if replacements:
                    # Match one full directory prefix, never a partial name.
                    matches=[dest+path[len(src):] for src,dest in replacements.items() if path[:len(src)]==src]
                    if len(matches)!=1:raise ValueError('unresolved path transform')
                    local_path=matches[0]
                else:local_path=addition if replace_path else addition+path
            elif root not in ROOTS.values():raise ValueError('missing macOS root override')
            validate_scope(target,local_path)
            platforms=r.get('platforms') or {}
            if not isinstance(platforms,dict):raise ValueError('invalid platform list')
            policy=tuple(sorted(set(str(v).lower() for v in platforms.values()))) or (('macos',) if oslist in ('macos','osx') else ('all',))
            rules.append(dict(root=root,path=path,local_root=target,local_path=local_path,pattern=pattern,recursive=rec=='1',policy=policy))
        except ValueError as e:issues.append(str(e))
    return rules,issues

def locate(name,rules,base,allow_unprefixed=False):
    # Both %Root%dir/file and %Root%/dir/file occur in cloud inventories.
    m=re.fullmatch(r'%([A-Za-z]+)%/?([^/].*)',name)
    if m:
        root=SOURCE_ROOTS.get(m[1].lower())
        if not root:return None,'unknown cloud root'
        raw=m[2]
    elif allow_unprefixed and not name.startswith('%') and ('/' in name or Path(name).suffix.lower() in FLAT_GAME_DATA):
        root=None;raw=name
    else:return None,'no explicit cloud root'
    try:rel=parts(raw)
    except ValueError:return None,'unsafe name'
    candidates=[]
    for r in rules:
        prefix=r['path'];tail=rel[len(prefix):]
        allow_flat=(root is None and len(rel)==1 and not prefix and
                    r['root']==r['local_root']=='GameInstall' and not r['local_path'])
        if (root is not None and r['root']!=root) or (root is None and not prefix and not allow_flat) or rel[:len(prefix)]!=prefix or not tail or (len(tail)>1 and not r['recursive']) or not fnmatch.fnmatchcase(tail[-1],r['pattern']):continue
        candidates.append(base[r['local_root']].joinpath(*r['local_path'],*tail))
    if len(candidates)!=1:return None,'no unique matching rule'
    p=candidates[0]
    if any(x.is_symlink() for x in (p,*p.parents)):return None,'symlink'
    return p,'candidate'

def local_rev(p):
    if not p.exists():return None
    a=p.lstat()
    if not stat.S_ISREG(a.st_mode) or a.st_nlink!=1 or a.st_size>MAX_BYTES:raise ValueError('unsafe local file')
    with p.open('rb') as f:
        import os
        before=os.fstat(f.fileno());data=f.read(MAX_BYTES+1);after=os.fstat(f.fileno())
    if (a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns)!=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns) or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns) or len(data)!=a.st_size:raise ValueError('local changed')
    return (len(data),hashlib.sha1(data).hexdigest())

def decision(base,local,remote,pending=False):
    """Generic three-way planner; absence never propagates as a deletion."""
    if pending:return 'pending-verification'
    if remote is None:return 'local-only' if local is not None else 'absent'
    if local is None:return 'restore'
    if local==remote:return 'equal'
    if base is None:return 'conflict'
    if local==base:return 'download'
    if remote==base:return 'upload'
    return 'conflict'

def discover(ufs,remote,folder,home):
    rules,issues=rule_rows(ufs);rows=[];seen=set();base=roots(folder,home)
    for name,rev in sorted(remote.items()):
        p,reason=locate(name,rules,base)
        row=dict(name=name,size=rev[0],result=reason)
        if p is not None:
            key=str(p).casefold()
            if key in seen:row['result']='path collision';issues.append('path collision')
            elif rev[0]>MAX_BYTES:row['result']='file exceeds discovery budget'
            else:
                seen.add(key)
                try:
                    local=local_rev(p);row.update(result=decision(None,local,rev),location=str(p.relative_to(home)) if p.is_relative_to(home) else str(p.relative_to(folder)))
                except (OSError,ValueError):row['result']='local unavailable or unsafe'
        rows.append(row)
    return dict(mode='autocloud' if isinstance(ufs,dict) and ufs.get('savefiles') else 'unknown',rules=len(rules),issues=sorted(set(issues)),files=rows,write_enabled=False,
                declared_rules=[dict(root=r['root'],path='/'.join(r['path']),pattern=r['pattern'],recursive=r['recursive'],local_root=r['local_root'],local_path='/'.join(r['local_path'])) for r in rules])

def scan_local(ufs,remote,folder,home,allow_unprefixed=False,exclude=None,names_only=False):
    """Bounded reverse mapping. The synchronization planner validates and
    hashes each eligible file itself, so it only needs the names here.
    """
    import os
    rules,issues=rule_rows(ufs);base=roots(folder,home);found={};visited=0
    aliases={}
    for name in remote:aliases.setdefault(path_key(name),[]).append(name)
    for r in rules:
        start=base[r['local_root']].joinpath(*r['local_path'])
        if any(p.is_symlink() for p in (start,*start.parents)):
            issues.append('symlink directory');continue
        if not start.is_dir():
            if start.exists():issues.append('save directory is not a folder')
            continue
        for directory,dirs,files in os.walk(start,followlinks=False,onerror=lambda _:issues.append('unreadable directory')):
            visited+=1+len(dirs)+len(files)
            if visited>10000 or len(found)>=MAX_FILES:
                return dict(files=[],issues=sorted(set(issues+['local scan budget exceeded'])),complete=False)
            dirs[:]=[d for d in dirs if r['recursive'] and not d.casefold().startswith(('.steamlegacy','.depotdownloader'))
                     and not (Path(directory)/d).is_symlink()]
            for f in files:
                if not fnmatch.fnmatchcase(f,r['pattern']):continue
                p=Path(directory)/f
                if exclude and exclude(p):continue
                try:
                    tail=parts(p.relative_to(start).as_posix());name='%'+r['root']+'%'+ '/'.join((*r['path'],*tail))
                    mapped,reason=locate(name,rules,base)
                    if mapped!=p or p.is_symlink():raise ValueError('ambiguous or unsafe local mapping')
                    variants=[name,name.replace('%'+r['root']+'%','%'+r['root']+'%/',1)]
                    if allow_unprefixed:
                        plain='/'.join((*r['path'],*tail))
                        if locate(plain,rules,base,True)[0]==p:variants.append(plain)
                    existing=[old for n in variants for old in aliases.get(path_key(n),[])]
                    if len(existing)>1:raise ValueError('ambiguous cloud aliases')
                    if existing:
                        name=existing[0]
                        other=locate(name,rules,base,allow_unprefixed)[0]
                        if other is None or not other.samefile(p):raise ValueError('ambiguous cloud spelling')
                    if name in found:raise ValueError('duplicate local mapping')
                    if len(found)>=MAX_FILES:return dict(files=[],issues=['local scan budget exceeded'],complete=False)
                    if names_only:
                        found[name]=dict(name=name)
                    else:
                        rev=local_rev(p)
                        if rev is not None:found[name]=dict(name=name,size=rev[0],result=decision(None,rev,remote.get(name)))
                except (ValueError,OSError) as e:issues.append('unsafe or ambiguous local file')
    return dict(files=list(found.values()),issues=sorted(set(issues)),complete=not issues)
