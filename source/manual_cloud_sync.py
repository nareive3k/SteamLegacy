"""One-button manual Steam Cloud. A durable, path-bound pull precedes a push."""
import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path

from cloud_slot import Stop, need, safe, read, sig, atomic_bytes, ReadbackRetry, READ_DELAYS
from cloud_restore import fetch, publish
from cloud_netdiag import TransportReadbackRetry
from unified_cloud import auto_review_plan, get_rows, revisions, upload, verify_uploaded, VerifiedTargetOnly, MAX_TOTAL


class OccupiedSaves(Stop):
    def __init__(self, paths, reviews=None, cache_conflict=False, batch=None):
        super().__init__('Cloud: изменения слота в кэше не привязаны к проверенной исходной копии. Ничего не отправлено.'
                         if cache_conflict else 'Cloud: местный и облачный прогресс различаются. '
                         'Отсутствующих файлов нет; ничего не заменено.')
        self.paths = paths
        self.reviews = reviews or []
        self.batch = batch


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sync(root, home, app, steamid, folder, ufs, client, http, guard,
         notify=lambda _: None, *, shipped, played=False, manifest_loader=None, play_window=None, cache_confirmation=None, cache_baseline=None, replace_confirmation=None):
    """Use only the selected account's authenticated client and verified installation."""
    app, steamid = str(app), str(steamid)
    need(bool(re.fullmatch(r'[1-9][0-9]{0,9}', app)) and
         bool(re.fullmatch(r'[1-9][0-9]{16}', steamid)), 'Неверная привязка игры или аккаунта.')
    need(cache_confirmation is None or replace_confirmation is None, 'Cloud: два подтверждения одновременно.')
    guard()
    state = safe(root / ('ManualCloudV1-%s-%s.json' % (steamid, app)), root)
    lock = safe(state.with_suffix('.lock'), root)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop('Cloud: синхронизация уже выполняется.') from None
        return _run(state, root, home, app, steamid, folder, ufs, client, http, guard, notify, shipped, played, manifest_loader, play_window, cache_confirmation, cache_baseline, replace_confirmation)
    finally:
        os.close(fd)


def _run(state, root, home, app, steamid, folder, ufs, client, http, guard, notify, shipped, played, manifest_loader, play_window, cache_confirmation, cache_baseline, replace_confirmation):
    identity = dict(schema=1, app=app, account=steamid, folder=str(folder))
    record = json.loads(read(state, root)) if state.exists() else dict(identity, files={}, pulled_at=None, pending=None)
    need(isinstance(record, dict) and all(record.get(k) == v for k, v in identity.items()),
         'Cloud: журнал принадлежит другой установке.')
    files = record.get('files')
    local_only = record.setdefault('local_only', {})
    verified_cutoffs=record.setdefault('verified_cutoffs',{})
    need(isinstance(verified_cutoffs,dict) and all(isinstance(k,str) and type(v) in (int,float) and 0<=v<float('inf') for k,v in verified_cutoffs.items()),
         'Cloud: повреждена метка подтверждённой отправки.')
    need(isinstance(local_only, dict), 'Cloud: повреждён журнал местных файлов.')
    need(isinstance(files, dict) and 'pending' in record and 'pulled_at' in record,
         'Cloud: повреждён журнал.')
    for entry in list(files.values()) + list(local_only.values()) + ([record['pending']['entry']] if record['pending'] is not None else []):
        need(isinstance(entry, dict) and isinstance(entry.get('path'), str) and
             re.fullmatch(r'[0-9a-f]{64}', entry.get('digest', '')) is not None and
             isinstance(entry.get('rev'), list) and len(entry['rev']) == 2 and
             type(entry['rev'][0]) is int and isinstance(entry.get('platforms'), list),
             'Cloud: повреждена ревизия.')
    guard()
    rows = get_rows(client, int(app))
    expected = revisions(rows)
    cache_guard=lambda:None
    def current():
        guard()
        cache_guard()
        fresh = get_rows(client, int(app))
        need(revisions(fresh) == expected, 'Cloud: облако изменилось во время проверки.')
        return fresh
    def checked_fetch(url,rev,stage):
        try:return fetch(http,url,rev)
        except Stop as e:
            raise Stop('Cloud: '+stage+' — '+str(e).removeprefix('Cloud: ')) from None
    def persist():
        atomic_bytes(state, root, json.dumps(record, sort_keys=True).encode())
        fd = os.open(state.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    def entry(p, data, pl):
        return dict(path=str(p), rev=list(sig(data)), digest=digest(data), platforms=list(pl))
    def mark_pending(stage):
        need(record['pending'] is not None,'Cloud: отсутствует журнал отправки.')
        record['pending'][stage]=True
        persist()

    def finish_target(name, desired, *, resume=False):
        pending=record['pending']
        cutoff=pending.get('created',state.stat().st_mtime)
        need(type(cutoff) in (int,float) and 0<=cutoff<float('inf'),'Cloud: повреждена метка отправки.')
        # Only a genuinely new Play can authorize NEW bytes of this just-
        # verified target. Earlier play remains usable for unsent other files.
        verified_cutoffs[name]=max(verified_cutoffs.get(name,0),cutoff)
        files[name]=desired
        local_only.pop(name,None)
        record['pending']=None
        if resume:
            if record['pulled_at'] is None:
                # A partially completed first upload has a proved target,
                # while the original Play receipt is still valid for others.
                record['pulled_at']=0
            # Do not consume the play receipt for unsent files or new progress.
            record['resume_verified']=True
        persist()

    def confirm_pending(pending):
        # The journal already binds an exact app/account/installation/path.
        # This operation only updates the journal after byte proof; it never
        # reads or writes local game bytes and never enrolls unrelated rows.
        desired=pending['entry']; name=pending['name']
        need(isinstance(name,str) and 0<len(name)<=1024 and not any(ord(c)<32 for c in name),
             'Cloud: повреждено имя предыдущей отправки.')
        safe(Path(desired['path']),home)
        known=files.get(name)
        need(known is None or known['path']==desired['path'],
             'Cloud: изменился путь предыдущей отправки.')
        previous=pending.get('prior')
        need(previous is None or isinstance(previous,dict) and previous.get('path')==desired['path'],
             'Cloud: изменился путь исходной версии.')
        target=(tuple(desired['rev']),tuple(desired['platforms']))
        last_read=None
        for delay in READ_DELAYS:
            if delay:time.sleep(delay)
            guard()
            fresh=get_rows(client,int(app)); row=fresh.get(name)
            if row is None or (row[0],row[1])!=target:continue
            try:data=fetch(http,row[2],row[0])
            except ReadbackRetry as e:
                if isinstance(e,TransportReadbackRetry):last_read=str(e)
                continue
            except Stop as e:
                raise Stop('Cloud: проверка предыдущей отправки — '+str(e).removeprefix('Cloud: ')+' Повторной записи не было.') from None
            need(list(sig(data))==desired['rev'] and digest(data)==desired['digest'],
                 'Cloud: байты предыдущей отправки не подтверждены; повторной отправки не будет.')
            guard(); final=get_rows(client,int(app))
            if revisions(final).get(name)!=target:continue
            # A known unrelated record may have diverged. Never adopt it,
            # even if the exact pending target has now been proven.
            others_changed=any(n!=name and (
                n not in final or list(final[n][0])!=entry['rev'] or list(final[n][1])!=entry['platforms'])
                for n,entry in files.items())
            fresh_revs,final_revs=revisions(fresh),revisions(final)
            during_read=any(n!=name and fresh_revs.get(n)!=final_revs.get(n)
                            for n in set(fresh)|set(final))
            snapshot=pending.get('snapshot')
            if snapshot is not None:
                need(isinstance(snapshot,dict),'Cloud: повреждён снимок предыдущей отправки.')
                final_json={n:[list(v[0]),list(v[1])] for n,v in final_revs.items()}
                others_changed=others_changed or any(n!=name and snapshot.get(n)!=final_json.get(n)
                        for n in set(snapshot)|set(final_json))
            finish_target(name,desired,resume=True)
            return dict(phase='verify_partial' if others_changed or during_read else 'verify',
                        equal=0,download=0,upload=0,skipped=0)
        raise Stop((last_read+' ' if last_read else 'Cloud: ')+'предыдущая отправка пока не подтверждена скачиванием. Повторной отправки не было.')

    # Reconciliation never trusts a timeout or a metadata-only match. A
    # distinct old baseline is eligible for an exact, guarded manual retry.
    pending = record['pending']
    pending_name = pending.get('name') if pending is not None else None
    retry_pending = False
    prior = None
    if pending is not None:
        desired = pending['entry']
        row = rows.get(pending_name)
        for marker in ('commit_requested','committed'):
            need(marker not in pending or pending[marker] is True,'Cloud: повреждён этап отправки.')
        if pending.get('commit_requested') or pending.get('committed') or (
                row and list(row[0])==desired['rev'] and list(row[1])==desired['platforms']):
            return confirm_pending(pending)
        else:
            known = files.get(pending_name)
            if 'prior' in pending:
                prior = pending['prior']
                need(prior is None or isinstance(prior,dict) and isinstance(prior.get('rev'),list) and
                     isinstance(prior.get('platforms'),list) and
                     re.fullmatch(r'[0-9a-f]{64}',prior.get('digest','')),
                     'Cloud: повреждена исходная ревизия предыдущей отправки.')
            elif known is not None:
                prior = known  # 6077: durable common ancestor, if available.
            else:
                raise Stop('Cloud: нет подтверждённой исходной версии предыдущей отправки. Ничего не заменено.')
            def old_matches(row):
                if prior is None:
                    return row is None
                return (row is not None and list(row[0]) == prior['rev'] and
                        list(row[1]) == prior['platforms'] and
                        digest(checked_fetch(row[2],row[0],'проверка исходной версии предыдущей отправки')) == prior['digest'])
            need(old_matches(row),'Cloud: облако отличается от исходной и отправленной версии. Ничего не заменено.')
            current()
            retry_pending = True
    planning_base = {n: v['rev'] for n, v in files.items()}
    if pending is not None and not retry_pending:
        planning_base[pending_name] = pending['entry']['rev']
    elif retry_pending and prior is None:
        planning_base.pop(pending_name,None)
    elif retry_pending:
        planning_base[pending_name]=prior['rev']
    if ufs.get('savefiles'):
        plan = auto_review_plan(home, folder, ufs, rows, planning_base, identity, shipped)
    else:
        from manual_cloud_paths import remote_plan
        since = record['pulled_at']
        prior_paths = {n: v['path'] for n,v in files.items()}
        if pending is not None:
            prior_paths[pending_name] = desired['path']
        interval = play_window(since) if since is not None and pending is None and play_window else None
        window = (lambda: interval) if interval else None
        baseline = cache_baseline(since,interval) if interval and cache_baseline else None
        prior_entries=dict(files)
        if pending is not None:
            prior_entries[pending_name]=(dict(desired,rev=prior['rev'],digest=prior['digest'],platforms=prior['platforms']) if retry_pending and prior else desired)
        plan = remote_plan(root, home, folder, ufs, rows, planning_base, identity, shipped,
                           manifest_loader=manifest_loader, prior_paths=prior_paths, cache_window=window, cache_confirmation=cache_confirmation,
                           cache_baseline=baseline, prior_entries=prior_entries,
                           recover_missing_cache=pending is None and cache_confirmation is None,
                           latest_play=(lambda:play_window(0)) if play_window else None)
    cache_guard=plan.get('cache_guard',lambda:None)
    if plan.get('cache_only'):
        # Defense in depth: no create-only publication into Steam userdata.
        need(not any(a=='download' for a,_,_ in plan['actions'].values()) and
             not any(plan.get(k) for k in ('mirrors','recovery','rebound')),
             'Cloud: запись в кэш Steam не разрешена.')
        cache_guard()
    need(cache_confirmation is None or plan.get('approved_digest') is not None,
         'Cloud: ранее показанный слот больше не подтверждается.')
    paths, actions, policies = (plan[k] for k in ('paths', 'actions', 'policies'))
    # A previous empty observation may have recorded the old broad catalogue
    # rule while silently ignoring all slots. Only this exact, empty journal
    # can migrate to the explicitly separated SteamLegacy format.
    migrate_empty=(plan.get('storage_mode')=='steamlegacy' and not files and not local_only and pending is None and
                   record.get('rules_hash')==plan.get('legacy_empty_rules_hash'))
    need(migrate_empty or record.get('rules_hash', plan['rules_hash']) == plan['rules_hash'],
         'Cloud: изменились правила поиска сохранений.')
    storage_mode=plan.get('storage_mode')
    if storage_mode:notify('Cloud: отдельный формат сохранений SteamLegacy (только macOS)…')
    rebound=plan.get('rebound',{})
    for name, old in files.items():
        if pending is not None and name==pending_name:
            continue  # Its separately verified pending path is checked below.
        need(str(paths.get(name)) == old['path'] or rebound.get(name,{}).get('path')==old['path'] or
             plan.get('recovery',{}).get(name)==old['path'],
             'Cloud: изменился путь ранее проверенного сохранения.')
    for name, old in local_only.items():
        if name in paths:
            need(str(paths[name]) == old['path'], 'Cloud: изменился путь ранее проверенного сохранения.')
    def pending_blockers():
        # Non-sensitive counters only; no paths, hashes or signed URLs in UI.
        other_conflicts=len(set(plan['conflicts'])-{pending_name})
        unresolved=sum(v not in ('служебный файл','сохранение предназначено для другой платформы')
                       for v in plan['skipped'].values())
        cache=sum(len(plan.get(k) or {}) for k in ('mirrors','recovery','rebound','shadows','cache_replacements'))
        return 'Cloud: другие местные копии требуют проверки (конфликты: %d; кэш: %d; непроверенные: %d; выбор: %d). Ничего не отправлено.' % (
            other_conflicts,cache,unresolved,bool(plan.get('review')))
    pending_batch = False
    if pending is not None:
        need(str(paths.get(pending_name)) == desired['path'], 'Cloud: изменился путь предыдущей отправки.')
        current()
        # A committed old intent is a newly proved ancestor; an uncommitted
        # intent may only be retried against the existing proved prior.
        ancestor = prior if retry_pending else desired
        path = paths[pending_name]
        data = read(path,home) if path.exists() else None
        changed = data is not None and (list(sig(data)) != desired['rev'] or digest(data) != desired['digest'])
        if retry_pending:
            need(data is not None,'Cloud: местный файл предыдущей отправки отсутствует. Ничего не отправлено.')
        if changed:
            # 6077/6078 did not record an intent timestamp. The journal was
            # persisted immediately before PUT and not edited on failure.
            # Its mtime is a conservative legacy lower bound for a new Play.
            cutoff = max(record['pulled_at'] or 0, pending.get('created', state.stat().st_mtime))
            need(played(cutoff) if callable(played) else bool(played),
                 'Cloud: местный файл изменился. Запусти игру через «Играть», сохранись, закрой её и нажми Cloud.')
        write = retry_pending or changed
        # A failed, uncommitted PUT against the byte-verified old cloud
        # can coexist with other local/cloud conflicts. Do not retry one
        # file blindly, and do not erase its durable intent. Instead permit
        # a new explicit, whole-set review, with the old pending target first.
        pending_batch = (retry_pending and write and
                         actions.get(pending_name, ('',))[0] == 'upload' and
                         bool(set(plan['conflicts']) - {pending_name}))
        if pending_batch:
            need(cache_confirmation is None and
                 list(policies[pending_name]) == desired['platforms'] and
                 (ancestor is None or ancestor['platforms']==desired['platforms']),
                 'Cloud: не подтверждены параметры предыдущей отправки.')
        else:
            reconciled_without_send=False
            if write:
                need(cache_confirmation is None and replace_confirmation is None,
                     'Cloud: нажми обычную кнопку Cloud для повторной проверки.')
                need(list(policies[pending_name]) == desired['platforms'] and
                     (ancestor is None or ancestor['platforms']==desired['platforms']),
                     'Cloud: платформа предыдущей отправки изменилась.')
                need(not plan.get('review') and not plan.get('mirrors') and
                     not plan.get('recovery') and not plan.get('rebound') and
                     not (set(plan['conflicts'])-{pending_name}) and
                     all(why in ('служебный файл','сохранение предназначено для другой платформы')
                         for why in plan['skipped'].values()),
                     pending_blockers())
                def check_retry():
                    current()
                    need(read(path,home)==data,'Cloud: местный файл изменился.')
                    for p,checksum in plan.get('shadows',{}).values():
                        need(digest(read(p,home))==checksum,'Cloud: другая местная копия изменилась.')
                    if pending_name in plan.get('cache_replacements',{}):
                        twin,checksum=plan['cache_replacements'][pending_name]
                        need((digest(read(twin,home)) if twin.exists() else None)==checksum,
                             'Cloud: другая местная копия изменилась.')
                    else:
                        twin=plan.get('cache_checks',{}).get(pending_name)
                        if twin is not None and twin!=path and twin.exists():
                            need(read(twin,home)==data,'Cloud: другая местная копия отличается.')
                check_retry()
                # If local is already the verified current cloud copy, reconcile
                # without a write (including a deliberate return to baseline).
                if ancestor is not None and digest(data)==ancestor['digest'] and list(sig(data))==ancestor['rev']:
                    desired=dict(ancestor,path=str(path))
                    reconciled_without_send=True
                    write=False
                else:
                    next_entry=entry(path,data,desired['platforms'])
                    if 'shadow' in desired:
                        next_entry['shadow']=desired['shadow']
                    def persist_intent():
                        # Preserve a previously committed pending file as the
                        # common ancestor before publishing a new intent.
                        if not retry_pending:
                            files[pending_name]=desired
                        record['pending']=dict(name=pending_name,entry=next_entry,
                                               prior=ancestor,created=time.time(),snapshot=expected)
                        persist()
                        check_retry()
                    notify('Cloud: исходная версия проверена; отправляем актуальный прогресс…' if changed else
                           'Cloud: прежняя версия подтверждена; повторяем точную отправку…')
                    upload(client,http,int(app),pending_name,data,next_entry['platforms'],check_retry,
                           before_put=persist_intent,before_commit=lambda:mark_pending('commit_requested'),
                           after_commit=lambda:mark_pending('committed'))
                    try:
                        expected=verify_uploaded(client,http,int(app),pending_name,data,expected,tuple(next_entry['platforms']),guard)
                    except VerifiedTargetOnly:
                        finish_target(pending_name,next_entry,resume=True)
                        raise
                    current()
                    desired=next_entry
            finish_target(pending_name,desired,resume=True)
            return dict(phase='push' if write or reconciled_without_send else 'verify', equal=0, download=0, upload=0 if reconciled_without_send else 1, skipped=len(plan['skipped']))
    pull = record['pulled_at'] is None
    skipped = plan['skipped']
    need(all(why in ('служебный файл', 'сохранение предназначено для другой платформы') for why in skipped.values()),
         'Cloud: часть файлов не удалось надёжно сопоставить. Ничего не отправлено.')
    # A disagreement at an occupied path must not prevent create-only recovery
    # at other confirmed, absent paths. Auto-Cloud can call a cloud-only change
    # at an occupied path "download"; it is not safe for our create-only writer.
    conflicts = set(plan['conflicts']) | {
        n for n, (a, l, _) in actions.items() if a == 'download' and l is not None
    }
    # A timestamp, file size, or changed hash does not tell us how far a game
    # progressed. With no common ancestor (or two changed branches), let the
    # user choose an exact game-side file instead of guessing across formats.
    cloud_snapshot = digest(json.dumps(expected, sort_keys=True).encode())
    cache_replacements = plan.get('cache_replacements', {})
    def replacement(n):
        l, r = plan['conflicts'][n][:2]
        p, pl = paths[n], policies[n]
        cache_copy = cache_replacements.get(n)
        if not (l and r and ('all' in pl or 'macos' in pl) and
                rows[n][0] == r and rows[n][1] == pl and
                (cache_copy is not None or (n not in rebound and n not in plan.get('shadows', {})))):
            return None
        if n in files and files[n]['platforms'] != list(pl):
            return None
        local = read(p, home)
        need(sig(local) == l, 'Cloud: местное сохранение изменилось при проверке.')
        # Do not let a conflict dialog silently choose between two local copies.
        replica = plan.get('cache_checks', {}).get(n)
        if replica is not None and replica != p:
            safe(replica, home)
            if replica.exists() and read(replica, home) != local:
                return None
        mirror = None
        if cache_copy is not None:
            twin, before = cache_copy
            safe(twin, home)
            if (digest(read(twin, home)) if twin.exists() else None) != before:
                return None
            mirror = [str(twin), before]
        local_digest = digest(local)
        stamp = [identity, plan['rules_hash'], n, str(p), local_digest, cloud_snapshot, mirror]
        return dict(name=n, size=l[0], cloud_size=r[0], local_digest=local_digest, source='cache' if cache_copy else 'game',
                    token=digest(json.dumps(stamp, sort_keys=True).encode()))

    def send_one(n, data, check):
        nonlocal expected
        check()
        notify('Cloud: отправка и проверка записанных байтов…')
        previous=current().get(n)
        prior_entry=None
        if previous is not None:
            previous_bytes=checked_fetch(previous[2],previous[0],'проверка исходного файла перед PUT')
            prior_entry=entry(paths[n],previous_bytes,previous[1])
        check()
        def before_put():
            pending_entry=entry(paths[n],data,policies[n])
            shadow=(rebound.get(n) or files.get(n) or {}).get('shadow')
            if shadow is not None:
                pending_entry['shadow']=shadow
            record['pending'] = dict(name=n, entry=pending_entry, prior=prior_entry, created=time.time(),snapshot=expected)
            persist()
        upload(client,http,int(app),n,data,policies[n],check,before_put=before_put,
               before_commit=lambda:mark_pending('commit_requested'),
               after_commit=lambda:mark_pending('committed'))
        try:
            expected=verify_uploaded(client,http,int(app),n,data,expected,tuple(policies[n]),guard)
        except VerifiedTargetOnly:
            finish_target(n,record['pending']['entry'],resume=True)
            raise
        finish_target(n,record['pending']['entry'],resume=True)

    reviews = []
    if cache_confirmation is None:
        budget = 0
        for n in sorted(plan['conflicts'])[:25]:
            budget += plan['conflicts'][n][0][0]
            if budget > MAX_TOTAL:
                break
            if item := replacement(n):
                reviews.append(item)
    def local_batch():
        # A single explicit choice covers all safely mapped game-side files.
        # Ambiguous cache replicas, missing paths, and incomplete inventories
        # stay in the existing fail-closed flow, never a forced overwrite.
        if (not conflicts or cache_confirmation is not None or any(plan.get(k) for k in
                ('review','mirrors','recovery','rebound','shadows','cache_replacements','approved_digest','adopted'))):
            return None, {}
        snapshot={}
        replacements=set(conflicts)
        for n in sorted(set(actions)|replacements):
            if n in plan['conflicts']:
                l,r=plan['conflicts'][n][:2]
            else:
                _,l,r=actions[n]
            if l is None or n not in paths or n not in policies:
                return None, {}
            pl=tuple(policies[n])
            write=n in replacements or actions[n][0]=='upload'
            if write and not ('all' in pl or 'macos' in pl):
                return None, {}
            if r is not None and (n not in rows or rows[n][0]!=r or tuple(rows[n][1])!=pl):
                return None, {}
            if r is None and (n in rows or n in files):
                return None, {}
            if n in files and (files[n].get('shadow') is not None or files[n]['platforms']!=list(pl)):
                return None, {}
            if r is None and not (played(0) if callable(played) else bool(played)):
                return None, {}
            if l[0]>MAX_TOTAL or (r is not None and r[0]>MAX_TOTAL):
                return None, {}
            snapshot[n]={'path':str(paths[n]),'local_rev':list(l),'remote_rev':list(r) if r is not None else None,
                         'platforms':list(pl),'write':write}
        if not snapshot or len(snapshot)>256 or sum(v['local_rev'][0]+(v['remote_rev'][0] if v['remote_rev'] else 0)
                                                   for v in snapshot.values())>MAX_TOTAL:
            return None, {}
        for n,v in snapshot.items():
            value=read(paths[n],home)
            need(list(sig(value))==v['local_rev'],'Cloud: местный файл изменился при проверке.')
            v['digest']=digest(value)
            twin=plan.get('cache_checks',{}).get(n)
            if twin is not None and twin!=paths[n]:
                safe(twin,home)
                if twin.exists() and read(twin,home)!=value:
                    return None, {}
                v['replica']=[str(twin),digest(value) if twin.exists() else None]
        count=sum(v['write'] for v in snapshot.values())
        if not count:
            return None, {}
        token=digest(json.dumps(['local-batch-v2',identity,plan['rules_hash'],expected,snapshot,pending if pending_batch else None],
                                sort_keys=True).encode())
        return {'token':token,'count':count,'replaced':sum(v['write'] and v['remote_rev'] is not None
                     for v in snapshot.values()),'new':sum(v['write'] and v['remote_rev'] is None
                     for v in snapshot.values()),'equal':len(snapshot)-count}, snapshot

    batch,snapshot=local_batch() if conflicts else (None,{})
    if pending_batch:
        # Never route a pending intent through legacy single-file confirmation
        # or create-only restore. Leave the journal untouched until exact whole
        # set approval and verification. Ambiguous caches remain blocked.
        need(batch is not None and snapshot.get(pending_name,{}).get('write'),
             pending_blockers())
        need(replace_confirmation is None or replace_confirmation==batch['token'],
             'Cloud: версии изменились. Нажми Cloud заново.')
        if replace_confirmation is None:
            raise OccupiedSaves([str(paths[n]) for n in sorted(conflicts) if n in paths][:25],[],False,batch)
    if replace_confirmation is not None and batch and batch['token']==replace_confirmation:
        def check_batch():
            current()
            for n,v in snapshot.items():
                data=read(paths[n],home)
                need(list(sig(data))==v['local_rev'] and digest(data)==v['digest'],
                     'Cloud: местные сохранения изменились. Отправка остановлена.')
                replica=v.get('replica')
                if replica is not None:
                    p=safe(Path(replica[0]),home)
                    need((digest(read(p,home)) if p.exists() else None)==replica[1],
                         'Cloud: другая местная копия изменилась. Отправка остановлена.')
        # Preflight every existing remote object before the first write.
        # Equal files become a common ancestor only after byte verification.
        check_batch()
        notify('Cloud: проверяем обе версии выбранных сохранений…')
        for n,v in snapshot.items():
            if v['remote_rev'] is not None:
                current()
                old=checked_fetch(rows[n][2],rows[n][0],'проверка конфликта перед отправкой')
                need(list(sig(old))==v['remote_rev'],'Cloud: облачный файл изменился.')
                if not v['write']:
                    need(digest(old)==v['digest'],'Cloud: одинаковая ревизия не подтверждена байтами.')
                if pending_batch and n==pending_name and prior is not None:
                    need(digest(old)==prior['digest'],'Cloud: исходная версия предыдущей отправки изменилась.')
                if n in files and files[n]['rev']==v['remote_rev']:
                    need(digest(old)==files[n]['digest'],'Cloud: исходная облачная копия не подтверждена.')
        check_batch()
        record['rules_hash']=plan['rules_hash']
        # If resuming an uncommitted intent, overwrite only that same intent
        # before the first PUT. The prior remains durable until this target
        # is positively verified; only then can another file's intent exist.
        order=([pending_name] + [n for n in snapshot if n!=pending_name]) if pending_batch else list(snapshot)
        for n in order:
            v=snapshot[n]
            if v['write']:
                data=read(paths[n],home)
                need(digest(data)==v['digest'],'Cloud: выбранный файл изменился.')
                send_one(n,data,check_batch)
        check_batch()
        for n,v in snapshot.items():
            if not v['write']:
                equal_data=read(paths[n],home)
                need(digest(equal_data)==v['digest'],'Cloud: совпадавший местный файл изменился.')
                files[n]=entry(paths[n],equal_data,policies[n])
                local_only.pop(n,None)
        current()
        record['pulled_at']=time.time()
        record.pop('resume_verified',None)
        verified_cutoffs.clear()
        persist()
        return dict(storage_mode=storage_mode,phase='replace_batch',equal=batch['equal'],download=0,upload=batch['count'],skipped=len(skipped))

    if replace_confirmation is not None:
        selected = next((i for i in reviews if i['token'] == replace_confirmation), None)
        need(selected is not None, 'Cloud: версии изменились или путь больше не подтверждён. Нажми Cloud заново.')
        n = selected['name']
        current()
        r = rows[n][0]
        # Verify the original cloud bytes too; bind the actual bytes sent to
        # the user's confirmation before performing a write.
        checked_fetch(rows[n][2],r,'проверка конфликта перед отправкой')
        data = read(paths[n], home)
        need(digest(data) == selected['local_digest'], 'Cloud: выбранный файл изменился.')
        def check_replacement():
            current()
            need(replacement(n) == selected and read(paths[n], home) == data,
                 'Cloud: выбранные версии изменились. Ничего не подтверждено.')
        record['rules_hash'] = plan['rules_hash']
        send_one(n, data, check_replacement)
        current()
        record['pulled_at']=time.time()
        record.pop('resume_verified',None)
        verified_cutoffs.clear()
        persist()
        return dict(storage_mode=storage_mode,phase='replace', equal=0, download=0, upload=1, skipped=len(skipped))
    if conflicts:
        need(cache_confirmation is None, 'Cloud: обнаружен конфликт; выбранный файл не отправлен.')
        missing = {n:r for n,(a,l,r) in actions.items() if a == 'download' and l is None}
        conflict_paths = [str(paths[n]) for n in sorted(conflicts) if n in paths][:25]
        if not missing:
            raise OccupiedSaves(conflict_paths, reviews, bool(cache_replacements), batch)
        need(sum(r[0] for r in missing.values()) <= MAX_TOTAL, 'Cloud: превышен лимит скачивания.')
        payloads = {}
        def check_missing(n, data):
            current()
            replica = plan.get('cache_checks', {}).get(n)
            if replica is not None and replica != paths[n]:
                safe(replica, home)
                if replica.exists():
                    need(n not in plan.get('recovery', {}) and read(replica,home) == data,
                         'Cloud: другая локальная копия не совпадает. Файл не восстановлен.')
        for n,r in missing.items():
            if n in files:
                need(list(policies[n]) == files[n]['platforms'],
                     'Cloud: изменилась платформа известного сохранения.')
            current(); notify('Cloud: проверка отсутствующего сохранения…')
            data = checked_fetch(rows[n][2],r,'проверка отсутствующего сохранения')
            if n in files and list(r) == files[n]['rev']:
                need(digest(data) == files[n]['digest'], 'Cloud: прежняя облачная ревизия не прошла проверку байтов.')
            check_missing(n, data)
            payloads[n] = data
        for n,data in payloads.items():
            publish(home, paths[n], data, lambda: check_missing(n, data))
            need(read(paths[n],home) == data, 'Cloud: восстановленный файл не подтверждён.')
            files[n] = entry(paths[n],data,policies[n])
            local_only.pop(n,None)
        current()
        record['rules_hash'] = plan['rules_hash']
        # A partial download is not a new baseline for uploading the game.
        persist()
        return dict(storage_mode=storage_mode,phase='partial_pull', equal=0, download=len(payloads),
                    upload=0, skipped=len(skipped), conflicts=len(conflicts), conflict_paths=conflict_paths, replace_reviews=reviews)
    # The first click after a confirmed Play can seed a genuinely empty cloud.
    # An older first click may already have recorded these exact bytes as
    # local_only after that Play. Neither that timestamp nor that observation
    # means that anything was actually uploaded.
    empty_cloud = not files and all(skipped.get(n) == 'служебный файл' for n in rows)
    first_candidates = empty_cloud and bool(actions) and all(
        a == 'upload' and r is None for a, l, r in actions.values())
    first_send = (first_candidates and cache_confirmation is None and not plan.get('review')
                  and (played(0) if callable(played) else bool(played)))
    if first_send:
        record['rules_hash'] = plan['rules_hash']
        if storage_mode=='steamlegacy':record['pulled_at']=0
    if pull and not first_send:
        need(not (any(a == 'upload' for a, _, _ in actions.values()) and
                  any(r is not None for _, _, r in actions.values())),
             'Cloud: местный и облачный наборы сохранений различаются. Ничего не отправлено.')
        need(sum((r or l)[0] for _, l, r in actions.values()) <= MAX_TOTAL, 'Cloud: превышен лимит проверки.')
        record['rules_hash'] = plan['rules_hash']
        payloads = {}
        for n, (a, l, r) in actions.items():
            current(); notify('Cloud: проверка облачного сохранения…')
            if r is None:
                data = read(paths[n], home)
                need(sig(data) == l, 'Cloud: местное сохранение изменилось при проверке.')
                local_only[n] = entry(paths[n], data, policies[n])
                continue
            payloads[n] = checked_fetch(rows[n][2],r,'скачивание исходной версии')
            if l is not None:
                need(read(paths[n], home) == payloads[n], 'Cloud: локальные и облачные байты различаются.')
        current()
        for n, (a, l, r) in actions.items():
            if r is None:
                need(digest(read(paths[n], home)) == local_only[n]['digest'],
                     'Cloud: местное сохранение изменилось при проверке.')
                continue
            p, data = paths[n], payloads[n]
            if l is None:
                publish(home, p, data, current)
            need(read(p, home) == data, 'Cloud: сохранение не подтверждено в папке игры.')
            files[n] = entry(p, data, policies[n])
        current()
        record['pulled_at'] = time.time()
        persist()
        return dict(storage_mode=storage_mode,phase='pull', equal=sum(a == 'equal' for a, _, _ in actions.values()),
                    download=sum(a == 'download' for a, _, _ in actions.values()), upload=0, skipped=len(skipped),
                    awaiting_first_play=bool(first_candidates))

    # Restore a missing file from the current authenticated cloud revision.
    # An existing local copy is never replaced, and this pass never sends files.
    mirrors=plan.get('mirrors',{})
    refresh_needed=bool(mirrors) or any(a=='download' or (r is not None and n not in files)
                                       for n,(a,l,r) in actions.items())
    if refresh_needed:
        original_known=set(files)
        need(all(a in ('equal','download') for a,_,_ in actions.values()),
             'Cloud: есть изменения и на диске, и в облаке. Ничего не заменено.')
        pending_reads={}
        for n,(a,l,r) in actions.items():
            old=files.get(n)
            if old:
                need(list(policies[n])==old['platforms'],
                     'Cloud: изменилась платформа известного слота. Ничего не заменено.')
                if l is not None:
                    need(list(r)==old['rev'],
                         'Cloud: существующая местная и облачная версии различаются. Ничего не заменено.')
                if a=='equal':
                    need(digest(read(paths[n],home))==old['digest'], 'Cloud: локальные данные изменились.')
                    if n not in mirrors:
                        continue
            # A missing destination has no local revision to replace. New cloud
            # names may also be enrolled if their local bytes already match.
            pending_reads[n]=(l,r)
        need(sum(r[0] for _,r in pending_reads.values())<=MAX_TOTAL,'Cloud: превышен лимит скачивания.')
        payloads={}
        def check_replica(n,data):
            replica=plan.get('cache_checks',{}).get(n)
            if replica is not None and replica!=paths[n]:
                safe(replica,home)
                if replica.exists():
                    need(n not in plan.get('recovery',{}),'Cloud: слот снова появился в кэше. Папка не изменена.')
                    need(read(replica,home)==data,'Cloud: новый облачный слот отличается от копии в кэше Steam.')
        for n,(l,r) in pending_reads.items():
            current(); notify('Cloud: проверка дополнительного сохранения…')
            data=checked_fetch(rows[n][2],r,'проверка дополнительного сохранения')
            if n in files and list(r)==files[n]['rev']:
                need(digest(data)==files[n]['digest'],'Cloud: прежняя облачная ревизия не прошла проверку байтов.')
            if l is not None:
                need(read(paths[n],home)==data,'Cloud: новый слот отличается от местного.')
            check_replica(n,data)
            payloads[n]=data
        current()
        for n,data in payloads.items():
            def refresh_guard():
                current()
                check_replica(n,data)
            refresh_guard()
            if n in mirrors:
                def mirror_guard():
                    refresh_guard()
                    need(read(paths[n],home)==data,'Cloud: копия в кэше изменилась во время скачивания.')
                publish(home,mirrors[n],data,mirror_guard)
                need(read(mirrors[n],home)==data,'Cloud: копия в папке игры не подтверждена.')
                files[n]['shadow']=digest(data)
            else:
                if pending_reads[n][0] is None:
                    publish(home,paths[n],data,refresh_guard)
                need(read(paths[n],home)==data,'Cloud: сохранение не подтверждено в папке игры.')
                files[n]=entry(paths[n],data,policies[n])
                local_only.pop(n,None)
        current()
        record['pulled_at']=time.time()
        persist()
        return dict(storage_mode=storage_mode,phase='pull',equal=sum(a=='equal' for a,_,_ in actions.values()),
                    download=len(mirrors)+sum(a=='download' for a,_,_ in actions.values()),upload=0,skipped=len(skipped),
                    restored=bool(mirrors) or any(a=='download' and n in original_known for n,(a,_,_) in actions.items()))

    if plan.get('review'):
        current()
        return dict(phase='review',review=plan['review'])
    todo = {}
    need(sum(l[0] for a, l, _ in actions.values() if a == 'upload') <= MAX_TOTAL, 'Cloud: превышен лимит отправки.')
    for n, (a, l, r) in actions.items():
        p = paths[n]
        old = files.get(n)
        if old is not None:
            need(r is not None and list(r) == old['rev'] and list(policies[n]) == old['platforms'],
                 'Cloud: облачная версия изменилась. Отправка остановлена.')
        elif r is not None:
            raise Stop('Cloud: с другого устройства появились новые файлы. Отправка остановлена.')
        data = read(p, home)
        need(sig(data) == l, 'Cloud: местное сохранение изменилось при проверке.')
        if a == 'equal':
            need(old is not None and digest(data) == old['digest'], 'Cloud: изменились локальные байты.')
        elif a == 'upload':
            need('all' in policies[n] or 'macos' in policies[n], 'Cloud: не подтверждены платформы файла.')
            if old is not None:
                current()
                need(digest(checked_fetch(rows[n][2],r,'проверка перед отправкой')) == old['digest'],
                     'Cloud: облачные байты отличаются от исходной копии. Отправка остановлена.')
            if first_send or n not in local_only or digest(data) != local_only[n]['digest']:
                if n in verified_cutoffs:
                    need(played(verified_cutoffs[n]) if callable(played) else bool(played),
                         'Cloud: после подтверждённой отправки местный файл изменился. Сыграй и закрой игру перед следующей отправкой.')
                todo[n] = data
    if plan.get('approved_digest'):
        name,checksum=plan['approved_digest']
        need(set(todo)=={name} and digest(todo[name])==checksum,
             'Cloud: выбранный файл изменился. Ничего не отправлено.')
    if todo and not first_send:
        if first_candidates:
            raise Stop('Cloud: для первой отправки запусти игру через «Играть», сохранись, закрой её и нажми Cloud.')
        need(played(record['pulled_at']) if callable(played) else bool(played),
             'Cloud: сначала сыграй и закрой игру после скачивания.')
    def check_local_snapshot():
        current()
        for p,checksum in plan.get('shadows',{}).values():
            need(digest(read(p,home))==checksum,'Cloud: другая местная копия изменилась во время отправки.')
        for name, (_, snapshot, _) in actions.items():
            data = read(paths[name], home)
            checksum = digest(todo[name]) if name in todo else (files.get(name) or local_only[name])['digest']
            need(sig(data) == snapshot and digest(data) == checksum,
                 'Cloud: локальные файлы изменились во время отправки.')
    for n, data in todo.items():
        send_one(n, data, check_local_snapshot)
    current()
    if record.pop('resume_verified',False):
        record['pulled_at']=time.time()
        verified_cutoffs.clear()
        persist()
    if not todo and plan.get('adopted'):
        for n,checksum in plan['adopted'].items():
            files[n]['shadow']=checksum
        persist()
    return dict(storage_mode=storage_mode,phase='push', equal=len(actions)-len(todo), download=0, upload=len(todo), skipped=len(skipped), first_send=bool(first_send), awaiting_first_play=bool(first_candidates and not first_send and not todo))
