"""One-button manual Steam Cloud. A durable, path-bound pull precedes a push."""
import fcntl
import hashlib
import json
import os
import re
import time

from cloud_slot import Stop, need, safe, read, sig, atomic_bytes
from cloud_restore import fetch, publish
from unified_cloud import auto_review_plan, get_rows, revisions, upload, verify_uploaded, MAX_TOTAL


class OccupiedSaves(Stop):
    def __init__(self, paths, reviews=None, cache_conflict=False):
        super().__init__('Cloud: изменения слота в кэше не привязаны к проверенной исходной копии. Ничего не отправлено.'
                         if cache_conflict else 'Cloud: местный и облачный прогресс различаются. '
                         'Отсутствующих файлов нет; ничего не заменено.')
        self.paths = paths
        self.reviews = reviews or []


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
    def current():
        guard()
        fresh = get_rows(client, int(app))
        need(revisions(fresh) == expected, 'Cloud: облако изменилось во время проверки.')
        return fresh
    def persist():
        atomic_bytes(state, root, json.dumps(record, sort_keys=True).encode())
        fd = os.open(state.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    def entry(p, data, pl):
        return dict(path=str(p), rev=list(sig(data)), digest=digest(data), platforms=list(pl))
    # A pending PUT can only be reconciled by downloading, never by retransmitting.
    pending = record['pending']
    pending_name = pending.get('name') if pending is not None else None
    if pending is not None:
        desired = pending['entry']
        row = rows.get(pending_name)
        need(row and list(row[0]) == desired['rev'] and list(row[1]) == desired['platforms'],
             'Cloud: предыдущая отправка не подтверждена; повторной отправки не будет.')
        need(digest(fetch(http, row[2], row[0])) == desired['digest'],
             'Cloud: байты предыдущей отправки не подтверждены; повторной отправки не будет.')
    planning_base = {n: v['rev'] for n, v in files.items()}
    if pending is not None:
        planning_base[pending_name] = pending['entry']['rev']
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
            prior_entries[pending_name]=desired
        plan = remote_plan(root, home, folder, ufs, rows, planning_base, identity, shipped,
                           manifest_loader=manifest_loader, prior_paths=prior_paths, cache_window=window, cache_confirmation=cache_confirmation,
                           cache_baseline=baseline, prior_entries=prior_entries,
                           recover_missing_cache=pending is None and cache_confirmation is None)
    need(cache_confirmation is None or plan.get('approved_digest') is not None,
         'Cloud: ранее показанный слот больше не подтверждается.')
    paths, actions, policies = (plan[k] for k in ('paths', 'actions', 'policies'))
    need(record.get('rules_hash', plan['rules_hash']) == plan['rules_hash'],
         'Cloud: изменились правила поиска сохранений.')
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
    if pending is not None:
        need(str(paths.get(pending_name)) == desired['path'], 'Cloud: изменился путь предыдущей отправки.')
        current()
        files[pending_name] = desired
        local_only.pop(pending_name, None)
        record['pending'] = None
        record['pulled_at'] = time.time()
        persist()
        return dict(phase='verify', equal=0, download=0, upload=1, skipped=len(plan['skipped']))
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
        def before_put():
            pending_entry=entry(paths[n],data,policies[n])
            shadow=(rebound.get(n) or files.get(n) or {}).get('shadow')
            if shadow is not None:
                pending_entry['shadow']=shadow
            record['pending'] = dict(name=n, entry=pending_entry)
            persist()
        upload(client, http, int(app), n, data, policies[n], check, before_put=before_put)
        expected = verify_uploaded(client, http, int(app), n, data, expected, policies[n], guard)
        files[n] = record['pending']['entry']
        local_only.pop(n, None)
        record['pending'] = None
        record['pulled_at'] = time.time()
        persist()

    reviews = []
    if cache_confirmation is None:
        budget = 0
        for n in sorted(plan['conflicts'])[:25]:
            budget += plan['conflicts'][n][0][0]
            if budget > MAX_TOTAL:
                break
            if item := replacement(n):
                reviews.append(item)
    if replace_confirmation is not None:
        selected = next((i for i in reviews if i['token'] == replace_confirmation), None)
        need(selected is not None, 'Cloud: версии изменились или путь больше не подтверждён. Нажми Cloud заново.')
        n = selected['name']
        current()
        r = rows[n][0]
        # Verify the original cloud bytes too; bind the actual bytes sent to
        # the user's confirmation before performing a write.
        fetch(http, rows[n][2], r)
        data = read(paths[n], home)
        need(digest(data) == selected['local_digest'], 'Cloud: выбранный файл изменился.')
        def check_replacement():
            current()
            need(replacement(n) == selected and read(paths[n], home) == data,
                 'Cloud: выбранные версии изменились. Ничего не подтверждено.')
        record['rules_hash'] = plan['rules_hash']
        send_one(n, data, check_replacement)
        current()
        return dict(phase='replace', equal=0, download=0, upload=1, skipped=len(skipped))
    if conflicts:
        need(cache_confirmation is None, 'Cloud: обнаружен конфликт; выбранный файл не отправлен.')
        missing = {n:r for n,(a,l,r) in actions.items() if a == 'download' and l is None}
        conflict_paths = [str(paths[n]) for n in sorted(conflicts) if n in paths][:25]
        if not missing:
            raise OccupiedSaves(conflict_paths, reviews, bool(cache_replacements))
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
            data = fetch(http, rows[n][2], r)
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
        return dict(phase='partial_pull', equal=0, download=len(payloads),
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
            payloads[n] = fetch(http, rows[n][2], r)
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
        return dict(phase='pull', equal=sum(a == 'equal' for a, _, _ in actions.values()),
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
            data=fetch(http,rows[n][2],r)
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
        return dict(phase='pull',equal=sum(a=='equal' for a,_,_ in actions.values()),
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
                need(digest(fetch(http, rows[n][2], r)) == old['digest'],
                     'Cloud: облачные байты отличаются от исходной копии. Отправка остановлена.')
            if first_send or n not in local_only or digest(data) != local_only[n]['digest']:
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
    if not todo and plan.get('adopted'):
        for n,checksum in plan['adopted'].items():
            files[n]['shadow']=checksum
        persist()
    return dict(phase='push', equal=len(actions)-len(todo), download=0, upload=len(todo), skipped=len(skipped), first_send=bool(first_send), awaiting_first_play=bool(first_candidates and not first_send and not todo))
