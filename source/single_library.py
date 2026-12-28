"""One physical game directory, owned by Steam. No synthetic ACF and no backup copies."""
import os, shutil, time, subprocess
from pathlib import Path
import native_bridge as b
from local import read_json, verify

JOB='.steamlegacy-job.json'

def destination(home, config):
    base=b.steam_base(home)/'steamapps'
    b.need(base.is_dir() and not base.is_symlink(),'Не найдена основная библиотека Steam')
    b.need(not any(p.is_symlink() for p in (base,*base.parents)),'Небезопасный путь библиотеки Steam')
    common=base/'common';common.mkdir(exist_ok=True)
    b.need(not common.is_symlink() and common.resolve().parent==base.resolve(),'Небезопасный путь Steam')
    return common/b.safe_component(config.get('installdir'))

def write_slot_idle(home,app,config,reader=b.load_vdf,processes=None):
    """Conservative per-app observation, NOT a shared lock with Steam.
    Only an unregistered app can be written. Other Steam apps may be active.
    """
    app=str(app)
    b.need(app.isdigit() and 0<int(app)<2**32,'Неверный AppID')
    b.need(not b.acfs(home,app,reader),'Steam уже зарегистрировал игру или начал установку. Загрузка остановлена.')
    name=b.safe_component(config.get('installdir'))
    locations=[]
    for base in b.roots(home,reader):
        apps=base/'steamapps'
        for area in ('downloading','temp'):
            pending=apps/area/app
            b.need(not pending.exists() and not pending.is_symlink(),'Steam: есть незавершённая загрузка этой игры. Отмени её в Steam.')
        locations.append(str((apps/'common'/name).resolve()).casefold()+'/')
    if processes is None:
        try:processes=subprocess.check_output(['/bin/ps','-axo','comm='],timeout=3,text=True).splitlines()
        except (OSError,subprocess.SubprocessError):raise b.Stop('Не удалось проверить процессы игры. Загрузка остановлена.') from None
    for process in processes:
        path=process.strip().casefold()
        b.need(not any(path.startswith(prefix) for prefix in locations),'Игра запущена. Изменять её файлы нельзя.')
    return True

def idle(home,app,stopped,reader=b.load_vdf):
    b.need(not b.acfs(home,app,reader),'В Steam уже есть регистрация или загрузка. Не перезаписываем её.')
    b.need(stopped(),'Не удалось подтвердить, что файлы этой игры свободны.')

def begin(root,home,app,steamid,config,stopped,reader=b.load_vdf,required_bytes=0):
    idle(home,app,stopped,reader);b.no_pending(root);b.official_account(home,str(steamid),reader)
    stale=b.marker(root,app)
    if stale and not os.path.lexists(stale['folder']):
        # Steam may have removed the game via its own UI. Only discard an
        # absent preparation after checking account, no ACF and idle slot.
        b.need(str(stale['steamid'])==str(steamid),'Другой аккаунт Native Bridge')
        idle(home,app,stopped,reader);b.no_pending(root)
        b.need(not os.path.lexists(stale['folder']),'Папка игры вновь появилась.')
        games=b.records(root);games.pop(str(app),None)
        if games:b.publish(root,games)
        else:(root/b.MARK).unlink()
    b.need(not b.marker(root,app),'Игра уже зарегистрирована Native Bridge')
    # A fresh Steam client may not have created steamapps yet. Check the
    # existing Steam root, not a nonexistent child, before making directories.
    base=b.steam_base(home)
    b.need(base.is_dir() and not any(p.is_symlink() for p in (base,*base.parents)), 'Не найдена безопасная папка Steam. Открой Steam и войди в аккаунт.')
    name=b.safe_component(config.get('installdir'))
    apps=base/'steamapps'
    b.need(not apps.is_symlink() and (not apps.exists() or apps.is_dir()),'Небезопасный путь библиотеки Steam')
    common=apps/'common'
    b.need(not common.is_symlink() and (not common.exists() or common.is_dir()),'Небезопасный путь Steam')
    b.need(shutil.disk_usage(apps if apps.is_dir() else base).free>=required_bytes,'Недостаточно места в библиотеке Steam')
    dest=common/name
    b.need(not dest.exists() and not dest.is_symlink(),'Папка игры уже существует. Выбери существующую установку.')
    # Existing managed copies are not silently duplicated.
    legacy=root/'Games'
    if legacy.is_dir():
        for p in legacy.iterdir():
            job=read_json(p/JOB,{}) or {} if p.is_dir() and not p.is_symlink() else {}
            b.need(str(job.get('app',''))!=str(app) and not p.name.startswith(str(app)+'-'),'Есть прежняя копия SteamLegacy. Перенеси её вместо повторного скачивания.')
    idle(home,app,stopped,reader);apps.mkdir(exist_ok=True)
    b.need(dest==destination(home,config),'Путь библиотеки изменился')
    dest.mkdir(mode=0o700)
    return dest

def check_target(root,home,app,steamid,target,config,stopped,reader=b.load_vdf):
    idle(home,app,stopped,reader);b.official_account(home,str(steamid),reader)
    b.need(target==destination(home,config) and target.is_dir() and not target.is_symlink(),'Не совпадает штатная папка игры')
    b.need(not b.marker(root,app),'Установка уже передана Steam')

def finish(root,home,app,steamid,target,job,config,stopped,reader=b.load_vdf):
    check_target(root,home,app,steamid,target,config,stopped,reader)
    b.need(str(job.get('app'))==str(app) and str(job.get('steamid'))==str(steamid) and job.get('state')=='Проверена','Установка не проверена')
    games=b.records(root);b.need(all(r['steamid']==str(steamid) for r in games.values()),'Другой аккаунт Native Bridge')
    row=dict(schema=1,app=str(app),steamid=str(steamid),folder=str(target),source=str(target),pairs=b.pair_map(job['pairs']),branch=b.branch_name(job['branch']),created=time.time())
    games[str(app)]=row;b.publish(root,games)
    return row

def move(root,home,app,steamid,source,job,config,entries,stopped,reader=b.load_vdf,notify=lambda _:None):
    idle(home,app,stopped,reader);b.no_pending(root);b.official_account(home,str(steamid),reader)
    b.need(source.parent==(root/'Games').resolve() and source.is_dir() and not source.is_symlink(),'Неверная прежняя папка')
    b.need(str(job.get('app'))==str(app) and str(job.get('steamid'))==str(steamid) and job.get('state')=='Проверена','Неверное задание')
    b.need(not b.marker(root,app),'Уже зарегистрирована')
    dest=destination(home,config);b.need(not dest.exists() and not dest.is_symlink(),'Штатная папка уже существует; ничего не удалено')
    b.need(source.stat().st_dev==dest.parent.stat().st_dev,'Перенос между дисками без копирования невозможен')
    b.need(not verify(source,entries,lambda i,n,bad:notify('Проверка перед переносом: %d/%d'%(i,n))),'Файлы не совпадают с манифестом')
    idle(home,app,stopped,reader);b.need(not dest.exists() and not dest.is_symlink(),'Папка появилась; перенос отменён')
    # Same-volume rename preserves all files, including untracked saves. No second directory.
    os.rename(source,dest)
    return finish(root,home,app,steamid,dest,job,config,stopped,reader)
