"""Conservative Remote Storage mapping, with no writes to the Steam cache."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import universal_save as catalog_api
from cloud_discovery import local_rev, parts, path_key
from cloud_slot import Stop, need, safe, read, sig
from unified_cloud import DATA_SUFFIXES, EXTERNAL_DEPOTS, MAX_FILES, MAX_SCAN_ENTRIES, STEAM64_BASE, MAX_TOTAL, nb

SERVICE = {'steam_cloud.dat', 'steam_autocloud.vdf', 'remotecache.vdf'}
VALID_SUFFIXES = DATA_SUFFIXES | {'', '.savegame', '.sav2', '.prf', '.profile', '.sl2', '.sol',
    '.esg', '.cloud', '.sfs', '.wld', '.plr', '.rpgsave', '.rmmzsave', '.prfl'}
BROAD = {'*', '**', '*.*'}


def valid(name):
    try:
        tokens = parts(name)
    except ValueError:
        return False
    return (len(tokens) <= 16 and len(name) <= 1024 and Path(name).suffix.lower() in VALID_SUFFIXES
            and all(re.fullmatch(r'[\w .()\-]{1,180}', p) and not p.startswith('.')
                    and not p.casefold().endswith((' ', '.', '.app', '.bundle', '.framework'))
                    and len(p.encode()) <= 255 for p in tokens))


def family(name):
    p = Path(name)
    if not re.search(r'[0-9]', p.stem):
        return None
    return str(p.parent), re.sub(r'[0-9]+', '#', p.stem) + p.suffix


def _raise(error):
    raise error


def cache_root(home,app,account):
    aid=int(account)-STEAM64_BASE
    need(0<aid<2**32,'Cloud: неверный аккаунт кэша.')
    return nb.steam_base(home)/'userdata'/str(aid)/str(app)/'remote'


def capture_cache(root,home,app,account,folder):
    """Local only, optional before Play; no network or save-byte writes."""
    import time
    app,account=str(app),str(account)
    need(re.fullmatch(r'[1-9][0-9]{0,9}',app) and re.fullmatch(r'[0-9]{17}',account),
         'Cloud: неверный ключ журнала.')
    journal=safe(root/f'ManualCloudV1-{account}-{app}.json',root)
    indexfile=safe(root/'SavePathCatalog.json',root)
    if not journal.is_file() or not indexfile.is_file():
        return None
    j=json.loads(read(journal,root))
    expected=dict(app=app,account=account,folder=str(folder))
    if any(j.get(k)!=v for k,v in expected.items()) or j.get('pending') or not j.get('pulled_at'):
        return None
    index=json.loads(read(indexfile,root))['index']
    masks=catalog_api.remote_masks(index,app)
    if not masks:return None
    names=set(j['files'])
    families={family(n) for n in names if valid(n) and family(n) is not None}
    parents={str(Path(n).parent) for n in names if valid(n)}
    cache=safe(cache_root(home,app,account),home)
    result={}; canonical=set(); size=0; scans=0
    deadline=time.monotonic()+2
    for parent in sorted(parents):
        d=safe(cache/parent,home)
        if not d.exists():continue
        with os.scandir(d) as entries:
            for file in entries:
                scans+=1
                need(scans<=MAX_SCAN_ENTRIES and time.monotonic()<=deadline,'Cloud: превышен лимит проверки кэша перед запуском.')
                p=Path(file.path);n=str(p.relative_to(cache))
                if (not valid(n) or Path(n).name.casefold() in SERVICE or
                    not any(catalog_api.matches_mask(n,m) for m in masks) or
                    (n not in names and family(n) not in families)):
                    continue
                need(file.is_file(follow_symlinks=False),'Cloud: небезопасный файл в кэше.')
                size+=file.stat(follow_symlinks=False).st_size
                key=path_key(n)
                need(size<=MAX_TOTAL and len(result)<MAX_FILES and key not in canonical,'Cloud: неоднозначный кэш перед запуском.')
                canonical.add(key);result[n]=hashlib.sha256(read(p,home)).hexdigest()
    mirrors={}
    for n,ent in j['files'].items():
        if not valid(n) or not ent.get('shadow') or ent['path']!=str(cache/n):
            continue
        hits=[directory for directory,ms in catalog_api.locations(index,app,Path(folder),home).items()
              if any(catalog_api.matches_mask(n,m) for m in ms)]
        if len(hits)!=1:continue
        mirror=safe(hits[0]/n,home)
        if mirror.is_file():
            size+=mirror.lstat().st_size
            need(size<=MAX_TOTAL and time.monotonic()<=deadline,'Cloud: превышен лимит проверки перед запуском.')
            mirrors[n]=hashlib.sha256(read(mirror,home)).hexdigest()
    return dict(expected,pulled_at=j['pulled_at'],rules_hash=j['rules_hash'],masks=masks,cache=result,mirrors=mirrors)


# Explicitly separate SteamLegacy-managed saves from a game's native API
# objects. This format is for SteamLegacy-to-SteamLegacy, not a promise of
# compatibility with native Steam Remote Storage.
LOCAL_NAMESPACE='SteamLegacySavesV1/'
LOCAL_SAVE_SUFFIXES={'.sav','.save','.savegame','.sav2','.srm','.slot','.state','.rpgsave','.rmmzsave','.esg','.sl2'}


def local_save_name(name):
    try: tokens=parts(name)
    except ValueError: return False
    if not (1<=len(tokens)<=14 and len(name)<=900 and all(
            re.fullmatch(r'[\w .()\-]{1,180}',x) and not x.startswith('.') and
            not x.casefold().endswith((' ','.','.app','.bundle','.framework')) and len(x.encode())<=255 for x in tokens)):
        return False
    suffix=Path(name).suffix.casefold()
    if suffix in LOCAL_SAVE_SUFFIXES:return True
    # An uncommon game-specific save extension is evidence only inside a
    # designated save subdirectory. Executables, .usr, settings etc are out.
    return bool(re.fullmatch(r'\.[a-z0-9]{1,24}save',suffix) and any(
        x.casefold() in ('save','saves','savegames','savedgames','saved games') for x in tokens[:-1]))


def local_namespace_plan(root,home,folder,rows,base,binding,catalog,locations,latest_play,prior_entries):
    native={n for n in rows if not n.startswith(LOCAL_NAMESPACE) and Path(n).name.casefold() not in SERVICE}
    own={n:r for n,r in rows.items() if n.startswith(LOCAL_NAMESPACE)}
    previous=any(n.startswith(LOCAL_NAMESPACE) for n in prior_entries)
    if native:
        need(not own and not previous,'Cloud: штатные файлы и формат SteamLegacy смешаны. Ничего не изменено.')
        return None
    # Require exactly one absolute, game-specific external catalogue rule.
    # Never choose broad install roots, shared home roots, Steam userdata, or
    # multiple/unknown rules for the independent format.
    rules=catalog.get(str(binding['app']),[])
    directory=next(iter(locations)) if len(locations)==1 else None
    eligible=(directory is not None and locations[directory]=={'**'} and len(rules)==1 and
              isinstance(rules[0],str) and rules[0].rstrip('/')=='<home>/'+directory.relative_to(home).as_posix()
              if directory is not None and directory.is_relative_to(home) else False)
    if not eligible:
        need(not own and not previous,'Cloud: папка формата SteamLegacy больше не подтверждена.')
        return None
    need(not directory.is_relative_to(root) and not directory.is_relative_to(folder),'Cloud: небезопасная папка сохранений.')
    safe(directory,home)
    cache=safe(cache_root(home,binding['app'],binding['account']),home)
    def no_native_cache():
        # Never seed a second format if this game already has native index or
        # native cache data. The ordinary Remote Storage route takes priority.
        meta=safe(cache.parent/'remotecache.vdf',home)
        if meta.exists():return False
        safe(cache,home)
        if cache.exists():
            if not cache.is_dir():return False
            with os.scandir(cache) as contents:
                if next(contents,None) is not None:return False
        return True
    if not no_native_cache():
        need(not own and not previous,'Cloud: появился штатный кэш Steam. Форматы не смешиваются.')
        return None
    key=hashlib.sha256(path_key(directory.relative_to(home).as_posix()).encode()).hexdigest()[:24]
    prefix=LOCAL_NAMESPACE+key+'/'
    def inventory():
        safe(directory,home)
        result={};seen=set();count=total=0
        if directory.exists():
            need(directory.is_dir(),'Cloud: папка сохранений изменилась.')
            for current,dirs,names in os.walk(directory,followlinks=False,onerror=_raise):
                cur=Path(current);count+=len(dirs)+len(names)
                need(count<=MAX_SCAN_ENTRIES and len(cur.relative_to(directory).parts)<=14,'Cloud: превышен лимит поиска сохранений.')
                dirs[:]=[d for d in dirs if not d.startswith('.') and not d.casefold().endswith(('.app','.bundle','.framework'))]
                for d in dirs:need(not (cur/d).is_symlink(),'Cloud: ссылка внутри папки сохранений.')
                for n in names:
                    p=cur/n;relative=p.relative_to(directory).as_posix()
                    if not local_save_name(relative):continue
                    k=path_key(relative);p=safe(p,home);a=p.lstat()
                    need(stat.S_ISREG(a.st_mode) and a.st_nlink==1 and 0<a.st_size<=16*1024*1024 and k not in seen,
                         'Cloud: небезопасный, пустой, слишком большой или неоднозначный файл сохранения.')
                    total+=a.st_size
                    need(total<=MAX_TOTAL and len(result)<MAX_FILES,'Cloud: превышен лимит местных сохранений.')
                    seen.add(k);result[prefix+relative]=(a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns,a.st_ctime_ns)
        return result
    initial=inventory()
    if not initial and not own and not previous:return None
    need(set(base)<=set(own),'Cloud: исчезли ранее подтверждённые облачные сохранения SteamLegacy.')
    names=set(initial)|set(own)
    need(len(names)<=MAX_FILES and len({path_key(n) for n in names})==len(names),'Cloud: конфликт имён сохранений.')
    paths={};actions={};policies={};conflicts={};skipped={n:'служебный файл' for n in rows if n not in own}
    window=latest_play() if latest_play else None
    for n in sorted(names):
        need(n.startswith(prefix) and local_save_name(n[len(prefix):]),'Cloud: неподтверждённое имя или папка формата SteamLegacy.')
        p=safe(directory/n[len(prefix):],home);row=own.get(n);prior=prior_entries.get(n,{})
        remote=row[0] if row else None
        need(not row or row[1]==('macos',),'Cloud: неизвестная платформа формата SteamLegacy.')
        l=local_rev(p)
        need((l is not None)==(n in initial),'Cloud: местный слот изменился при проверке.')
        old=tuple(base[n]) if n in base else None
        if l is not None and remote!=l and (row is None or old==remote):
            bound=(prior.get('path')==str(p) and prior.get('rev')==list(l) and prior.get('digest')==hashlib.sha256(read(p,home)).hexdigest())
            # Timestamp permits only clearly save-like files in the exact
            # catalogue location and the last authenticated closed session.
            # A prior durable intent permits resumption, not arbitrary files.
            mtime=initial[n][3]/1e9
            need(bound or (window and window[0]-2<=mtime<=window[1]+2),
                 'Cloud: найден сохранённый слот без подтверждённого запуска. Сыграй, сохранись и закрой игру.')
        paths[n]=p;policies[n]=('macos',)
        if l is None:actions[n]=('download',None,remote)
        elif l==remote:actions[n]=('equal',l,remote)
        elif remote is None or remote==old:actions[n]=('upload',l,remote)
        else:conflicts[n]=(l,remote)
    # During create-only restore the inventory will grow by our verified
    # publications; the existing sync engine protects each destination.
    restoring=any(a=='download' for a,_,_ in actions.values())
    def unchanged():
        need(no_native_cache(),'Cloud: появился штатный кэш Steam. Отправка остановлена.')
        if not restoring:need(inventory()==initial,'Cloud: местный набор сохранений изменился.')
    unchanged()
    rules_hash=hashlib.sha256(json.dumps(['steamlegacy-local-save-v1',str(directory)]).encode()).hexdigest()
    legacy_hash=hashlib.sha256(json.dumps([str(directory),['**'],'remote-catalog-v1']).encode()).hexdigest()
    return dict(paths=paths,actions=actions,policies=policies,conflicts=conflicts,skipped=skipped,
                rules_hash=rules_hash,legacy_empty_rules_hash=legacy_hash,storage_mode='steamlegacy',cache_guard=unchanged)


def remote_plan(root, home, folder, ufs, rows, base, binding, shipped, *, catalog=None, manifest_loader=None, prior_paths=None, cache_window=None, cache_confirmation=None, cache_baseline=None, prior_entries=None, recover_missing_cache=False, selected=None, budget=None, latest_play=None):
    """Restore only to a unique game directory; the Steam cache is read-only."""
    app = binding['app']
    if catalog is None:
        catalog = catalog_api.load(root)
    locations = catalog_api.locations(catalog, app, folder, home)
    if selected is None:
        if any(n.startswith(LOCAL_NAMESPACE) for n in rows) or any(str(ufs.get(k,'' )).isdigit() and int(ufs[k])>0 for k in ('quota','maxnumfiles')):
            pilot=local_namespace_plan(root,home,folder,rows,base,binding,catalog,locations,latest_play,prior_entries or {})
            if pilot is not None:return pilot
    skipped, candidates = {}, {}
    for name, row in rows.items():
        if Path(name).name.casefold() in SERVICE:
            skipped[name] = 'служебный файл'
        elif row[1] and not {'all', 'macos'}.intersection(row[1]):
            skipped[name] = 'сохранение предназначено для другой платформы'
        else:
            need(valid(name) and {'all', 'macos'}.intersection(row[1]),
                 'Cloud: не подтверждено безопасное имя или платформа файла Remote Storage.')
            candidates[name] = row
    if not candidates and not any(str(ufs.get(k, '')).isdigit() and int(ufs[k]) > 0
                                  for k in ('quota', 'maxnumfiles')):
        if skipped and any(v != 'служебный файл' for v in skipped.values()):
            raise Stop('Cloud: в Steam нет подтверждённых сохранений для macOS.')
        raise Stop('Cloud: Steam не подтвердил облачное хранилище для этой игры.')
    need(isinstance(shipped, (set, frozenset)) and bool(shipped), 'Cloud: отсутствуют сведения о файлах игры.')
    external = shipped == EXTERNAL_DEPOTS
    # Match each remote name, not merely a folder that matches the entire list.
    # A second folder matching even one of the files makes that file ambiguous.
    if selected is None:
        cache_scope='<root>/userdata/<storeUserId>/'+str(app)
        rules=catalog.get(str(app),[])
        # A whole-app userdata rule describes this application's Steam-owned
        # storage, NOT a writable directory. Only read the exact remote subtree.
        # Reject mixed/unrecognized rules rather than expanding their scope.
        if (not locations and isinstance(rules,list) and rules and
            len(rules)<=catalog_api.MAX_RULES and
            all(isinstance(x,str) and (x.rstrip('/') in (cache_scope,cache_scope+'/remote')
                or x.startswith(cache_scope+'/remote/')) for x in rules)):
            whole=any(x.rstrip('/')==cache_scope for x in rules)
            masks=['**'] if whole else catalog_api.remote_masks(catalog,app)
            if masks:
                return cache_only_plan(home,binding,rows,candidates,base,skipped,masks,latest_play,prior_entries or {})
        if not locations and catalog_api.remote_masks(catalog,app):
            raise Stop('Cloud: известен только кэш Steam, а папка сохранений игры не подтверждена. Используй штатную синхронизацию Steam для этой игры.')
        assigned={}
        for name,row in candidates.items():
            hits=[d for d,ms in locations.items() if any(catalog_api.matches_mask(name,m) for m in ms)]
            need(len(hits)==1,'Cloud: нет единственной подтверждённой папки Remote Storage. Ничего не изменено.')
            assigned.setdefault(hits[0],{})[name]=row
        if not assigned:
            need(len(locations)==1,'Cloud: нет единственной подтверждённой папки Remote Storage. Ничего не изменено.')
            assigned[next(iter(locations))]={}
        if len(assigned)>1:
            return split_remote_plan(root,home,folder,ufs,rows,base,binding,shipped,catalog,
                                     manifest_loader,locations,assigned,skipped)
        directory=next(iter(assigned))
        masks=locations[directory]
    else:
        directory,masks=selected
    need(not directory.is_relative_to(root), 'Cloud: папка SteamLegacy не является папкой сохранений.')
    safe(directory, home)
    if external and directory.is_relative_to(folder):
        # Native Steam installs may lack SteamLegacy's local manifest cache.
        # Verify the exact installed depot manifests before any save transfer.
        if manifest_loader is not None:
            shipped = manifest_loader()
        need(isinstance(shipped, (set, frozenset)) and bool(shipped) and shipped != EXTERNAL_DEPOTS,
             'Cloud: для сохранений внутри игры требуется проверенный список файлов депота.')
    shipped = {path_key(p) for p in shipped}
    mutable = {family(n): set() for n in candidates if family(n) is not None}
    for n, row in candidates.items():
        if family(n) in mutable:
            mutable[family(n)].add(tuple(row[1]))
    local_names = set(); scanned = budget if budget is not None else [0]
    if directory.is_dir():
        for current, dirs, names in os.walk(directory, followlinks=False, onerror=_raise):
            scanned[0] += len(dirs) + len(names)
            need(scanned[0] <= MAX_SCAN_ENTRIES, 'Cloud: превышен лимит поиска сохранений.')
            cur = Path(current)
            need(len(cur.relative_to(directory).parts) <= 16, 'Cloud: слишком глубокая папка сохранений.')
            dirs[:] = [d for d in dirs if not d.startswith('.') and not d.casefold().endswith(('.app','.bundle','.framework'))
                       and not (cur/d).is_symlink()]
            for name in names:
                n = str((cur/name).relative_to(directory))
                if (name.casefold() in SERVICE or not valid(n)
                    or not any(catalog_api.matches_mask(n, m) for m in masks)):
                    continue
                local_names.add(n)
    need(len(local_names | candidates.keys()) <= MAX_FILES, 'Cloud: слишком много сохранений.')
    all_keys = {path_key(n) for n in local_names | candidates.keys()}
    need(len(all_keys) == len(local_names | candidates.keys()), 'Cloud: конфликт имён сохранений.')
    actions, paths, policies, conflicts = {}, {}, {}, {}
    for n in sorted(local_names | candidates.keys()):
        p = safe(directory/n, home)
        if p.is_relative_to(folder) and path_key(p.relative_to(folder)) in shipped:
            need(n not in candidates, 'Cloud: облачный путь совпадает с файлом игры.')
            continue
        if n in skipped:
            continue
        if n in candidates:
            rev, platforms, _ = candidates[n]
        else:
            explicit = any(m not in BROAD and catalog_api.matches_mask(n,m) for m in masks)
            match = mutable.get(family(n),set())
            if not match and explicit:
                match = {tuple(row[1]) for row in candidates.values()}
                if not candidates:
                    match = {('macos',)}
            if len(match) != 1:
                continue
            rev, platforms = None, next(iter(match))
        l = local_rev(p); old = tuple(base[n]) if n in base else None
        paths[n], policies[n] = p, platforms
        if l is None:
            need(rev is not None, 'Cloud: местный файл исчез во время проверки.')
            a = 'download'
        elif rev == l:
            a = 'equal'
        elif rev is None or rev == old:
            a = 'upload'
        else:
            conflicts[n] = (l, rev)
            continue
        actions[n] = (a,l,rev)
    review=None; approved_digest=None; rebound={}; shadows={}; recovery={}; mirrors={}; adopted={}; cache_replacements={}
    rules = hashlib.sha256(json.dumps([str(directory), sorted(masks), 'remote-catalog-v1']).encode()).hexdigest()
    if cache_baseline and cache_baseline.get('rules_hash')!=rules:
        cache_baseline=None
    if selected is None and (prior_paths or cache_window):
        review,approved_digest=add_cache(home, binding, catalog_api.remote_masks(catalog,app), directory, folder, masks,
                  shipped, rows, candidates, paths, actions, policies, conflicts, local_names,
                  prior_paths or {}, cache_window, cache_confirmation,
                  cache_baseline, prior_entries or {}, rebound, shadows,
                  recovery, recover_missing_cache, mirrors, adopted, cache_replacements)
    need(set(base) <= candidates.keys(), 'Cloud: в облаке исчезли ранее подтверждённые файлы.')
    return dict(paths=paths, actions=actions, policies=policies, conflicts=conflicts, skipped=skipped, rules_hash=rules, review=review, approved_digest=approved_digest, rebound=rebound, shadows=shadows, recovery=recovery, mirrors=mirrors, adopted=adopted, cache_replacements=cache_replacements,
                cache_checks=cache_checks(home,binding,catalog,candidates))

def cache_only_plan(home,binding,rows,candidates,base,skipped,masks,latest_play,prior_entries):
    """Upload/verify a Steam-owned cache without ever writing into it.

    Only account/AppID-bound remote files indexed by Steam itself, no loose
    files or sibling userdata. Existing remote platform masks are preserved;
    initial new files need an exact native metadata digest and a recent Play.
    Cloud-only restores are explicitly blocked: Steam owns its local cache.
    """
    import vdf
    directory=safe(cache_root(home,binding['app'],binding['account']),home)
    metadata=safe(directory.parent/'remotecache.vdf',home)
    if not directory.is_dir():
        raise Stop('Cloud: папка remote ещё не создана Steam. Сыграй и сохранись; восстановление кэша требует Steam.')
    need(metadata.is_file(),'Cloud: Steam не подтвердил список файлов remote.')
    raw=read(metadata,home)
    try:
        index=vdf.loads(raw.decode('utf-8-sig'),mapper=vdf.VDFDict,merge_duplicate_keys=False)
        top=list(index.items())
        need(len(top)==1 and top[0][0]==str(binding['app']) and isinstance(top[0][1],vdf.VDFDict),
             'Cloud: remotecache относится к другой игре.')
        entries={};canonical=set()
        for name,value in top[0][1].items():
            if Path(name).name.casefold() in SERVICE:continue
            if not isinstance(value,vdf.VDFDict):continue
            key=path_key(name)
            need(key not in canonical,'Cloud: неоднозначный индекс Steam remote.')
            canonical.add(key);fields={}
            for k,v in value.items():
                k=k.casefold()
                need(k not in fields,'Cloud: неоднозначные поля Steam remote.')
                fields[k]=v
            if fields.get('root')!='0':continue
            if fields.get('persiststate','0')!='0':continue
            entries[name]=fields
    except (UnicodeError,ValueError,SyntaxError,KeyError,AttributeError,TypeError):
        raise Stop('Cloud: индекс Steam remote не удалось проверить.') from None
    def inventory():
        safe(directory,home)
        need(directory.is_dir(),'Cloud: папка Steam remote изменилась.')
        result={};seen=set();count=0;total=0
        for current,dirs,names in os.walk(directory,followlinks=False,onerror=_raise):
            count+=len(dirs)+len(names)
            need(count<=MAX_SCAN_ENTRIES,'Cloud: превышен лимит проверки Steam remote.')
            cur=Path(current)
            need(len(cur.relative_to(directory).parts)<=16,'Cloud: слишком глубокая папка remote.')
            for d in dirs:
                need(not (cur/d).is_symlink() and not d.startswith('.'),'Cloud: небезопасная папка Steam remote.')
            for file in names:
                if file.casefold() in SERVICE:continue
                p=safe(cur/file,home);name=p.relative_to(directory).as_posix()
                need(valid(name) and any(catalog_api.matches_mask(name,m) for m in masks),
                     'Cloud: в Steam remote есть неподтверждённое имя. Ничего не отправлено.')
                a=p.lstat();key=path_key(name)
                need(stat.S_ISREG(a.st_mode) and a.st_nlink==1 and 0<=a.st_size<=16*1024*1024 and key not in seen,
                     'Cloud: небезопасный или неоднозначный файл Steam remote.')
                total+=a.st_size
                need(total<=MAX_TOTAL and len(result)<MAX_FILES,'Cloud: превышен лимит чтения Steam remote.')
                seen.add(key);result[name]=(a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns,a.st_ctime_ns)
        return result
    initial=inventory()
    def unchanged():
        need(read(metadata,home)==raw and inventory()==initial,
             'Cloud: кэш или индекс Steam изменился во время проверки. Отправка остановлена.')
    need(not (set(candidates)-set(initial)),
         'Cloud: отсутствует местная копия в Steam remote. Восстановление требует штатной синхронизации Steam; ничего не записано.')
    need(set(base)<=set(candidates),'Cloud: в облаке исчезли ранее подтверждённые файлы.')
    need(len({path_key(n) for n in set(initial)|set(rows)})==len(set(initial)|set(rows)),
         'Cloud: конфликт имён Steam remote.')
    paths={};actions={};policies={};conflicts={}
    window=latest_play() if latest_play else None
    for name in sorted(initial):
        if name in skipped:continue
        need(name in entries,'Cloud: файл Steam remote отсутствует в подтверждённом индексе.')
        p=safe(directory/name,home)
        data=read(p,home);local=sig(data)
        old=tuple(base[name]) if name in base else None
        row=candidates.get(name)
        remote,platforms=(row[0],row[1]) if row else (None,('macos',))
        if row is None:
            # Preserve a known native platform mask for new Remote Storage
            # objects. A missing mask is not permission to assume "all".
            native_mask=entries[name].get('platformstosync2')
            if native_mask is not None:
                need(isinstance(native_mask,str) and re.fullmatch(r'-1|[0-9]{1,10}',native_mask),
                     'Cloud: не подтверждены платформы нового файла Steam remote.')
                mask=int(native_mask)
                if mask in (-1,0xffffffff):platforms=('all',)
                else:
                    desktop={1:'windows',2:'macos',8:'linux'}
                    need(mask&2 and not mask&~sum(desktop),
                         'Cloud: новый файл Steam remote предназначен для неизвестной платформы.')
                    platforms=tuple(sorted(v for bit,v in desktop.items() if mask&bit))
        if remote!=local:
            # A different cached revision is only eligible if observed in an
            # authenticated completed play session. A durable earlier intent
            # may be resumed by its already bound file digest and path.
            mtime=initial[name][3]/1e9
            prior=prior_entries.get(name,{})
            bound=(prior.get('path')==str(p) and prior.get('rev')==list(local)
                   and prior.get('digest')==hashlib.sha256(data).hexdigest())
            need(bound or (window and window[0]<=mtime<=window[1]),
                 'Cloud: сохранись в игре и выйди через SteamLegacy; актуальный файл remote не подтверждён.')
            if row is None:
                # A brand-new cloud object must also be exactly indexed by
                # Steam; do not infer a new object from a broad userdata rule.
                fields=entries[name]
                need(str(fields.get('size',''))==str(local[0]) and
                     str(fields.get('sha','')).lower()==local[1],
                     'Cloud: новый файл ещё не подтверждён индексом Steam remote.')
        paths[name]=p;policies[name]=platforms
        if remote==local:actions[name]=('equal',local,remote)
        elif remote is None or remote==old:actions[name]=('upload',local,remote)
        else:conflicts[name]=(local,remote)
    unchanged()
    rules=hashlib.sha256(json.dumps(['steam-remote-read-only-v1',str(directory),sorted(masks)]).encode()).hexdigest()
    return dict(paths=paths,actions=actions,policies=policies,conflicts=conflicts,skipped=skipped,
                rules_hash=rules,cache_guard=unchanged,cache_only=True)

def add_cache(home,binding,cache_masks,directory,folder,masks,shipped,rows,candidates,
              paths,actions,policies,conflicts,local_names,prior_paths,cache_window,confirmation,cache_baseline,prior_entries,rebound,shadows,recovery,recover_missing_cache,mirrors,adopted,cache_replacements):
    """Read the scoped cache; never publish locally or guess a competing revision."""
    cache=cache_root(home,binding['app'],binding['account'])
    def covered(n):
        return (valid(n) and Path(n).name.casefold() not in SERVICE and
                any(catalog_api.matches_mask(n,m) for m in cache_masks))
    window=cache_window() if cache_window else None
    before=cache_baseline.get('cache') if (window and cache_baseline and
                                           cache_baseline.get('masks')==cache_masks) else None
    need(before is None or isinstance(before,dict),'Cloud: повреждена проверка до запуска.')
    cache_bytes=0

    # Existing cloud slots: use the exact pre-game bytes as common ancestor.
    # An unverified or stale cache copy cannot replace a known cloud slot.
    for n,prior in prior_paths.items():
        p=cache/n
        bound=str(p)==prior
        if not bound and (before is None or not p.exists()):
            continue
        appeared_in_session = False
        if not bound and n not in before:
            # Recognize a replica created during the verified game session.
            # Only the original, unchanged game-side copy may anchor it.
            if not covered(n) or n not in candidates:
                continue
            safe(p,home)
            created=p.lstat()
            if not stat.S_ISREG(created.st_mode) or not window[0]<=created.st_mtime<=window[1]:
                continue
            prior_entry=prior_entries.get(n,{})
            remote,platforms,_=candidates[n]
            if list(remote)!=prior_entry.get('rev') or list(platforms)!=prior_entry.get('platforms'):
                if actions.get(n,('conflict',))[0]=='equal':
                    raise Stop('Cloud: облачная копия изменилась во время игры. Ничего не отправлено.')
                continue
            native=safe(directory/n,home)
            appeared_in_session=(prior==str(native) and n in local_names and
                                 actions.get(n,('conflict',))[0]=='equal' and
                                 hashlib.sha256(read(native,home)).hexdigest()==prior_entry.get('digest'))
        need(n in candidates and covered(n),'Cloud: не подтверждён путь слота в кэше Steam.')
        old=prior_entries.get(n,{})
        shadow=old.get('shadow')
        native=safe(directory/n,home)
        mirror_digest=hashlib.sha256(read(native,home)).hexdigest() if bound and n in local_names else None
        safe(p,home)
        if bound and not p.exists():
            need(recover_missing_cache and not native.exists() and actions.get(n,('conflict',))[0]=='download',
                 'Cloud: слот в кэше пропал, а вторую местную копию нельзя безопасно заменить.')
            # The cache is never a download destination. Re-bind only to the same
            # catalogue's confirmed game path, and only after create-only restore.
            recovery[n]=prior
            continue
        cache_bytes+=p.lstat().st_size
        need(cache_bytes<=MAX_TOTAL,'Cloud: превышен лимит проверки кэша.')
        payload=read(p,home); checked=sig(payload)
        hd=hashlib.sha256(payload).hexdigest()
        rev, platform, _ = candidates[n]
        if bound and mirror_digest is not None:
            if shadow is None and mirror_digest==hd==old.get('digest') and checked==rev:
                # Reconcile a mirror that was created before a prior interrupted
                # journal commit. Never adopt a different local version.
                shadow=mirror_digest
                adopted[n]=shadow
            if mirror_digest!=shadow:
                prev_mirror=cache_baseline.get('mirrors',{}).get(n) if before is not None else None
                need(window and prev_mirror==shadow==hd==old.get('digest') and
                     list(rev)==old.get('rev') and list(platform)==old.get('platforms') and
                     actions.get(n,('conflict',))[0]=='upload',
                     'Cloud: местные копии слота различаются. Ничего не заменено.')
                # The verified game folder, not the stale Steam cache, changed.
                rebound[n]=dict(path=prior)
                shadows[n]=(p,hd)
                continue
            shadows[n]=(native,shadow)
            conflicts.pop(n,None)
        if checked==rev:
            if bound:
                paths[n],actions[n],policies[n]=p,('equal',checked,rev),platform
                if recover_missing_cache and mirror_digest is None:
                    need(old.get('digest')==hd and old.get('rev')==list(rev)
                         and old.get('platforms')==list(platform),
                         'Cloud: кэш не совпадает с подтверждённой облачной версией.')
                    mirrors[n]=native
            continue
        if not bound and before.get(n)==hd:
            # Cache was already different before Play. Never use it to replace a save.
            continue
        old=prior_entries.get(n,{})
        stable_ancestor=(before is not None and before.get(n)==old.get('digest') and before.get(n)!=hd and
                         list(rev)==old.get('rev') and list(platform)==old.get('platforms'))
        if not (stable_ancestor or appeared_in_session):
            # Missing lineage forbids automatic upload, but a known cache slot
            # can be reviewed if the matching game-side file is absent or is
            # still exactly the last verified replica. Never guess which of
            # two independently modified local copies is the active save.
            if native.exists() and not bound:
                mirror_digest=hashlib.sha256(read(native,home)).hexdigest()
            need(old.get('path')==prior and list(platform)==old.get('platforms') and
                 ('macos' in platform or 'all' in platform) and
                 (mirror_digest is None or mirror_digest==(shadow if bound else old.get('digest'))) and
                 (bound or prior==str(native)),
                 'Cloud: изменения слота в кэше не привязаны к проверенной исходной копии. Ничего не отправлено.')
            # Include absence as evidence too, and check it again before PUT.
            cache_replacements[n]=(native,mirror_digest)
            conflicts[n]=(checked,rev)
            actions.pop(n,None)
            paths[n],policies[n]=p,platform
            if not bound:
                rebound[n]=dict(path=prior,shadow=mirror_digest)
            continue
        if not bound:
            need(n not in conflicts and actions.get(n,('conflict',))[0] in ('equal','download'),
                 'Cloud: слот изменился и в кэше, и в папке игры. Ничего не заменено.')
            if n in local_names:
                shadow=hashlib.sha256(read(native,home)).hexdigest()
                need(shadow==old['digest'],'Cloud: другая местная копия слота изменилась.')
                shadows[n]=(native,shadow)
            rebound[n]=dict(path=prior,shadow=shadow)
        paths[n],actions[n],policies[n]=p,('upload',checked,rev),platform
    if not window or not cache_masks or conflicts or not actions or any(a == 'download' for a,_,_ in actions.values()):
        return None,None
    safe(cache,home)
    occupied={path_key(n) for n in set(rows)|local_names|set(prior_paths)}
    known={}
    for n in candidates:
        if n in prior_paths and covered(n) and family(n) is not None:
            known.setdefault(family(n),set()).add(tuple(policies[n]))
    # Scan only immediate directories of known numbered save families.
    found={}; review={}; scanned=0; size=0
    for parent in sorted({fam[0] for fam in known}):
        d=safe(cache/parent,home)
        if not d.exists():
            continue
        need(d.is_dir(),'Cloud: неверная папка кэша Steam.')
        with os.scandir(d) as entries:
            for file in entries:
                scanned+=1
                need(scanned<=MAX_SCAN_ENTRIES,'Cloud: превышен лимит проверки кэша Steam.')
                p=Path(file.path)
                n=str(p.relative_to(cache))
                if not covered(n) or not any(catalog_api.matches_mask(n,m) for m in masks):
                    continue
                platform=known.get(family(n),set())
                # Every member of known is already a supported macOS row.
                # A mixed family only permits a new macOS-only slot after review.
                if not platform or path_key(n) in occupied or not file.is_file(follow_symlinks=False):
                    continue
                q=safe(directory/n,home)
                if q.is_relative_to(folder) and path_key(q.relative_to(folder)) in shipped:
                    continue
                stamp=p.lstat()
                if not stat.S_ISREG(stamp.st_mode):
                    continue
                size+=stamp.st_size
                need(size<=MAX_TOTAL and len(actions)+len(found)+len(review)<MAX_FILES,
                     'Cloud: превышен лимит проверки файлов кэша.')
                payload=read(p,home)
                rev=sig(payload)
                after=p.lstat()
                need((stamp.st_dev,stamp.st_ino,stamp.st_size,stamp.st_mtime_ns,stamp.st_ctime_ns) ==
                     (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns),
                     'Cloud: слот в кэше изменился при проверке.')
                need(not any(path_key(k)==path_key(n) for k in (*found,*review)),'Cloud: конфликт имён слотов в кэше.')
                if before is not None and n not in before and not any(path_key(k)==path_key(n) for k in before):
                    found[n]=(p,rev,next(iter(platform)) if len(platform)==1 else ('macos',))
                elif before is not None and before.get(n)==hashlib.sha256(payload).hexdigest():
                    continue
                else:
                    review[n]=(p,rev,('macos',),hashlib.sha256(payload).hexdigest())
                need(len(actions)+len(found)+len(review)<=MAX_FILES,'Cloud: слишком много сохранений.')
    if review and not found and not any(a=='upload' for a,_,_ in actions.values()):
        need(len(review)==1,'Cloud: найдено несколько неподтверждённых слотов в кэше. Ничего не отправлено.')
        n,(p,rev,platform,digest)=next(iter(review.items()))
        expected={k:(r[0],r[1]) for k,r in rows.items()}
        token=hashlib.sha256(json.dumps([binding,n,str(p),digest,platform,window,expected],
                                        sort_keys=True).encode()).hexdigest()
        if confirmation is None:
            return dict(name=n,size=rev[0],token=token),None
        need(confirmation==token,'Cloud: файл, сеанс или облако изменились. Подтверди новый выбор.')
        paths[n],actions[n],policies[n]=p,('upload',rev,None),platform
        return None,(n,digest)
    need(confirmation is None,'Cloud: ранее показанный слот больше не подтверждается.')
    need(len(actions)+len(found)<=MAX_FILES,'Cloud: слишком много сохранений.')
    for n,(p,rev,platform) in found.items():
        paths[n], actions[n], policies[n] = p, ('upload',rev,None), platform
    return None,None


def split_remote_plan(root,home,folder,ufs,rows,base,binding,shipped,catalog,manifest_loader,
                      locations,assigned,skipped):
    """Use multiple distinct game-side folders only with exact name ownership.
    An unbound group without existing remote names is deliberately not scanned.
    """
    need(len(assigned)<=8, 'Cloud: слишком много отдельных папок Remote Storage.')
    need(set(base)<=set().union(*(group.keys() for group in assigned.values())),
         'Cloud: в облаке исчезли ранее подтверждённые файлы.')
    if shipped==EXTERNAL_DEPOTS and any(d.is_relative_to(folder) for d in assigned) and manifest_loader:
        shipped=manifest_loader()
    budget=[0]; paths={}; actions={}; policies={}; conflicts={}; physical=set(); logical=set()
    remote_keys={path_key(n):n for n in rows}
    need(len(remote_keys)==len(rows),'Cloud: конфликт облачных имён.')
    for directory,group in sorted(assigned.items()):
        masks=locations[directory]
        sub=remote_plan(root,home,folder,ufs,group,{n:base[n] for n in group if n in base},
                        binding,shipped,catalog=catalog,selected=(directory,masks),budget=budget)
        for n,p in sub['paths'].items():
            k=path_key(n);q=path_key(p)
            need(k not in logical and q not in physical and (k not in remote_keys or n in group),
                 'Cloud: несколько папок претендуют на один файл.')
            need(sum(any(catalog_api.matches_mask(n,m) for m in ms) for ms in locations.values())==1,
                 'Cloud: несколько правил подходят для файла. Ничего не записано.')
            logical.add(k);physical.add(q)
            need(len(logical)<=MAX_FILES,'Cloud: слишком много сохранений.')
            paths[n]=p
        actions.update(sub['actions']);policies.update(sub['policies']);conflicts.update(sub['conflicts'])
    # Tie the full map to this installation even when a remote group changes.
    rules=hashlib.sha256(json.dumps(['remote-catalog-multi-v1',
                       [(str(d),sorted(ms)) for d,ms in sorted(locations.items())]]).encode()).hexdigest()
    return dict(paths=paths, actions=actions, policies=policies, conflicts=conflicts, skipped=skipped, rules_hash=rules,
                cache_checks=cache_checks(home,binding,catalog,set().union(*(group.keys() for group in assigned.values()))))

def cache_checks(home,binding,catalog,names):
    masks=catalog_api.remote_masks(catalog,binding['app'])
    # An additional local replica can make a newly arrived cloud name a conflict.
    if not masks:return {}
    root=cache_root(home,binding['app'],binding['account'])
    return {n:root/n for n in names if any(catalog_api.matches_mask(n,m) for m in masks)}
