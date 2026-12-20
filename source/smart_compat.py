"""Bounded branch recommendation and observed compatibility, not a launch guarantee."""
import os
import re
import subprocess
import time
from pathlib import Path
from local import macho, read_json

LEGACY_NAMES = {'legacy', 'steam_legacy', 'steam-legacy'}
ABI_ERROR = re.compile(r'Symbol not found:\s*(_[^\s]+)')
IMPORT = re.compile(r'\(undefined\)\s+external\s+(_[^\s]+)\s+\(from ([^\r\n)]+)\)')


def pair_key(pairs):
    try:
        if not isinstance(pairs, (list, tuple)) or not pairs or len(pairs) > 512: return ()
        if any(not isinstance(p, (list, tuple)) or len(p) != 2 for p in pairs): return ()
        key = tuple((str(int(d)), str(int(m))) for d,m in pairs)
        return key if all(int(d)>0 and int(m)>0 for d,m in key) else ()
    except (TypeError, ValueError, OverflowError): return ()


def evidence_for_launch(root, job, app, account, host):
    """Return a JSON-safe identity only for a verified, managed installation."""
    pairs = pair_key(job.get('pairs'))
    if (not pairs or job.get('state') != 'Проверена' or str(job.get('app')) != str(app)
        or job.get('depot') or job.get('manifest')
        or str(job.get('steamid')) != str(account) or not re.fullmatch(r'\d+', str(account))
        or not re.fullmatch(r'[0-9]+-[A-Za-z0-9_.-]+', root.name)):
        return None
    return dict(appid=str(app), steamid=str(account), host=host, branch=job.get('branch','public'),
                pairs=[list(p) for p in pairs], slot=root.name)


def observations(root, app, account, host):
    folder = root/'LaunchObservations'
    if not folder.is_dir() or folder.is_symlink(): return []
    out=[]
    # Preserve observations from P4.11 when the OS, machine and CPU match exactly.
    compatible_hosts={host}
    if isinstance(host,str) and host.startswith('501|'):compatible_hosts.add('411|'+host.split('|',1)[1])
    try: paths=sorted(folder.glob(f'{int(app)}-*.json'), key=lambda p:p.stat().st_mtime, reverse=True)[:100]
    except (OSError,ValueError): return []
    for p in paths:
        try:
            if p.is_symlink() or p.stat().st_size>32768: continue
            row=read_json(p,{})
            if (not isinstance(row,dict) or row.get('appid')!=str(app) or row.get('steamid')!=str(account)
                or row.get('host') not in compatible_hosts or not pair_key(row.get('pairs')) or row.get('slot')+'.json'!=p.name): continue
            duration=float(row.get('duration',0)); stamp=float(row.get('time',0))
            if not 0<=time.time()-stamp<=180*86400 or not 0<=duration<=7*86400:continue
            if row.get('abi_error') and isinstance(row['abi_error'],str) and ABI_ERROR.fullmatch(row['abi_error']):
                row=dict(row,runtime_state='abi_failure')
            elif row.get('normal_exit') is True and row.get('exit_code')==0 and duration>=30:
                row=dict(row,runtime_state='session_ok')
            elif duration<15 and row.get('exit_code')!=0:
                row=dict(row,runtime_state='early_exit')
            else:continue
            out.append(row)
        except (OSError,TypeError,ValueError,AttributeError):continue
    return out


def ordered_branches(rows, obs, host):
    names={r['branch']:int(r.get('time') or 0) for r in rows if isinstance(r.get('branch'),str) and str(r.get('time') or '0').isdigit()}
    if not names:return ['public']
    latest={}
    for r in obs:latest.setdefault(r['branch'],r['runtime_state'])
    def key(b):
        seen=latest.get(b)
        # On legacy hosts, an explicitly labelled legacy branch is a useful
        # starting point, not evidence that it is compatible. Exact plan still checked.
        rank=0 if seen=='session_ok' else 4 if seen=='abi_failure' else 3 if seen=='early_exit' else 1
        prefer_legacy=host<0x0a0f00 and b.lower() in LEGACY_NAMES
        return (rank, 0 if prefer_legacy else 1 if b=='public' else 2,-names[b],b)
    return sorted(names,key=key)[:6]


def annotate(result, obs, warnings=()):
    r=dict(result); pairs=pair_key(r.get('pairs'))
    if not pairs:return r
    row=next((x for x in obs if x.get('branch')==r.get('branch') and pair_key(x.get('pairs'))==pairs),None) if r.get('scope')=='full' else None
    if row:
        r['runtime_state']=row['runtime_state']
        desc={'session_ok':'Ранее: сеанс ≥30 с, штатный выход (игровой процесс не подтверждён)',
              'abi_failure':'Ранее: ошибка ABI '+str(row.get('abi_error','')),
              'early_exit':'Ранее: быстрый нештатный выход'}[row['runtime_state']]
        r['reason']+='; '+desc
    if warnings:
        r['abi_warnings']=list(warnings)[:3]
        r['reason']+='; Возможная несовместимость ABI: '+ '; '.join(r['abi_warnings'])
    return r


def safe_candidate(r):
    return bool(r.get('pairs')) and r.get('state')!='bad' and r.get('runtime_state') not in ('abi_failure','early_exit') and not r.get('abi_warnings')


def enough(r):
    return safe_candidate(r) and (r.get('state')=='pass' or r.get('runtime_state')=='session_ok')


def best_result(results):
    # A bad header is never overridden by runtime history. All choices retain
    # their original state; failures and warnings affect ranking, not manual permissions.
    for predicate in (lambda r:safe_candidate(r) and r.get('runtime_state')=='session_ok',
                      lambda r:safe_candidate(r) and r.get('state')=='pass', safe_candidate,
                      lambda r:r.get('pairs') and r.get('state')!='bad' and r.get('runtime_state')!='abi_failure',
                      lambda r:r.get('pairs') and r.get('state')!='bad'):
        match=next((r for r in results if predicate(r)),None)
        if match is not None:return match
    return results[0]


def missing_symbols(imports, exports):
    """Strong named imports with an unambiguous directly bundled provider.
    This is advisory: re-exports, weak imports and runtime lookup can differ."""
    result=[]
    for symbol,provider in IMPORT.findall(imports):
        provider=Path(provider).name
        for name, symbols in exports.items():
            if provider in (name, name.removesuffix('.dylib')) and symbol not in symbols:
                result.append(f'{name}: {symbol}')
    return list(dict.fromkeys(result))


def local_abi(root, app, account, result, deadline, runner=subprocess.run):
    """Read-only, bounded nm audit of matching installed root-level Intel dylibs.
    No remote full-file downloads, no executable code run, no binary changes."""
    if result.get('scope')!='full' or result.get('state')=='bad' or not pair_key(result.get('pairs')):return []
    games=root/'Games'
    if not games.is_dir() or games.is_symlink() or not Path('/usr/bin/nm').is_file():return []
    for p in sorted(games.glob(f'{int(app)}-*'))[:40]:
        if p.is_symlink() or not p.is_dir():continue
        job=read_json(p/'.steamlegacy-job.json',{}) or {}
        if (str(job.get('steamid'))!=str(account) or str(job.get('app'))!=str(app) or job.get('state')!='Проверена'
            or job.get('depot') or job.get('manifest')
            or job.get('branch')!=result['branch'] or pair_key(job.get('pairs'))!=pair_key(result['pairs'])):continue
        try:
            bins=[]; libs=[]
            for f in p.iterdir():
                if f.is_symlink() or not f.is_file() or f.stat().st_size>64*1024*1024:continue
                if f.suffix=='.dylib':libs.append(f)
                elif not f.suffix or f.suffix in ('.bin','.osx'):
                    m=macho(f)
                    if m and m.get('intel') and m.get('kind')==2:bins.append(m['bits'])
            if len(set(bins))!=1 or not libs:return []
            bits=bins[0];arch='i386' if bits==32 else 'x86_64'
            libs=[f for f in sorted(libs,key=lambda f:-f.stat().st_size)[:16] if macho(f,bits=bits)]
            stop=min(deadline,time.monotonic()+6); exports={}; imports={}
            def nm(flags,f):
                left=stop-time.monotonic()
                if left<=0:raise TimeoutError()
                out=runner(['/usr/bin/nm','-arch',arch,*flags,str(f)],capture_output=True,timeout=min(1.5,left))
                if out.returncode or len(out.stdout)>8*1024*1024:return None
                return out.stdout.decode('utf-8','replace')
            for f in libs:
                text=nm(['-m','-u'],f)
                if text is not None:imports[f.name]=text
            providers={Path(x[1]).name for text in imports.values() for x in IMPORT.findall(text)}
            for f in libs:
                if f.name not in providers and f.name.removesuffix('.dylib') not in providers:continue
                text=nm(['-gUj'],f)
                if text is not None:exports[f.name]=set(text.splitlines())
            return list(dict.fromkeys(w for text in imports.values() for w in missing_symbols(text,exports)))[:3]
        except (OSError,ValueError,TimeoutError,subprocess.SubprocessError):return []
    return []
