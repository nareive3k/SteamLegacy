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
    '.esg', '.cloud', '.sfs', '.wld', '.plr', '.rpgsave', '.rmmzsave'}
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


def remote_plan(root, home, folder, ufs, rows, base, binding, shipped, *, catalog=None, manifest_loader=None, prior_paths=None, cache_window=None, cache_confirmation=None, cache_baseline=None, prior_entries=None, recover_missing_cache=False, selected=None, budget=None):
    """Restore only to a unique game directory; the Steam cache is read-only."""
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
    app = binding['app']
    need(isinstance(shipped, (set, frozenset)) and bool(shipped), 'Cloud: отсутствуют сведения о файлах игры.')
    external = shipped == EXTERNAL_DEPOTS
    if catalog is None:
        catalog = catalog_api.load(root)
    locations = catalog_api.locations(catalog, app, folder, home)
    # Match each remote name, not merely a folder that matches the entire list.
    # A second folder matching even one of the files makes that file ambiguous.
    if selected is None:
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
