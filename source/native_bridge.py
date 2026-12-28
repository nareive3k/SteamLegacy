"""RC1 Native Bridge: Steam owns registration and launch.
No synthetic ACF or binary patching. Unified Cloud owns save sync separately.
"""
import json, os, re, shutil, tempfile, time, stat, subprocess, plistlib
from pathlib import Path
from local import sha1, safe_path, verify

MARK='native-bridge.json'
class Stop(Exception): pass

def need(ok,msg):
    if not ok: raise Stop(msg)

def read_json(path):
    try:
        data=json.loads(path.read_text())
        need(isinstance(data,dict),'Некорректный журнал Native Bridge')
        return data
    except (OSError,ValueError): raise Stop('Не удалось прочитать журнал Native Bridge') from None

def records(root):
    p=root/MARK
    if not p.exists() and not p.is_symlink():return {}
    need(not p.is_symlink() and p.is_file(),'Некорректный журнал Native Bridge')
    data=read_json(p)
    if data.get('schema')==1: data={str(data.get('app')):data}
    elif data.get('schema')==2:data=data.get('games')
    else:raise Stop('Некорректный журнал Native Bridge')
    need(isinstance(data,dict) and bool(data),'Некорректный журнал Native Bridge')
    accounts=set()
    for key,row in data.items():
        need(isinstance(row,dict) and row.get('schema')==1 and str(row.get('app'))==key and re.fullmatch(r'[1-9]\d{0,9}',key) and int(key)<2**32 and re.fullmatch(r'\d{17}',str(row.get('steamid',''))) and isinstance(row.get('folder'),str) and isinstance(row.get('pairs'),dict),'Некорректный журнал Native Bridge')
        branch_name(row.get('branch','public'))
        accounts.add(row['steamid'])
    need(len(accounts)==1,'В журнале разные аккаунты')
    return data

def marker(root,app=None):
    games=records(root)
    if app is not None:return games.get(str(app))
    if not games:return None
    need(len(games)==1,'Выбери конкретную игру Native Bridge')
    return next(iter(games.values()))

def publish(root,games):
    p=root/MARK
    fd,tmp=tempfile.mkstemp(prefix='.native-bridge-',dir=root)
    try:
        with os.fdopen(fd,'w') as f:json.dump(dict(schema=2,games=games),f);f.flush();os.fsync(f.fileno())
        os.replace(tmp,p)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def blocked(root,op):
    # QR renewal for the registered account is checked after authentication.
    if op=='prepare_launch' or op.startswith('cloud_'):return True
    p=root/MARK
    return (p.exists() or p.is_symlink()) and op in ('logout','keychain_enable')

def bound_account(root):
    row=next(iter(records(root).values()),None)
    return str(row['steamid']) if row else None

def no_pending(root):
    p=root/'active-games.json'
    if p.exists():need(read_json(p).get('records')==[],'Закрой все игры SteamLegacy')

def safe_component(name):
    need(isinstance(name,str) and 0<len(name)<=180 and name not in ('.','..') and not re.search(r'[\\/:\x00-\x1f]',name) and name==name.strip(),'AppInfo: неверная папка установки')
    return name

def pair_map(pairs):
    result={}
    for d,m in pairs:
        d,m=str(d),str(m)
        need(re.fullmatch('[1-9][0-9]{0,9}',d) and re.fullmatch('[1-9][0-9]{0,19}',m)
             and int(d)<2**32 and int(m)<2**64-1 and d not in result,'Неверный список depot/manifest')
        result[d]=m
    need(bool(result),'Нет проверенных манифестов')
    return result

def branch_name(value):
    need(isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',value) and value not in ('.','..'),'Неверная ветка Steam')
    return value

def verify_branch(job,depots,resolve):
    """Only a full job matching a currently published, non-passworded branch."""
    branch=branch_name(job.get('branch'))
    need(not job.get('depot') and not job.get('manifest'),'Отдельный depot или исторический манифест не поддерживается Native Bridge')
    branches=depots.get('branches',{}) if isinstance(depots,dict) else {}
    info=branches.get(branch) if isinstance(branches,dict) else None
    need(isinstance(info,dict) and str(info.get('pwdrequired','0'))=='0','Ветка '+branch+' недоступна или требует пароль')
    pairs=pair_map(job.get('pairs',[]))
    for depot,mid in pairs.items():
        need(str(resolve(int(depot),branch))==mid,'Манифест не соответствует текущей ветке '+branch+'; Steam может обновить игру')
    return branch

def selected_branch(d,key):
    config=field(d,key,{})
    need(isinstance(config,dict),'Steam: неверная конфигурация ветки')
    vals=[v for k,v in config.items() if str(k).lower()=='betakey']
    need(len(vals)<=1,'Steam: неоднозначная конфигурация ветки')
    return branch_name(vals[0] or 'public') if vals else 'public'

def branch_instructions(branch):
    return 'Steam: выбери в свойствах игры → Бета-версии ветку '+branch+' ДО установки. Затем подтверди установку в основной библиотеке. После завершения нажми Играть в SteamLegacy.'

def steam_base(home):return home/'Library/Application Support/Steam'

def load_vdf(path):
    import vdf
    need(path.is_file() and not path.is_symlink() and path.stat().st_size<=32*1024*1024,'Неверный файл метаданных Steam')
    try:
        with path.open(encoding='utf-8-sig') as f:return vdf.load(f)
    except (OSError,ValueError,SyntaxError):raise Stop('Не удалось прочитать метаданные Steam') from None

def field(node,key,default=None):
    """KeyValues lookups in Steam ignore case. Reject conflicting spellings."""
    need(isinstance(node,dict),'Steam: некорректная структура метаданных')
    matches=[v for k,v in node.items() if str(k).casefold()==key.casefold()]
    need(len(matches)<=1,'Steam: неоднозначные метаданные '+key)
    return matches[0] if matches else default

def depot_language(home,app,depots,branch,reader=load_vdf):
    """Match Steam's preferred game language when the macOS branch provides it.

    Returning None keeps the downloader's English fallback. The downloader
    still resolves entitlements and pins the exact depots in the preview.
    """
    available=set()
    if not isinstance(depots,dict):return None
    for key,meta in depots.items():
        if not str(key).isdigit() or not isinstance(meta,dict) or meta.get('dlcappid'):continue
        cfg=meta.get('config')
        if not isinstance(cfg,dict) or not isinstance(cfg.get('language'),str) or not cfg['language']:continue
        if cfg.get('oslist') and 'macos' not in str(cfg['oslist']).split(','):continue
        if cfg.get('osarch') and str(cfg['osarch'])!='64':continue
        if not isinstance(meta.get('manifests'),dict) or not meta['manifests'].get(branch):continue
        available.add(cfg['language'])
    if not available:return None
    registry=steam_base(home)/'registry.vdf'
    if not registry.is_file() or registry.is_symlink():return None
    try:
        node=reader(registry)
        for key in ('Registry','HKCU','Software','Valve','Steam'):node=field(node,key,{})
        game=field(field(node,'Apps',{}),str(app),{})
        language=field(game,'Language') or field(node,'Language')
        if isinstance(language,str) and language.lower() in available:return language.lower()
    except (Stop,OSError,ValueError,ImportError):
        pass
    return None

def roots(home,reader=load_vdf):
    base=steam_base(home); result=[base.resolve()]
    p=base/'steamapps/libraryfolders.vdf'
    if p.exists() or p.is_symlink():
        data=field(reader(p),'libraryfolders')
        need(isinstance(data,dict),'Неизвестный формат libraryfolders.vdf')
        for k,v in data.items():
            if str(k).isdigit():
                path=field(v,'path') if isinstance(v,dict) else v
                need(isinstance(path,str) and Path(path).is_absolute(),'Неизвестная библиотека Steam')
                result.append(Path(path).resolve())
    return list(dict.fromkeys(result))

def acfs(home,app,reader=load_vdf):
    result=[]
    for base in roots(home,reader):
        p=base/'steamapps'/f'appmanifest_{app}.acf'
        if p.exists() or p.is_symlink():result.append(p)
    return result

def official_account(home,steamid,reader=load_vdf):
    path=steam_base(home)/'config/loginusers.vdf'
    try:
        data=field(reader(path),'users',{})
    except (Stop,FileNotFoundError):
        if not path.exists() and not path.is_symlink():
            raise Stop('Сначала войди в тот же аккаунт в оригинальном Steam и повтори загрузку.') from None
        raise
    need(isinstance(data,dict),'Steam: некорректный список аккаунтов')
    latest=[str(k) for k,v in data.items() if isinstance(v,dict) and str(field(v,'MostRecent','0'))=='1']
    need(latest==[steamid],'Steam: войди в оригинальном клиенте в тот же аккаунт, что в SteamLegacy.')

def account_state(home,steamid,reader=load_vdf):
    if not re.fullmatch(r'\d{17}',str(steamid)):return 'unknown'
    try:official_account(home,str(steamid),reader)
    except (Stop,OSError,ValueError):return 'review'
    return 'matched'

def stage(root,home,app,steamid,source,job,config,entries,stopped,reader=load_vdf,notify=lambda _:None,verified_branch=None):
    app=str(app);steamid=str(steamid);source=source.resolve()
    need(re.fullmatch(r'[1-9]\d{0,9}',app) and int(app)<2**32 and re.fullmatch(r'\d{17}',steamid),'Неверный AppID или аккаунт')
    need(source.parent==(root/'Games').resolve() and source.is_dir(),'Выбери проверенную копию SteamLegacy')
    need(str(job.get('app'))==app and str(job.get('steamid'))==steamid and job.get('state')=='Проверена','Установка не проверена или другого аккаунта')
    branch=branch_name(job.get('branch'))
    need(not job.get('depot') and not job.get('manifest'),'Отдельный depot или исторический манифест не поддерживается')
    need(verified_branch==branch or (branch=='public' and verified_branch is None),'Ветка не подтверждена метаданными Valve')
    pairs=pair_map(job.get('pairs',[])); name=safe_component(config.get('installdir'))
    need(stopped(),'Полностью закрой оригинальный Steam перед подготовкой')
    no_pending(root);official_account(home,steamid,reader)
    games=records(root);need(app not in games,'Эта игра уже подготовлена Native Bridge')
    need(all(row['steamid']==steamid for row in games.values()),'Аккаунт Native Bridge не совпадает')
    need(not acfs(home,app,reader),'В Steam уже есть запись этой игры (возможно, незавершённая загрузка). Отмени установку только в оригинальном Steam, затем повтори. Копию SteamLegacy не удаляй.')
    base=steam_base(home)/'steamapps';need(base.is_dir() and not base.is_symlink(),'Не найдена стандартная библиотека Steam')
    common=base/'common';common.mkdir(exist_ok=True)
    need(not common.is_symlink() and common.resolve().parent==base.resolve(),'Небезопасный путь библиотеки Steam')
    dest=common/name;need(not dest.exists() and not dest.is_symlink(),'Папка в Steam уже существует; не перезаписываем её')
    total=sum(e[1] for e in entries);need(total>0 and shutil.disk_usage(base).free>total+64*1024**2,'Недостаточно места для отдельной проверочной копии')
    with tempfile.TemporaryDirectory(prefix='.sl-native-',dir=base) as tmp:
        copy=Path(tmp)/'game';copy.mkdir()
        for i,e in enumerate(entries):
            rel,size,digest,executable=e[:4];p=safe_path(source,rel);q=safe_path(copy,rel)
            q.parent.mkdir(parents=True,exist_ok=True)
            if len(e)==5:
                need(p.is_symlink() and os.readlink(p)==e[4],'Неверная ссылка в исходной игре')
                q.symlink_to(e[4]);continue
            need(p.is_file() and not p.is_symlink() and p.stat().st_nlink==1 and p.stat().st_size==size,'Исходный файл изменён или отсутствует')
            shutil.copy2(p,q)
            if i%100==0:notify('Native Bridge: копирование '+str(i)+'/'+str(len(entries)))
        notify('Native Bridge: проверка SHA-1 отдельной копии…')
        need(not verify(copy,entries),'Копия не совпадает с манифестами Valve')
        need(stopped() and not dest.exists() and not dest.is_symlink() and not acfs(home,app,reader),'Steam запущен или библиотека изменилась; публикация отменена')
        no_pending(root)
        data=dict(schema=1,app=app,steamid=steamid,folder=str(dest),source=str(source),pairs=pairs,branch=branch,created=time.time())
        # Publish persistent Cloud ownership BEFORE the separate copy becomes visible.
        games[app]=data;publish(root,games)
        os.rename(copy,dest)
    return data

def registered(root,home,app,steamid,reader=load_vdf):
    """Validate an existing registration without adopting or rewriting Steam's files.

    Steam's ACF inventories installed depots, not the paths shipped in them.
    A standalone registration therefore carries an explicit external flag.
    """
    app,steamid=str(app),str(steamid)
    need(re.fullmatch(r'[1-9][0-9]{0,9}',app) and int(app)<2**32 and
         re.fullmatch(r'[0-9]{17}',steamid),'Неверный AppID или аккаунт')
    games=records(root)
    data=games.get(app)
    need(all(row['steamid']==steamid for row in games.values()),'Игра подготовлена для другого аккаунта Steam')
    official_account(home,steamid,reader)
    files=acfs(home,app,reader)
    need(files,'Steam ещё не зарегистрировал игру')
    need(len(files)==1,'Найдены дубликаты регистрации Steam; ни одна копия не изменена')
    acf=files[0]
    need(acf.is_file() and not acf.is_symlink(),'Steam: недопустимый файл регистрации')
    d=field(reader(acf),'AppState',{})
    need(str(field(d,'appid'))==app,'Steam: другой AppID')
    selected=selected_branch(d,'UserConfig')
    branch=selected
    # Steam owns the installed branch. A stale SteamLegacy preparation record
    # cannot override an officially completed installation or branch update.
    # A branch merely selected but not mounted remains blocked.
    if field(d,'MountedConfig') is not None:
        need(selected_branch(d,'MountedConfig')==branch,'Steam: дождись установки выбранной ветки; пока смонтирована другая')
    need(str(field(d,'StateFlags'))=='4','Steam ещё не завершил установку / требует обновления')
    dest=acf.parent/'common'/safe_component(field(d,'installdir'))
    need(dest.is_dir() and not dest.is_symlink(),'Steam: не найдена папка установленной игры')
    installed=field(d,'InstalledDepots')
    need(isinstance(installed,dict) and installed,'Steam не подтвердил манифесты')
    actual=pair_map((k,field(v,'manifest')) for k,v in installed.items())
    if not data:
        need(str(field(d,'LastOwner'))==steamid,'Steam: регистрация не подтверждена для этого аккаунта')
        need(acf.parent==steam_base(home)/'steamapps' and not any(p.is_symlink() for p in dest.parents),
             'Steam: требуется установка в основной библиотеке без ссылок')
        for area in ('downloading','temp'):
            need(not os.path.lexists(acf.parent/area/app),'Steam ещё устанавливает или обновляет игру')
        need(not any(os.path.lexists(dest/name) for name in ('.steamlegacy-job.json','.DepotDownloader'))
             and not any(Path(row['folder']).resolve()==dest for row in games.values()),
             'SteamLegacy: найдены следы управляемой установки. Проверь регистрацию игры.')
        return dict(schema=1,app=app,steamid=steamid,folder=str(dest),source=str(dest),
                    pairs=actual,branch=branch,external=True)
    need(dest.resolve()==Path(data['folder']).resolve(),'Steam зарегистрировал другую папку')
    if actual!=data['pairs'] or branch!=data.get('branch','public'):
        need(str(field(d,'LastOwner'))==steamid,'Steam: обновлённая регистрация не подтверждена для этого аккаунта')
        need(acf.parent==steam_base(home)/'steamapps' and not any(p.is_symlink() for p in (dest,*dest.parents)),
             'Steam: требуется установка в основной библиотеке без ссылок')
        for area in ('downloading','temp'):
            need(not os.path.lexists(acf.parent/area/app),'Steam ещё устанавливает или обновляет игру')
        # Treat the currently registered official build as external; Cloud
        # must re-resolve its actual depot manifests, never trust the old job.
        # No writes to ACF, no marker rewrite, no direct executable launch.
        return dict(data,pairs=actual,branch=branch,external=True)
    return data

def launch(root,home,app,steamid,steam_app,running,reader=load_vdf):
    """Authorize URI only. Dispatch in the macOS GUI login session."""
    data=marker(root,app)
    need(not data or data['steamid']==str(steamid),'Выбери подготовленную игру и тот же аккаунт')
    official_account(home,str(steamid),reader)
    allowed=[Path('/Applications/Steam.app'),home/'Applications/Steam.app']
    steam_app=Path(steam_app);need(steam_app in allowed and steam_app.is_dir() and not steam_app.is_symlink(),'Неверное приложение Steam')
    with (steam_app/'Contents/Info.plist').open('rb') as f:need(plistlib.load(f).get('CFBundleIdentifier')=='com.valvesoftware.steam','Неверный клиент Steam')
    if not data or acfs(home,app,reader):
        registered(root,home,app,steamid,reader)
        return 'steam://run/'+str(app)
    dest=Path(data['folder']);base=steam_base(home)/'steamapps/common'
    need(dest.is_dir() and not dest.is_symlink() and dest.resolve().parent==base.resolve(),'Проверочная копия не найдена')
    branch=data.get('branch','public')
    need(branch=='public',branch_instructions(branch))
    return 'steam://install/'+str(app)

def report(root,home,reader=load_vdf,app=None):
    data=marker(root,app)
    if not data and app is not None:
        sid=read_json(root/'library.json').get('steamid')
        data=registered(root,home,app,sid,reader)
    if not data:return 'Native Bridge не активирован.'
    app=data['app'];out=['AppID '+app,'Ветка: '+data.get('branch','public'),'Старая запись Cloud заблокирована.']
    try:
        registered(root,home,app,data['steamid'],reader)
        out.append('Steam: установка из основной библиотеки, проверена регистрация клиента.' if data.get('external')
                   else 'Steam: зарегистрирована та же копия и тот же набор манифестов.')
    except (Stop,OSError,ValueError) as e:out.append('Steam: '+(str(e) if isinstance(e,Stop) else type(e).__name__))
    p=steam_base(home)/'logs/cloud_log.txt'
    if not p.is_file() or p.is_symlink():return '\n'.join(out+['Cloud: журнал не найден.'])
    with p.open('rb') as f:
        f.seek(max(0,p.stat().st_size-512*1024));lines=f.read(512*1024).decode('utf-8','replace').splitlines()
    # Never export log text: it can contain usernames, paths and signed URLs.
    # Classify only lines explicitly identifying the selected app, not all matches of its digits.
    rows=[line for line in lines if re.search(r'\bApp\s*ID\s*[:=]?\s*'+re.escape(app)+r'\b',line,re.I)]
    starts=[i for i,line in enumerate(rows) if 'starting sync' in line.lower()]
    recent=rows[starts[-1]:] if starts else rows
    if starts:
        first=recent[0].lower()
        out.append('Последняя операция: '+('перед запуском' if 'ac launch' in first else 'после выхода' if 'ac exit' in first else 'другая'))
        if 'sync disabled' in first:out.append('Cloud отключён: проверь глобальную настройку Steam и свойства игры.')
    if any(re.search(r'sync conflict|creating a conflict|marked as conflicting',line,re.I) for line in recent):out.append('Обнаружен конфликт: проверь выбор версии в Steam.')
    if any('but not attempting now' in line.lower() for line in recent):out.append('Steam определил необходимость синхронизации, но не выполнил её.')
    if any('need to download file' in line.lower() for line in recent):out.append('Требуется получение файла; это не подтверждение скачивания.')
    if any('need to upload file' in line.lower() for line in recent):out.append('Требуется отправка файла; это не подтверждение загрузки.')
    out.append('Cloud: последние 512 КиБ журнала, строк для AppID: '+str(len(rows)))
    for key,pattern in [('Ошибки',r'error|fail|conflict'),('Загрузка',r'download|pull'),('Отправка',r'upload|push'),('Синхронизация',r'sync')]:
        out.append(key+': '+str(sum(bool(re.search(pattern,line,re.I)) for line in rows)))
    out.append('Счётчики включают предыдущие сеансы и не подтверждают успешную синхронизацию. Проверяем состояние в Steam и прогресс в игре.')
    return '\n'.join(out)

def release(root,home,stopped,reader=load_vdf,app=None):
    """Leave only when Steam has no registration. Never delete game or save files."""
    data=marker(root,app);need(data is not None,'Native Bridge не активирован')
    need(stopped(),'Полностью закрой Steam и игры перед выходом из пилота')
    need(not acfs(home,data['app'],reader),'Игра зарегистрирована в Steam. Сначала заверши пилот: не удаляем регистрацию или сохранения автоматически.')
    no_pending(root)
    need(stopped(),'Steam снова запущен; выход отменён')
    games=records(root);del games[data['app']]
    if games:publish(root,games)
    else:(root/MARK).unlink()
    return 'Подготовка выбранной игры отменена. Файлы обеих копий и старые журналы Cloud сохранены. Cloud по-прежнему управляет Steam.'


def readiness(home,root,app,reader=load_vdf):
    """Local read-only readiness probe; never constructs or modifies ACF files."""
    need(re.fullmatch(r'[1-9][0-9]{0,9}',str(app)) is not None and int(app)<2**32,'Invalid AppID')
    sid=str(read_json(root/'library.json').get('steamid',''))
    need(re.fullmatch(r'[0-9]{17}',sid) is not None,'Invalid account')
    registered(root,home,str(app),sid,reader)
    return 'READY'

if __name__=='__main__':
    import sys
    if len(sys.argv)==3 and sys.argv[1]=='--ready':
        try:print(readiness(Path.home(),Path.home()/'Library/Application Support/SteamLegacy',sys.argv[2]))
        except (Stop,OSError,ValueError,TypeError,KeyError):print('WAIT')
    else:sys.exit(2)
