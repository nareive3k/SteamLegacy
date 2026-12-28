#!/usr/bin/env python3
"""SteamLegacy local worker. Uses the user's existing PyDepotDownloader environment."""
import os
import sys
import json
import re
import time
import platform
import fcntl
import shutil
import subprocess
import signal
from features import launch_appid
from local import (read_json, inventory, branch_rows, choose_executable, macho, version_string, verify, load_entries, safe_path, prepare_links_for_download, restore_links, link_destination, prepare_script_executables)
from pathlib import Path
from native_launch import launch_options, select as select_launch, LaunchError, compatibility_profile
import smart_compat
import runtime_dependencies
import native_bridge
import single_library
from session_cache import AuthenticationFailure, initialize_authenticated, observe_logon, logon_hint, prepare_wss_ca

ROOT = Path.home() / 'Library/Application Support/SteamLegacy'
def state_path(root, operation_id=None):
    # The legacy CLI may omit the ID. GUI workers have their own status files.
    if operation_id is None:
        return root / 'state.json'
    if not re.fullmatch(r'[0-9a-f]{32}', operation_id):
        raise ValueError('invalid worker state id')
    return root / ('state-' + operation_id + '.json')

STATE = state_path(ROOT, os.environ.get('STEAMLEGACY_STATE_ID'))
LIBRARY = ROOT / 'library.json'
ACCOUNT = ROOT / 'account.config'
GAMES = ROOT / 'Games'
CACHE = None
QR_RESET_DONE = False
PHASE = 'startup'
STARTED = time.monotonic()
_PHASE_LAST = [PHASE, STARTED]
_PHASE_TIMES = {}


def write_json(path, data):
    temp = path.with_suffix('.tmp')
    with open(temp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(temp, path)


def status(message, **kwargs):
    now=time.monotonic()
    stage=PHASE
    if PHASE=='compatibility':
        if message.startswith('Получение манифеста'):stage='manifest'
        elif message.startswith('Предварительная проверка'):stage='binary_analysis'
    if _PHASE_LAST[0]!=stage:
        old,t=_PHASE_LAST;_PHASE_TIMES[old]=_PHASE_TIMES.get(old,0)+now-t;_PHASE_LAST[:]=[stage,now]
    if kwargs.get('done'):
        timings=dict(_PHASE_TIMES);timings[stage]=timings.get(stage,0)+now-_PHASE_LAST[1]
        timing=dict(operation=sys.argv[1] if len(sys.argv)>1 else '',seconds=round(now-STARTED,2),phases={k:round(v,2) for k,v in timings.items()})
        write_json(ROOT/'last-timing.json',timing)
        if timing['operation'] in ('preview','auto_preview','probe','auto','download'):write_json(ROOT/'last-compat-timing.json',timing)
    write_json(STATE, dict(message=message, phase=PHASE, **kwargs))


PLAN_TTL=86400

def check_launch_appid(binary,root,app,managed):
    """Use the same validation and diagnostics for script and Mach-O launches."""
    try:
        launch_appid(binary,root,app,managed)
        return True
    except OSError as e:
        status('steam_appid.txt: ошибка доступа (errno '+str(e.errno)+'). Файл не перезаписан.',done=True,ok=False)
    except ValueError as e:
        messages={
            'bad AppID':'некорректный AppID игры',
            'binary outside installation':'исполняемый файл вне установки',
            'linked AppID file':'символическая ссылка запрещена',
            'not a regular AppID file':'не обычный файл',
            'oversized AppID file':'размер превышает 64 байта',
            'invalid AppID file format':'некорректный формат идентификатора',
            'conflicting AppID file':'AppID не соответствует выбранной игре',
        }
        status('steam_appid.txt: '+messages.get(str(e),'ошибка проверки')+'. Файл не перезаписан.',done=True,ok=False)
    return False


def host_key():
    from compat import host_cpu
    return '|'.join(('501',platform.mac_ver()[0],platform.machine(),','.join(sorted(host_cpu() or []))))

def save_plan(root, plan):
    folder=root/'Plans';folder.mkdir(mode=0o700,exist_ok=True)
    path=folder/(plan['id']+'.json');write_json(path,plan)
    for stale in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[200:]:stale.unlink(missing_ok=True)

def load_plan(root, plan_id, now=None):
    if not re.fullmatch(r'[a-f0-9]{32}',plan_id):raise ValueError('invalid plan id')
    plan=read_json(root/'Plans'/(plan_id+'.json'),{}) or {}
    age=(time.time() if now is None else now)-plan.get('created',0)
    if plan.get('id')!=plan_id or not 0<=age<=PLAN_TTL or plan.get('host')!=host_key() or plan.get('state') not in ('pass','unknown') or not plan.get('pairs'):
        raise ValueError('expired or invalid plan')
    return plan

def owned_stats(response):
    if response is None or int(response.header.eresult)!=1:raise RuntimeError('owned games unavailable')
    rows={}
    for g in response.body.games:
        app=int(g.appid)
        if not 0<app<2**32:continue
        data={}
        for field,key in [('playtime_forever','minutes'),('playtime_2weeks','recent_minutes'),('rtime_last_played','last')]:
            if hasattr(g,field):
                try:
                    if hasattr(g,'HasField') and not g.HasField(field):continue
                except ValueError:pass
                value=int(getattr(g,field));
                if value>=0:data[key]=value
        rows[str(app)]=data
    return rows

def fetch_stats(session,steamid):
    response=session.steam_client.send_um_and_wait('Player.GetOwnedGames#1',{'steamid':int(steamid),'include_appinfo':False,'include_played_free_games':True},timeout=20)
    rows=owned_stats(response)
    write_json(ROOT/'steam-playtime.json',dict(steamid=steamid,checked=time.time(),games=rows))
    return rows

def process_matches(pid, parent, binary):
    try:
        out=subprocess.check_output(['/bin/ps','-p',str(pid),'-o','ppid=','-o','comm='],stderr=subprocess.DEVNULL,timeout=3).decode().strip()
        fields=out.split(None,1)
        return len(fields)==2 and int(fields[0])==parent and Path(fields[1]).resolve()==Path(binary).resolve()
    except (OSError,ValueError,subprocess.SubprocessError):return False

def official_steam_running():
    try:
        out=subprocess.check_output(['/bin/ps','-axo','comm='],timeout=3).decode().splitlines()
        return any(Path(x.strip()).name.lower() in ('steam','steam_osx','steamwebhelper','steamservice') or '/Steam.app/' in x for x in out)
    except (OSError,subprocess.SubprocessError):return True


def chunks(items, size=40):
    for i in range(0, len(items), size):
        yield items[i:i+size]


def as_id(s, limit=2**32):
    if not re.fullmatch(r'[0-9]+', s) or not 0 < int(s) < limit:
        raise ValueError('invalid numeric ID')
    return int(s)


def parse_download(args):
    if len(args) != 4:
        raise ValueError('expected four arguments')
    a, branch, d, m = args
    app = as_id(a)
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', branch) or branch in ('.', '..'):
        raise ValueError('invalid branch')
    depot = as_id(d) if d else None
    manifest = as_id(m, 2**64) if m else None
    if manifest and not depot:
        raise ValueError('legacy branch or manifest requires depot')
    return app, branch, depot, manifest


def extract_apps(packages):
    ids = set()
    for p in packages:
        if isinstance(p, dict):
            values = p.get('appids', {})
            if isinstance(values, dict):
                for v in values.values():
                    try:
                        ids.add(as_id(str(v)))
                    except ValueError:
                        pass
    return sorted(ids)


PLATFORM_ORDER = ('windows', 'macos', 'linux')


def platform_tokens(value):
    if not isinstance(value, str):
        return set()
    aliases = {'win':'windows','win32':'windows','win64':'windows',
               'mac':'macos','osx':'macos','macosx':'macos'}
    return {aliases.get(x, x) for x in re.split(r'[,;\s]+',value.lower().strip())} & set(PLATFORM_ORDER)


def platform_metadata(meta, store=None):
    common = meta.get('common') or {}
    known = platform_tokens(common.get('oslist'))
    if known:
        return known, 'common'
    launch = (meta.get('config') or {}).get('launch') or {}
    known = set()
    for item in launch.values() if isinstance(launch,dict) else ():
        if not isinstance(item,dict) or not item.get('executable'):
            continue
        if str(item.get('type','')).lower() in ('dedicatedserver','server','tool','editor'):
            continue
        known.update(platform_tokens((item.get('config') or {}).get('oslist')))
    if known:
        return known, 'launch'
    if isinstance(store,dict):
        known = {p for p,k in [('windows','windows'),('macos','mac'),('linux','linux')] if store.get(k) is True}
        if known:
            return known, 'store'
    # Explicit, current platform-specific depots are evidence of content only.
    # An unrestricted/shared depot or a branch-only depot does not imply OS support.
    depots = meta.get('depots') or {}
    for key,item in depots.items() if isinstance(depots,dict) else ():
        if not str(key).isdigit() or not isinstance(item,dict):
            continue
        if item.get('depotfromapp') or str(item.get('sharedinstall','0'))=='1' or item.get('dlcappid'):
            continue
        public=(item.get('manifests') or {}).get('public')
        gid=public.get('gid') if isinstance(public,dict) else public
        if not str(gid or '').isdigit() or int(gid)==0:
            continue
        known.update(platform_tokens((item.get('config') or {}).get('oslist')))
    return (known,'depot') if known else (set(),'unknown')


def store_platforms(app):
    # Public Valve store endpoint; no account identifier, token, or cookies sent.
    from urllib.request import Request, urlopen
    url=f'https://store.steampowered.com/api/appdetails?appids={int(app)}&filters=platforms'
    with urlopen(Request(url,headers={'User-Agent':'SteamLegacy/0.3.3'}),timeout=3) as r:
        raw=r.read(65537)
    if len(raw)>65536: return None
    result=json.loads(raw).get(str(app),{})
    if result.get('success') is True:
        p=(result.get('data') or {}).get('platforms')
        if isinstance(p,dict) and any(p.get(k) is True for k in ('windows','mac','linux')):
            return {k:p.get(k) is True for k in ('windows','mac','linux')}
    return None


def byte_count(value):
    if isinstance(value, bool) or not str(value).isdigit():
        return None
    n = int(value)
    return n if 0 <= n < 2**63 else None


def branch_sizes(meta, platforms):
    """Catalog estimates only: not a licensed/pinned download plan."""
    depots = meta.get('depots') or {}
    if not isinstance(depots, dict) or 'macos' not in platforms:
        return {}
    result = {}
    for branch in (depots.get('branches') or {}):
        if not isinstance(branch, str): continue
        disk = transfer = 0
        count = 0; disk_ok = transfer_ok = True
        for d, item in depots.items():
            if not str(d).isdigit() or not isinstance(item, dict): continue
            cfg = item.get('config') or {}
            if cfg.get('oslist') and 'macos' not in platform_tokens(cfg['oslist']): continue
            if str(cfg.get('osarch','')).lower() in ('arm64','aarch64'): continue
            if item.get('dlcappid') or item.get('depotfromapp') or str(item.get('sharedinstall','0'))=='1':
                disk_ok = transfer_ok = False; continue
            mf = (item.get('manifests') or {}).get(branch)
            if not isinstance(mf, dict) or not byte_count(mf.get('gid')):
                disk_ok = transfer_ok = False; continue
            count += 1
            a, b = byte_count(mf.get('size')), byte_count(mf.get('download'))
            if a is None: disk_ok=False
            else: disk += a
            if b is None: transfer_ok=False
            else: transfer += b
        if count and (disk_ok or transfer_ok):
            result[branch] = dict(size=disk if disk_ok else None, download=transfer if transfer_ok else None)
    return result


def library_rows(ids, info, store_info=None):
    rows = []
    for app in ids:
        meta=info.get(app) or {}
        common = meta.get('common') or {}
        typ = str(common.get('type', '')).lower()
        if typ not in ('game', 'application', 'demo', 'mod'):
            continue
        launch=(meta.get('config') or {}).get('launch') or {}
        hints=[]
        for item in launch.values() if isinstance(launch,dict) else []:
            if not isinstance(item,dict):continue
            cfg=item.get('config') or {}; oslist=platform_tokens(cfg.get('oslist'))
            if not cfg.get('oslist') or 'macos' in oslist:
                if item.get('executable'):hints.append(str(item['executable']))
        platforms,source=platform_metadata(meta,(store_info or {}).get(app))
        rows.append(dict(appid=str(app), name=str(common.get('name') or f'App {app}'),
                         os=','.join(p for p in PLATFORM_ORDER if p in platforms) or '?',
                         os_source=source, kind=typ, hints=hints, launch_options=launch_options(meta.get("config")), sizes=branch_sizes(meta,platforms)))
    return sorted(rows, key=lambda x: x['name'].casefold())


def active_packages(licenses):
    # ELicenseFlags: pending, cancelled by user/admin, expired. Exclude default public package.
    return sorted({int(x.package_id) for x in licenses if int(x.package_id)>0 and not int(getattr(x,'flags',0)) & (4|8|16|32)})


def probe_mode(operation):
    """Preview is never an instruction to start a full download."""
    return operation in ('auto','auto_preview'), operation in ('preview','auto_preview'), operation in ('download','auto')

def prepare_launch(app,folder,manual,options,hints):
    global PHASE
    PHASE='launch_check'
    as_id(app);root=Path(folder).resolve()
    if not root.is_dir() or not any(r['folder']==str(root) and r['appid']==app for r in inventory(ROOT,Path.home())):
        status('Папка не зарегистрирована для этой игры.',done=True,ok=False);return
    managed=root.parent==GAMES.resolve();job=read_json(root/'.steamlegacy-job.json',{}) or {}
    if managed and job.get('state')!='Проверена':
        status('Эта загрузка не проверена. Выбери её и нажми «Возобновить / чинить».',done=True,ok=False);return
    from compat import assess,host_cpu,os_number
    host=os_number(platform.mac_ver()[0] or '10.14.6');cpu=host_cpu()
    account=str((read_json(LIBRARY,{}) or {}).get('steamid','local'))
    evidence=smart_compat.evidence_for_launch(root,job,app,account,host_key()) if managed and not manual else None
    profile_args=compatibility_profile(app,job.get('branch','public'),host,managed,manual)
    argv=[];interpreter=None;entry='manual' if manual else 'fallback'
    if options:
        try:chosen=select_launch(root,options,host,cpu,job.get('branch','public'))
        except LaunchError as e:
            if not manual:
                status(str(e)+'. Выбери файл вручную для старой версии.',done=True,ok=False,choose=True);return
            chosen=None
        if chosen:
            candidate=chosen['candidate'];binary=chosen['binary'];cwd=chosen['cwd'];argv=chosen['argv'];interpreter=chosen['interpreter'];entry=chosen['entry'];m=chosen['m']
        else:options=[]
    if not options:
        candidate=Path(manual).resolve() if manual else choose_executable(root,hints)
        if not candidate or not candidate.is_relative_to(root):
            status('Не удалось однозначно найти игру. Выбери файл вручную.',done=True,ok=False,choose=True);return
        binary=candidate
        if candidate.suffix=='.app':
            import plistlib
            with (candidate/'Contents/Info.plist').open('rb') as f:meta=plistlib.load(f)
            binary=safe_path(candidate/'Contents/MacOS',meta['CFBundleExecutable'])
        cwd=binary.parent;m=macho(binary)
    if interpreter:
        # Execute only a manifest-verified original managed script, via a fixed
        # system interpreter, never `sh -c` or a composed command line.
        if not managed:
            status('Запуск скрипта разрешён только для проверенной установки SteamLegacy.',done=True,ok=False);return
        from pydepotdownloader import util
        from pydepotdownloader.content_downloader import manifest_files
        from steam.enums import EDepotFileFlag
        entries=load_entries(root,job.get('pairs',[]),util,manifest_files,EDepotFileFlag)
        rel=binary.relative_to(root).as_posix();match=[e for e in entries if e[0]==rel and len(e)==4]
        if len(match)!=1 or verify(root,match):
            status('Скрипт запуска не совпадает с манифестом.',done=True,ok=False);return
        if not check_launch_appid(binary,root,app,managed):return
        try:repaired=prepare_script_executables(root,entries)
        except (OSError,ValueError) as e:
            status('Runtime: не удалось подготовить права исполнения: '+str(e),done=True,ok=False);return
        status('Штатный скрипт AppInfo проверен; исправлено прав исполнения: '+str(len(repaired))+'.',done=True,ok=True,launch=str(candidate),binary=interpreter,cwd=str(cwd),arguments=[str(binary)]+argv,appid=app,folder=str(root),launch_source='AppInfo script',launch_entry=entry,compat_evidence=evidence,profile_args=profile_args);return
    if not m or not m.get('intel') or m.get('kind')!=2:
        status('Не найден корректный исполняемый Intel Mach-O.',done=True,ok=False);return
    verdict,why=assess(m,host,cpu)
    if verdict=='bad':status('Несовместимо: '+why,done=True,ok=False);return
    approved_links=None
    for lib in binary.parent.glob('*.dylib'):
        if lib.is_symlink() and managed:
            if approved_links is None:
                from pydepotdownloader import util
                from pydepotdownloader.content_downloader import manifest_files
                from steam.enums import EDepotFileFlag
                approved_links={e[0]:e for e in load_entries(root,job.get('pairs',[]),util,manifest_files,EDepotFileFlag)}
            name=lib.relative_to(root).as_posix();link=approved_links.get(name,())
            if len(link)!=5 or os.readlink(lib)!=link[4] or verify(root,[approved_links[link_destination(name,link[4])]]):
                status('Непроверенная ссылка: '+lib.name,done=True,ok=False);return
        info=macho(lib,bits=m.get('bits'))
        verdict_lib,_=assess(info,host,cpu)
        if not info or verdict_lib=='bad':
            status('Подозрительная или несовместимая библиотека: '+lib.name,done=True,ok=False);return
    if managed:binary.chmod(binary.stat().st_mode|0o100)
    if not os.access(binary,os.X_OK):
        status('Нет прав запуска. Внешние файлы не изменяем.',done=True,ok=False);return
    if not check_launch_appid(binary,root,app,managed):return
    executable=str(binary)
    default_m=macho(binary)
    if m.get('bits')==32 and default_m and default_m.get('bits')==64:
        executable='/usr/bin/arch';argv=['-i386',str(binary)]+argv
    def runtime_manifest():
        from pydepotdownloader import util
        from pydepotdownloader.content_downloader import manifest_files
        from steam.enums import EDepotFileFlag
        return load_entries(root,job.get('pairs',[]),util,manifest_files,EDepotFileFlag)
    runtime=runtime_dependencies.plan(root,binary,m,host,cpu,runtime_manifest if managed and not manual and executable==str(binary) else None)
    status('Предварительная проверка пройдена.' if runtime['state']=='not_needed' else 'Runtime: '+runtime['detail'],done=True,ok=True,launch=str(candidate),binary=executable,cwd=str(cwd),arguments=argv,appid=app,folder=str(root),launch_source='AppInfo' if options else entry,launch_entry=entry,compat_evidence=evidence,profile_args=profile_args,runtime=runtime);return


def installed_depot_names(downloader,data,guard,notify):
    """Fetch only the file lists named by a verified Steam ACF, never game chunks.

    Steam's normal installs do not have PyDepotDownloader's manifest cache.
    Retain one complete set in the active Steam session for preview/apply/exit.
    """
    import tempfile
    import gevent
    from pydepotdownloader.content_downloader import CancellationTokenSource, manifest_files
    from pydepotdownloader.cdn_client_pool import CDNClientPool
    from cloud_slot import Stop, need

    session=downloader.steam3
    app=int(data['app'])
    pairs=tuple(sorted((int(d),int(m)) for d,m in data['pairs'].items()))
    branch=data.get('branch','public')  # older, public-only registrations
    identity=(str(data['steamid']),app,branch,pairs)
    guard()
    cached=getattr(session,'_sl_cloud_depots',None)
    if cached and cached[0]==identity:return cached[1]
    need(0<len(pairs)<=128,'Неверный список манифестов установленной игры.')
    original_dir=downloader.config.install_directory
    original_pool=downloader.cdn_pool
    names=set()
    try:
        # get_depot_info creates a staging directory. Isolate that from Steam.
        with tempfile.TemporaryDirectory(prefix='sl-cloud-manifests-') as scratch, gevent.Timeout(90):
            downloader.config.install_directory=scratch
            pool=CDNClientPool(session,app,downloader.config,downloader.account_settings)
            downloader.cdn_pool=pool
            pool.update_server_list()
            cancel=CancellationTokenSource()
            for i,(depot,mid) in enumerate(pairs,1):
                notify('Cloud: проверка списка файлов игры (%d/%d)'%(i,len(pairs)))
                info=downloader.get_depot_info(depot,app,mid,branch)
                need(info and (info.depot_id,info.manifest_id)==(depot,mid),'Нет доступа к манифесту игры.')
                code=session.get_depot_manifest_request_code(depot,info.app_id,mid,info.branch)
                need(code,'Steam не выдал код для проверки установленной версии.')
                def fetch_manifest(server,token):
                    return pool.cdn_client.download_manifest(depot,mid,code,server,info.depot_key,pool.proxy_server,token)
                manifest=downloader.download_from_cdn(cancel,info,'manifest',fetch_manifest,abort_on_404=True)
                need(manifest is not None and not manifest.filenames_encrypted and
                     (int(manifest.depot_id),int(manifest.gid))==(depot,mid),
                     'Полученный манифест отличается от установленного.')
                for entry in manifest_files(manifest):
                    name=entry.file_name.replace('\\','/').rstrip('/')
                    need(name and not name.startswith('/') and not set(name.split('/'))&{'','..','.'}
                         and len(names)<250000,'Не удалось проверить список файлов игры.')
                    names.add(name)
    except (InterruptedError,Stop):raise
    except (Exception,gevent.Timeout):
        raise Stop('Не удалось получить манифесты установленной версии. Повтори проверку Cloud.') from None
    finally:
        downloader.config.install_directory=original_dir
        downloader.cdn_pool=original_pool
    guard()
    need(names,'Steam вернул пустой список файлов игры.')
    session._sl_cloud_depots=(identity,frozenset(names))
    return session._sl_cloud_depots[1]


def cloud_receipt(root,app,folder,since):
    """Use a bound, closed game session, not a save timestamp as play proof."""
    import process_session
    try:
        path=process_session.receipt_path(root,app)
        if path.is_symlink():return None
        observed=read_json(path,{}) or {}
        token=observed.get('token')
        if not isinstance(token,str) or not re.fullmatch(r'[0-9a-f]{48}',token):return None
        observed=process_session.read(root,app,token)
        start,end=observed['created'],observed['ended']
        if not since<=start<=end<=time.time():return None
        if process_session.exit_authorized(root,app,token,folder,confirmed=True):
            return observed
    except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError):pass
    return None



def cloud_play_window(root,app,folder,since):
    observed=cloud_receipt(root,app,folder,since)
    return (observed['created'],observed['ended']) if observed else None


def cloud_cache_baseline(root,app,account,folder,since,window):
    observed=cloud_receipt(root,app,folder,since)
    if not observed or (observed['created'],observed['ended'])!=window:return None
    data=observed.get('save_snapshot')
    if not isinstance(data,dict):return None
    if any(data.get(k)!=v for k,v in dict(app=str(app),account=str(account),folder=str(folder),pulled_at=since).items()):
        return None
    return data


def cloud_played(root,app,folder,since):
    return cloud_play_window(root,app,folder,since) is not None


def main():
    global PHASE, QR_RESET_DONE
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    ROOT.chmod(0o700)
    os.chdir(ROOT)
    operation = sys.argv[1] if len(sys.argv) > 1 else ''
    if native_bridge.blocked(ROOT,operation) or operation in ('backup_saves','import'):
        status('Native Bridge: штатный Steam владеет сессией; старый механизм Cloud и прямой запуск отключены.',done=True,ok=False);return
    if operation in ('native_delete_prepare','native_delete_finish'):
        import game_removal
        try:
            native_bridge.need(len(sys.argv)==4,'Неверный запрос удаления.')
            app=str(as_id(sys.argv[2]));home=Path.home()
            sid=str((read_json(LIBRARY,{}) or {}).get('steamid',''))
            native_bridge.need(bool(re.fullmatch(r'[0-9]{17}',sid)),'Сначала войди в Steam.')
            if operation=='native_delete_prepare':
                request=game_removal.prepare(ROOT,home,app,sid,sys.argv[3])
                status('Удаление подготовлено.',done=True,ok=True,native_app=app,removal=request)
            else:
                message=game_removal.finish(ROOT,home,app,sid,sys.argv[3])
                status(message,done=True,ok=True,native_app=app)
        except (native_bridge.Stop,OSError,ValueError,TypeError,subprocess.SubprocessError) as e:
            status(str(e) if isinstance(e,native_bridge.Stop) else 'Не удалось безопасно завершить удаление. Оставшиеся файлы сохранены.',done=True,ok=False)
        except Exception:
            status('Не удалось безопасно завершить удаление. Проверь игру в Steam.',done=True,ok=False)
        return
    if operation=='native_release':
        try:status(native_bridge.release(ROOT,Path.home(),lambda:not official_steam_running(),app=sys.argv[2] if len(sys.argv)>2 else None),done=True,ok=True)
        except (native_bridge.Stop,OSError,ValueError) as e:status('Native Bridge: '+(str(e) if isinstance(e,native_bridge.Stop) else type(e).__name__),done=True,ok=False)
        return
    if operation=='native_report':
        try:status(native_bridge.report(ROOT,Path.home(),app=sys.argv[2] if len(sys.argv)>2 else None),done=True,ok=True)
        except (native_bridge.Stop,OSError,ValueError) as e:status('Native Bridge: '+(str(e) if isinstance(e,native_bridge.Stop) else type(e).__name__),done=True,ok=False)
        return
    if operation=='native_launch':
        try:
            intent=sys.argv[4] if len(sys.argv)==5 else ''
            uri=native_bridge.launch(ROOT,Path.home(),sys.argv[2],str((read_json(LIBRARY,{}) or {}).get('steamid')),sys.argv[3],official_steam_running)
            extra={'native_intent':intent}
            if intent=='preflight' and uri.startswith('steam://run/'):
                # Manual Play: optional local-only snapshot, no Cloud network calls.
                import process_session
                registered=native_bridge.registered(ROOT,Path.home(),sys.argv[2],str((read_json(LIBRARY,{}) or {}).get('steamid')))
                before=None
                try:
                    from manual_cloud_paths import capture_cache
                    before=capture_cache(ROOT,Path.home(),sys.argv[2],registered['steamid'],registered['folder'])
                except Exception:
                    # An optional local baseline cannot prevent ordinary Play.
                    pass
                try:
                    extra['cloud_cursor']=process_session.arm(ROOT,sys.argv[2],registered['folder'],save_snapshot=before)
                except (OSError,ValueError,subprocess.SubprocessError):
                    # An optional watcher cannot prevent ordinary Play.
                    extra['cloud_watch_unavailable']=True
            status('Проверки Native Bridge пройдены; передаём запрос из интерфейса.',done=True,ok=True,native_uri=uri,native_app=sys.argv[2],native_steam=sys.argv[3],**extra)
        except (native_bridge.Stop,OSError,ValueError,subprocess.SubprocessError) as e:
            extra={}
            if isinstance(e,native_bridge.Stop):
                try:
                    row=native_bridge.marker(ROOT,sys.argv[2])
                    if row and row.get('branch','public')!='public' and str(e)==native_bridge.branch_instructions(row['branch']):
                        extra['native_setup_branch']=row['branch'];extra['native_app']=str(sys.argv[2])
                except (native_bridge.Stop,OSError,ValueError):pass
            status('Native Bridge: '+(str(e) if isinstance(e,native_bridge.Stop) else type(e).__name__),done=True,ok=False,**extra)
        return
    if CACHE is not None and operation in ('login','logout','keychain_enable'):
        CACHE.clear()
    if operation == 'play_session':
        status('Экспериментальные сессии отключены. Используй оригинальный Steam.',done=True,ok=False);return
    if operation == 'import':
        app=str(as_id(sys.argv[2]));folder=Path(sys.argv[3]).resolve()
        if not folder.is_dir() or folder==Path.home() or folder==Path('/'):raise ValueError('invalid folder')
        imports=read_json(ROOT/'imports.json',[]) or []
        imports=[x for x in imports if not (x['appid']==app and x['folder']==str(folder))]
        imports.append(dict(appid=app,folder=str(folder),label=folder.name+' • импорт',kind='external',state='Внешняя'))
        write_json(ROOT/'imports.json',imports)
        status('Папка зарегистрирована без копирования.',done=True,ok=True);return
    if operation == 'scan':
        write_json(ROOT/'inventory.json',dict(games=inventory(ROOT,Path.home())))
        status('Локальные установки найдены.',done=True,ok=True,official_account=native_bridge.account_state(Path.home(),(read_json(LIBRARY,{}) or {}).get('steamid'))); return
    if operation == 'keychain_enable':
        from credentials import enable
        enable(ROOT,ACCOUNT)
        status('Сессия перенесена в Keychain. Локальный account.config удалён.',done=True,ok=True);return
    if operation == 'logout':
        from credentials import logout
        logout(ROOT,ACCOUNT);LIBRARY.unlink(missing_ok=True)
        status('Локальная сессия удалена. Для отзыва токена используй Steam Guard.',done=True,ok=True);return
    if operation == 'prepare_launch':
        PHASE='launch_check'
        app,folder,manual=sys.argv[2:];as_id(app)
        library=read_json(LIBRARY,{}) or {};root=Path(folder).resolve()
        if not any(r['folder']==str(root) and r['appid']==app for r in inventory(ROOT,Path.home())):
            status('Папка не зарегистрирована для этой игры.',done=True,ok=False);return
        row=next((x for x in library.get('games',[]) if x['appid']==app),{})
        job=read_json(root/'.steamlegacy-job.json',{}) or {};cached=read_json(ROOT/f'launch-{app}.json',{}) or {}
        if 'launch_options' in job and job.get('steamid')==library.get('steamid'):
            options=job['launch_options']
        elif 'launch_options' in row:
            options=row['launch_options']
        elif library.get('steamid') and cached.get('steamid')==library.get('steamid') and 'options' in cached:
            options=cached['options']
        else:options=None
        if options is not None:
            prepare_launch(app,folder,manual,options,row.get('hints',[]));return
        # Old libraries had only executable hints; fetch missing AppInfo once.
    PHASE = 'dependencies' 
    status('Проверка сетевого ядра…')
    # Import first: package initializes gevent socket support.
    from pydepotdownloader import steam3_session
    from pydepotdownloader.account_settings_store import AccountSettingsStore
    from pydepotdownloader.content_downloader import ContentDownloader, INVALID_MANIFEST_ID
    from pydepotdownloader.download_config import DownloadConfig
    import gevent
    if operation == 'check':
        from pydepotdownloader import ansi, util
        from pydepotdownloader.content_downloader import manifest_files
        assert callable(ansi.progress) and callable(util.load_manifest_from_file) and callable(manifest_files)
        assert hasattr(DownloadConfig(), 'verify_all') and callable(ContentDownloader.download_steam3)
        status('Сетевое ядро и интерфейсы проверки доступны.', done=True, ok=True)
        return
    if operation not in ('login', 'refresh', 'download','versions','repair','resume','probe','auto','preview','auto_preview','download_approved','achievements','playtime','prepare_launch','native_stage','sync_cloud'):
        raise ValueError('unknown operation')
    spec = parse_download(sys.argv[2:]) if operation in ('download','probe','auto','preview','auto_preview') else None
    approved=None
    if operation=='download_approved':
        approved=load_plan(ROOT,sys.argv[2])
        spec=tuple(approved['spec'])
    if operation in ('repair','resume'):
        target=Path(sys.argv[2]).resolve()
        if target.parent not in (GAMES.resolve(),(native_bridge.steam_base(Path.home())/'steamapps/common').resolve()) or not target.is_dir():raise ValueError('not managed')
        if target.parent==GAMES.resolve():raise native_bridge.Stop('Для старой папки выбери проверенную копию или скачай заново после её удаления пользователем')
        job=read_json(target/'.steamlegacy-job.json',{}) or {}
        if not job:
            match=re.fullmatch(r'(\d+)-([A-Za-z0-9_.-]+)-(auto|\d+)-(current|\d+)-\d+',target.name)
            if not match:raise ValueError('unknown download')
            a,b,d,m=match.groups();spec=parse_download([a,b,'' if d=='auto' else d,'' if m=='current' else m]);job=dict(app=spec[0],branch=spec[1],depot=spec[2],manifest=spec[3])
            if spec[2] and spec[3]:job['pairs']=[[spec[2],spec[3]]]
            else:
                from pydepotdownloader.depot_config_store import DepotConfigStore
                store0=DepotConfigStore.load_from_file(str(target/'.DepotDownloader/depot.config'))
                pairs=[[int(d),int(m)] for d,m in store0.installed_manifest_ids.items() if 0<int(m)<INVALID_MANIFEST_ID]
                if not pairs or len(pairs)!=len(store0.installed_manifest_ids):raise ValueError('cannot pin old depots')
                if len(pairs)>1:raise ValueError('old multi-depot order unknown; start a new download')
                job['pairs']=pairs
        if not job.get('pairs'):raise ValueError('missing pinned manifest; cannot resume safely')
        spec=(int(job['app']),job['branch'],job.get('depot'),job.get('manifest'))
    # Never print QR URLs, tokens or upstream exception strings into diagnostics.
    qr_displayed = False
    def show_qr(url):
        nonlocal qr_displayed
        status('Открой Steam Guard на iPhone и отсканируй QR.', qr=str(url))
        qr_displayed = True
    if operation=='sync_cloud':
        from cloud_slot import Stop as CloudStop
        def no_qr(*args,**kwargs):raise CloudStop('QR-сессия истекла. Войди через главное окно.')
        steam3_session.display_qr_code=no_qr
    else:steam3_session.display_qr_code = show_qr
    from credentials import load
    from pydepotdownloader import protobuf_net
    store = load(ROOT,ACCOUNT,AccountSettingsStore,protobuf_net)
    accounts = list(store.login_tokens)
    bound = native_bridge.bound_account(ROOT) if operation in ('login','refresh') else None
    renewal = None
    if operation == 'login':
        if bound or accounts or LIBRARY.exists():
            # Protect any existing session/library while trying a new QR login.
            # PyDepotDownloader may receive credentials before CM logon succeeds.
            renewal = store
            store = AccountSettingsStore()
            store.save = lambda: None
        else:
            store.login_tokens.clear()
            store.guard_data.clear()
            store.save()
            QR_RESET_DONE=True
            LIBRARY.unlink(missing_ok=True)
        username = None
    else:
        if len(accounts) != 1:
            status('Сначала войди по QR.', done=True, ok=False)
            return
        username = accounts[0]
    # One transport for new and cached worker sessions; no raw TCP fallback.
    config = DownloadConfig(use_qr_code=(username is None), remember_password=True,
                            max_downloads=8, verify_all=True, use_websocket=True)
    prepare_wss_ca()
    downloader = ContentDownloader(config, store)
    PHASE = 'authentication'
    status('Соединение с Valve по WebSocket/TLS…')
    try:
        with observe_logon(steam3_session, store, operation in ('login','refresh')) as logon:
            if CACHE is not None and renewal is None:
                identity = (username, store.login_tokens.get(username))
                reused = CACHE.acquire(downloader, username, identity, gevent.Timeout, gevent.sleep)
                if username is None and len(store.login_tokens)==1:
                    name=next(iter(store.login_tokens)); CACHE.identity=(name,store.login_tokens[name])
                with (ROOT/'session-engine.log').open('a', encoding='utf-8') as log:
                    log.write(time.strftime('%Y-%m-%d %H:%M:%S')+' '+operation+' '+('REUSED' if reused else 'NEW')+'\n')
                status('Valve: активная сессия переиспользована' if reused else 'Valve: новая сессия установлена')
            else:
                initialize_authenticated(downloader, username, gevent.Timeout)
        session = downloader.steam3
        if session.licenses is None:
            raise AuthenticationFailure('no_license_list')
        steamid = str(session.steam_id.as_64)
        if bound:
            native_bridge.need(steamid==bound==native_bridge.bound_account(ROOT),
                               'Игры привязаны к другому аккаунту. Повтори QR-вход с аккаунтом установленной библиотеки.')
        if renewal is not None:
            native_bridge.need(len(store.login_tokens)==1 and all(store.login_tokens.values()),
                               'Steam не подтвердил новую сессию. Повтори QR-вход.')
            renewal.login_tokens.clear()
            renewal.login_tokens.update(store.login_tokens)
            renewal.guard_data.clear()
            renewal.guard_data.update(store.guard_data)
            renewal.save()
            saved=load(ROOT,ACCOUNT,AccountSettingsStore,protobuf_net)
            native_bridge.need(saved.login_tokens==store.login_tokens,'Не удалось сохранить сессию SteamLegacy. Повтори QR-вход.')
            QR_RESET_DONE=True
            # Only discard a previous account's view after the replacement
            # credentials have been verified and successfully persisted.
            existing = (read_json(LIBRARY,{}) or {}).get('steamid')
            if existing and str(existing)!=steamid:
                LIBRARY.unlink(missing_ok=True)
        if operation=='sync_cloud':
            import manual_cloud_sync, unified_cloud, requests, cloud_slot, process_session
            PHASE='manual_cloud';app=as_id(sys.argv[2]);home=Path.home()
            try:
                argument=sys.argv[3] if len(sys.argv)==4 else ''
                cloud_slot.need(len(sys.argv)==3 or (len(sys.argv)==4 and re.fullmatch(r'(?:replace:)?[0-9a-f]{64}',argument)),
                                'Неверный запрос Cloud')
                replacement=argument[8:] if argument.startswith('replace:') else None
                confirmation=(argument or None) if replacement is None else None
                data=native_bridge.registered(ROOT,home,app,steamid)
                folder=Path(data['folder'])
                def guard():
                    native_bridge.need(official_steam_running(),'Запусти Steam и оставь его открытым до завершения синхронизации.')
                    native_bridge.need(steamid==str((read_json(LIBRARY,{}) or {}).get('steamid')),'Аккаунт изменился.')
                    native_bridge.need(native_bridge.registered(ROOT,home,app,steamid)==data,'Steam изменил установку игры.')
                    unified_cloud.native_disabled(home,app,steamid,live=True)
                    native_bridge.need(not process_session.snapshot(folder),'Игра ещё работает. Закрой её перед Cloud.')
                guard()
                from cloud_netdiag import failure_reason
                try:session.request_app_info(app,force=True)
                except InterruptedError:raise
                except (Exception,gevent.Timeout) as e:
                    raise cloud_slot.Stop('Cloud: Valve AppInfo — '+failure_reason(e)+'.') from None
                if isinstance(session.app_info,dict):
                    metadata=session.app_info.get(app)
                    cloud_slot.need(isinstance(metadata,dict) and metadata and not metadata.get('_missing_token'),
                                    'Нет полных данных об игре от Valve. Повтори вход и проверку.')
                try:access=downloader.account_has_access(app,app)
                except InterruptedError:raise
                except (Exception,gevent.Timeout) as e:
                    raise cloud_slot.Stop('Cloud: Valve список лицензий — '+failure_reason(e)+'.') from None
                if not access:raise native_bridge.Stop('Нет лицензии.')
                ufs=downloader.get_steam3_app_section(app,'ufs')
                if ufs is None:ufs={}
                cloud_slot.need(isinstance(ufs,dict),'Неверные данные Steam Cloud для игры.')
                shipped=unified_cloud.EXTERNAL_DEPOTS
                if not data.get('external'):
                    from pydepotdownloader import util
                    from pydepotdownloader.content_downloader import manifest_files
                    from steam.enums import EDepotFileFlag
                    try:
                        shipped={e[0] for e in load_entries(folder,data['pairs'].items(),util,manifest_files,EDepotFileFlag)}
                    except (OSError,ValueError):
                        status('Cloud: локальные манифесты недоступны. Проверяем внешние папки.')
                if shipped==unified_cloud.EXTERNAL_DEPOTS:
                    active,errors=unified_cloud.rule_rows(unified_cloud.normalize_auto_ufs(ufs,steamid))
                    if not errors and any(r['local_root']=='GameInstall' for r in active):
                        shipped=installed_depot_names(downloader,data,guard,status)
                with gevent.Timeout(900),requests.Session() as http:
                    from cloud_proxy import CloudHTTPS
                    cloud_http=CloudHTTPS(http,status)
                    result=manual_cloud_sync.sync(ROOT,home,app,steamid,folder,ufs,session.steam_client,cloud_http,guard,status,
                                                  shipped=shipped,played=lambda since: cloud_played(ROOT,app,folder,since),
                                                  manifest_loader=lambda: installed_depot_names(downloader,data,guard,status),
                                                  play_window=lambda since: cloud_play_window(ROOT,app,folder,since),
                                                  cache_confirmation=confirmation,replace_confirmation=replacement,
                                                  cache_baseline=lambda since,window: cloud_cache_baseline(ROOT,app,steamid,folder,since,window))
                if result['phase']=='review':
                    status('Cloud: найден слот в кэше, требуется подтверждение.',done=True,ok=True,
                           native_app=str(app),cloud_phase='review',cloud_review=result['review'])
                    return
                messages={
                    'pull': ('Cloud: получено {download}, уже на диске {equal}. Проверь прогресс в игре.'
                             if result['download'] else ('Cloud: облачная копия совпадает. Можно играть.'
                             if result['equal'] else 'Cloud: облачных сохранений для macOS не найдено. Можно играть.')),
                    'partial_pull': 'Cloud: скачано отсутствующих: {download}. Разные версии: {conflicts}. Ничего не заменено и не отправлено.',
                    'replace': 'Cloud: облачный файл заменён локальным и проверен скачиванием.',
                    'replace_batch': 'Cloud: отправлено и проверено {upload} (выбраны файлы Mac).',
                    'push': ('Cloud: отправлено и проверено {upload}.' if result['upload'] else
                             'Cloud: новых изменений для отправки нет.'),
                    'verify': 'Cloud: предыдущая отправка подтверждена скачиванием. Повторной записи не было.',
                    'verify_partial': 'Cloud: предыдущий файл подтверждён скачиванием. Другие облачные записи изменились; повторной записи не было.',
                }
                message=messages[result['phase']].format(**result)
                if result.get('first_send'):
                    message='Cloud: впервые отправлено и проверено файлов: {upload}.'.format(**result)
                elif result.get('awaiting_first_play'):
                    message='Cloud: локальные сохранения найдены. Для первой отправки запусти игру через «Играть», выйди и нажми Cloud.'
                if result.get('restored'):
                    message='Cloud: получено файлов: {download}. Пропавшие восстановлены, существующие не заменены.'.format(**result)
                if result.get('storage_mode')=='steamlegacy':
                    message=message.replace('Cloud:','Cloud (формат SteamLegacy):',1)
                status(message,done=True,ok=True,native_app=str(app),cloud_phase=result['phase'],
                       cloud_conflict_paths=result.get('conflict_paths'), cloud_replace_reviews=result.get('replace_reviews'))
            except manual_cloud_sync.OccupiedSaves as e:
                status(str(e),done=True,ok=False,native_app=str(app),cloud_conflict_paths=e.paths,cloud_replace_reviews=e.reviews,
                       cloud_replace_batch=e.batch,cloud_account=steamid)
            except (cloud_slot.Stop,native_bridge.Stop,OSError,ValueError) as e:
                detail=str(e) if isinstance(e,(cloud_slot.Stop,native_bridge.Stop)) else {
                    PermissionError:'Нет доступа к папке сохранений. Проверь права доступа.',
                    FileNotFoundError:'Файл или папка изменились. Повтори проверку.',
                    ValueError:'Не удалось проверить формат данных, путь или состояние игры.'
                }.get(type(e),type(e).__name__)
                status(detail if detail.startswith('Cloud:') else 'Cloud: '+detail,done=True,ok=False,native_app=str(app))
            except (Exception,gevent.Timeout) as e:
                status('Cloud: '+type(e).__name__+'; завершение не подтверждено.',done=True,ok=False,native_app=str(app))
            return
        if operation=='native_stage':
            PHASE='native_stage'
            try:
                app=as_id(sys.argv[2]);folder=Path(sys.argv[3]).resolve()
                if steamid!=str((read_json(LIBRARY,{}) or {}).get('steamid')):raise native_bridge.Stop('Аккаунт изменился')
                session.request_app_info(app)
                if not downloader.account_has_access(app,app):raise native_bridge.Stop('Нет лицензии')
                job=read_json(folder/'.steamlegacy-job.json',{}) or {}
                config_meta=downloader.get_steam3_app_section(app,'config') or {}
                branch=native_bridge.verify_branch(job,downloader.get_steam3_app_section(app,'depots') or {},lambda depot,branch:downloader.get_steam3_depot_manifest(depot,app,branch))
                from pydepotdownloader import util
                from pydepotdownloader.content_downloader import manifest_files
                from steam.enums import EDepotFileFlag
                entries=load_entries(folder,job.get('pairs',[]),util,manifest_files,EDepotFileFlag)
                if folder==single_library.destination(Path.home(),config_meta):
                    single_library.check_target(ROOT,Path.home(),app,steamid,folder,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
                    native_bridge.need(not verify(folder,entries),'Файлы не совпадают с манифестом')
                    result=single_library.finish(ROOT,Path.home(),app,steamid,folder,job,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
                else:
                    result=single_library.move(ROOT,Path.home(),app,steamid,folder,job,config_meta,entries,lambda:single_library.write_slot_idle(Path.home(),app,config_meta),notify=status)
                status('Файлы проверены в штатной библиотеке. Steam выполнит регистрацию.' if branch=='public' else native_bridge.branch_instructions(branch),done=True,ok=True,native_bridge=result,native_app=str(app),native_branch=branch)
            except (native_bridge.Stop,OSError,ValueError) as e:status('Native Bridge: '+(str(e) if isinstance(e,native_bridge.Stop) else type(e).__name__),done=True,ok=False)
            return
        if operation=='prepare_launch':
            app,folder,manual=sys.argv[2:];appnum=as_id(app)
            session.request_app_info(appnum)
            if not downloader.account_has_access(appnum,appnum):raise PermissionError('no license')
            config_meta=downloader.get_steam3_app_section(appnum,'config')
            if not isinstance(config_meta,dict):
                status('AppInfo недоступна. Повтори запуск после подключения.',done=True,ok=False);return
            options=launch_options(config_meta)
            write_json(ROOT/f'launch-{app}.json',dict(steamid=steamid,options=options))
            prepare_launch(app,folder,manual,options,[]);return
        if operation=='playtime':
            PHASE='playtime';rows=fetch_stats(session,steamid)
            status(f'Игровое время Steam обновлено ({len(rows)} игр).',done=True,ok=True)
        elif operation in ('login', 'refresh'):
            PHASE = 'licenses'
            packages = active_packages(session.licenses)
            for batch in chunks(packages):
                status(f'Получение лицензий ({len(session.package_info)}/{len(packages)})…')
                session.request_package_info(batch)
            missing = sum(not session.package_info.get(p) for p in packages)
            ids = extract_apps([session.package_info.get(p) for p in packages])
            # Recover intentionally played F2P apps from the account service, not the universal package.
            owned_ok=False
            try:
                response=session.steam_client.send_um_and_wait('Player.GetOwnedGames#1',{'steamid':int(steamid),'include_appinfo':False,'include_played_free_games':True},timeout=12)
                if response is not None and int(response.header.eresult)==1:
                    stats=owned_stats(response);ids=sorted(set(ids)|{int(a) for a in stats});owned_ok=True
                    write_json(ROOT/'steam-playtime.json',dict(steamid=steamid,checked=time.time(),games=stats))
            except Exception:pass
            if packages and not ids:
                raise RuntimeError('no app IDs returned')
            PHASE = 'library'
            info = {}
            for batch in chunks(ids):
                status(f'Получение каталога ({len(info)}/{len(ids)})…')
                result = session.steam_client.get_product_info(apps=[{'appid': a} for a in batch], timeout=25) or {}
                info.update(result.get('apps', {}))
            # Only incomplete PICS records need an extra public store query.
            store_info={}; old=read_json(LIBRARY,{}) or {}; now=time.time()
            if old.get('steamid')==steamid:
                for r in old.get('games',[]):
                    if r.get('os_source')=='store' and now-7*86400 < r.get('os_checked',0) <= now:
                        p=platform_tokens(r.get('os')); store_info[int(r['appid'])]={k:v in p for k,v in [('windows','windows'),('mac','macos'),('linux','linux')]}
            candidates=[int(r['appid']) for r in library_rows(ids,info) if r['os_source'] in ('unknown','depot') and int(r['appid']) not in store_info]
            checked=set(); deadline=time.monotonic()+18
            for app in candidates[:12]:
                if time.monotonic()>=deadline:break
                status(f'Уточнение ОС ({len(checked)+1}/{min(12,len(candidates))})…')
                checked.add(app)
                try:
                    with gevent.Timeout(min(3,max(.1,deadline-time.monotonic()))):
                        p=store_platforms(app)
                    if p:store_info[app]=p
                except (Exception,gevent.Timeout):
                    continue
            rows=library_rows(ids,info,store_info)
            previous={r['appid']:r for r in old.get('games',[])} if old.get('steamid')==steamid else {}
            for r in rows:
                if r['os_source']=='store':r['os_checked']=now if int(r['appid']) in checked else previous.get(r['appid'],{}).get('os_checked',now)
            unknown=sum(r['os_source']=='unknown' for r in rows); inferred=sum(r['os_source']=='depot' for r in rows)
            write_json(LIBRARY, dict(steamid=steamid, games=rows, missing_packages=missing, filtered=True, owned_service=owned_ok, platform_schema=2, size_schema=1))
            status(f'Библиотека: {len(rows)}. ОС неизвестна: {unknown}; по депотам: {inferred}. Пропущено пакетов: {missing}.'+('' if owned_ok else ' Список сыгранных F2P недоступен.'), done=True, ok=True, official_account=native_bridge.account_state(Path.home(),steamid))
        elif operation=='achievements':
            PHASE='achievements';app=as_id(sys.argv[2]);session.request_app_info(app)
            if not downloader.account_has_access(app,app):raise PermissionError('no license')
            try:
                resp=session.steam_client.send_um_and_wait('Player.GetAchievementsProgress#1',{'steamid':int(steamid),'language':'russian','appids':[app]},timeout=20)
                if resp is None or int(resp.header.eresult)!=1:raise RuntimeError('no data')
                data=next((x for x in resp.body.achievement_progress if int(x.appid)==app),None)
                if data is None:raise RuntimeError('no data')
                unlocked,total=int(data.unlocked),int(data.total)
                if not 0<=unlocked<=total:raise ValueError('invalid count')
                write_json(ROOT/f'achievements-{app}.json',dict(steamid=steamid,appid=str(app),unlocked=unlocked,total=total,checked=time.time()))
                status(f'Steam: получено {unlocked} из {total} достижений. Это данные аккаунта, не локальная статистика.',done=True,ok=True)
            except Exception:status('Сервис достижений недоступен в текущем сетевом ядре. Открой достижения в браузере.',done=True,ok=False)
        elif operation=='versions':
            app=as_id(sys.argv[2]); session.request_app_info(app)
            depots=downloader.get_steam3_app_section(app,'depots') or {}
            rows=branch_rows(depots)
            write_json(ROOT/'versions.json',dict(appid=str(app),rows=rows,sizes=branch_sizes({'depots':depots},{'macos'})))
            status(f'Доступные ветки / депоты: {len(rows)}. История старых манифестов не включена.',done=True,ok=True)
        elif operation in ('probe','auto','download','preview','auto_preview'):
            from compat import Budget, inspect, os_number
            import uuid
            app,branch,depot,manifest=spec; session.request_app_info(app)
            if not downloader.account_has_access(app,app):raise PermissionError('no license')
            PHASE='compatibility';budget=Budget(); candidates=[]; cache=read_json(ROOT/'compat-cache.json',{}) or {}
            auto_mode,preview_only,download_intent=probe_mode(operation)
            depots_meta=downloader.get_steam3_app_section(app,'depots') or {}
            rows=branch_rows(depots_meta)
            write_json(ROOT/'versions.json',dict(appid=str(app),rows=rows,sizes=branch_sizes({'depots':depots_meta},{'macos'})))
            obs=smart_compat.observations(ROOT,app,steamid,host_key())
            if auto_mode:
                names=smart_compat.ordered_branches(rows,obs,os_number(platform.mac_ver()[0] or '10.14.6'))
                candidates=[(b,[],False) for b in names]
            else:
                pairs=[]
                if depot:
                    mid=manifest or downloader.get_steam3_depot_manifest(depot,app,branch)
                    if not mid or mid==INVALID_MANIFEST_ID:raise ValueError('manifest unavailable')
                    pairs=[(depot,mid)]
                candidates=[(branch,pairs,bool(manifest))]
            results=[]
            for b,pairs,explicit in candidates:
                result=inspect(downloader,app,b,pairs,budget,status,explicit,cache)
                result=smart_compat.annotate(result,obs)
                if result.get('runtime_state') not in ('session_ok','abi_failure'):
                    warnings=smart_compat.local_abi(ROOT,app,steamid,result,budget.deadline)
                    if warnings:result=smart_compat.annotate(result,[],warnings)
                results.append(result)
                if smart_compat.enough(result) or time.monotonic()>budget.deadline or budget.used>=budget.limit:break
            write_json(ROOT/'compat-cache.json',dict(list(cache.items())[-500:]))
            best=smart_compat.best_result(results)
            best=dict(best);best.update(id=uuid.uuid4().hex,created=time.time(),host=host_key(),spec=[app,best['branch'],depot if not auto_mode else None,manifest if not auto_mode else None],steamid=steamid)
            write_json(ROOT/f'compatibility-{app}.json',dict(appid=str(app),steamid=steamid,checked=time.time(),rows=results))
            if best['pairs'] and 'Недостаточно места' not in best['reason']:
                save_plan(ROOT,best)
            msg=f"{best['branch']} · macOS {best['minos']} · {best['reason']} · анализ {budget.used/1048576:.1f} МиБ"
            status(msg,done=True,ok=best['state']!='bad',probe=best,auto=auto_mode,preview=preview_only,download_intent=download_intent)
        else:
            PHASE = 'download_prepare' 
            app, branch, depot, manifest = spec
            session.request_app_info(app)
            if not downloader.account_has_access(app, app):
                raise PermissionError('no license')
            if depot and not approved:
                if not downloader.account_has_access(app, depot):
                    raise PermissionError('no depot license')
                # Resolve an exact legacy manifest, never silently fall back to public.
                if not manifest:
                    manifest = downloader.get_steam3_depot_manifest(depot, app, branch)
                    if not manifest or manifest == INVALID_MANIFEST_ID:
                        raise RuntimeError('branch manifest unavailable')
                depots = [(depot, manifest)]
            else:
                depots = []
            from pydepotdownloader import util, ansi
            from pydepotdownloader.content_downloader import manifest_files
            from steam.enums import EDepotFileFlag
            if approved:
                if approved['steamid']!=steamid:raise PermissionError('account changed')
                depots=[tuple(map(int,x)) for x in approved['pairs']]
            if operation=='download_approved':
                job=dict(app=app,branch=branch,depot=depot,manifest=manifest,pairs=approved['pairs'],size=approved.get('size',0),download_estimate=approved.get('download'),steamid=steamid)
                config_meta=downloader.get_steam3_app_section(app,'config') or {}
                native_bridge.verify_branch(job,downloader.get_steam3_app_section(app,'depots') or {},lambda d,b:downloader.get_steam3_depot_manifest(d,app,b))
                required_bytes=int(approved['size']) if approved.get('size_known') else 0
                target=single_library.begin(ROOT,Path.home(),app,steamid,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta),required_bytes=required_bytes)
                job['state']='Не завершена';write_json(target/'.steamlegacy-job.json',job)
            elif job.get('pairs'):
                if job.get('steamid') and job['steamid']!=steamid:raise PermissionError('account changed')
                depots=[tuple(map(int,x)) for x in job['pairs']]
            config_meta=downloader.get_steam3_app_section(app,'config') or {}
            def check_slot():
                single_library.check_target(ROOT,Path.home(),app,steamid,target,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
            native_bridge.verify_branch(job,downloader.get_steam3_app_section(app,'depots') or {},lambda d,b:downloader.get_steam3_depot_manifest(d,app,b))
            single_library.check_target(ROOT,Path.home(),app,steamid,target,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
            if 'launch_options' not in job:
                launch_meta=downloader.get_steam3_app_section(app,'config')
                if isinstance(launch_meta,dict):job['launch_options']=launch_options(launch_meta)
            def mark(state):
                job['state']=state;write_json(target/'.steamlegacy-job.json',job)
            # Existing aliases are accepted only from locally cached pinned manifests.
            existing_entries=[]
            if any(p.is_symlink() for base,dirs,files in os.walk(target,followlinks=False) for p in (Path(base)/name for name in dirs+files)):
                existing_entries=load_entries(target,job.get('pairs',[]),util,manifest_files,EDepotFileFlag)
            prepare_links_for_download(target,existing_entries,validate_only=True)
            mark('Не завершена')
            prepare_links_for_download(target,existing_entries)
            config.install_directory=str(target)
            status('Подготовка существующей папки / проверка блоков…',folder=str(target),progress=job.get('progress',0))
            original=downloader.download_steam3
            # Recheck at chunk dispatch, progress and phase boundaries. This is observation,
            # not a cross-client transaction; never install this AppID in Steam concurrently.
            last_slot_check=[0.0]
            def check_slot_throttled():
                now=time.monotonic()
                if now-last_slot_check[0]>=0.5:
                    check_slot();last_slot_check[0]=now
            original_chunk=downloader.download_steam3_depot_file_chunk
            def guarded_chunk(*args,**kwargs):
                check_slot_throttled()
                return original_chunk(*args,**kwargs)
            downloader.download_steam3_depot_file_chunk=guarded_chunk
            def pinned(infos):
                single_library.check_target(ROOT,Path.home(),app,steamid,target,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
                pairs=[[int(x.depot_id),int(x.manifest_id)] for x in infos]
                if not pairs or (depots and pairs!=[list(x) for x in depots]):raise RuntimeError('missing requested depot')
                if job.get('pairs') and job['pairs']!=pairs:raise RuntimeError('manifest changed')
                job['pairs']=pairs;mark('Не завершена');return original(infos)
            downloader.download_steam3=pinned
            old_progress=ansi.progress
            from download_meter import Meter,duration
            meter=Meter();last_emit=[0.0];last_fallback=[0.0];seen_counter=[False]
            def update(downloaded,total):
                now=time.monotonic()
                if now-last_emit[0]<1:return
                last_emit[0]=now
                single_library.write_slot_idle(Path.home(),app,config_meta)
                reading=meter.update(downloaded,total,now)
                if reading is None:return
                seen_counter[0]=True
                done,size,rate,eta=reading
                msg=f'Текущий этап: {done/1048576:.1f} / {size/1048576:.1f} МиБ'
                msg+=' · '+(f'темп ~{rate/1048576:.2f} МиБ/с' if rate else 'скорость уточняется')
                msg+=' · осталось на этапе: '+duration(eta)
                if isinstance(job.get('download_estimate'),(int,float)) and job['download_estimate']>0:
                    msg+=f' · игра целиком: ~{job["download_estimate"]/1048576:.0f} МиБ (полная загрузка)'
                pct=min(99,100*done/size)
                # This callback may reset between depots. Never persist its percentage as overall completion.
                status(msg,folder=str(target),stage_progress=pct,progress_scope='stage',stage_bytes=done,stage_total=size)
            ansi.progress=update
            class Quiet:
                def write(self,s):
                    # Older package builds may expose only per-depot text progress.
                    now=time.monotonic();m=re.search(r'(?m)^\s*(\d{1,3}(?:\.\d+)?)%',str(s))
                    if m and not seen_counter[0] and now-last_fallback[0]>=1:
                        last_fallback[0]=now;status('Загрузка текущего depot (скорость недоступна)…',folder=str(target),stage_progress=min(99,float(m[1])),progress_scope='stage')
                    return len(s)
                def flush(self):pass
                def isatty(self):return False
                def __getattr__(self,name):return getattr(old_stdout,name)
            for attempt in range(2):
                PHASE='download';status('Проверка существующих блоков и загрузка недостающих…' if operation in ('repair','resume') or attempt else 'Загрузка игровых блоков…',folder=str(target))
                meter=Meter();seen_counter[0]=False;last_emit[0]=0.0;old_stdout=sys.stdout
                check_slot()
                try:
                    sys.stdout=Quiet()
                    downloader.download_app(app,list(depots),branch,'macos',None,None,False,False)
                finally:sys.stdout=old_stdout
                pairs=job.get('pairs') or []
                if not pairs or any(downloader.depot_config.installed_manifest_ids.get(d)!=m for d,m in pairs):raise RuntimeError('not all depots completed')
                check_slot()
                PHASE='verification'
                sources={}
                entries=load_entries(target,pairs,util,manifest_files,EDepotFileFlag,sources)
                def verification_progress(i,n,bad):
                    check_slot_throttled()
                    status(f'Проверка SHA-1: {i}/{n} · ошибок {bad}',folder=str(target),progress=100*i/max(1,n))
                last_verify=[0.0]
                def verification_bytes(done,total):
                    now=time.monotonic()
                    if done!=total and now-last_verify[0]<0.5:return
                    last_verify[0]=now;check_slot_throttled()
                    status(f'Проверка SHA-1: {done/1048576:.1f} / {total/1048576:.1f} МиБ',folder=str(target),progress=100*done/max(1,total))
                details=[]
                regular=[e for e in entries if len(e)==4]
                bad=verify(target,regular,lambda i,n,bad:check_slot_throttled(),details.append,byte_update=verification_bytes)
                if not bad:
                    check_slot()
                    restore_links(target,entries)
                    bad=verify(target,[e for e in entries if len(e)==5],lambda i,n,bad:(check_slot_throttled(),status(f'Проверка ссылок: {i}/{n} · ошибок {bad}',folder=str(target),progress=100)),details.append)
                    if bad:prepare_links_for_download(target,entries)
                for detail in details:detail.update(sources[detail['path']])
                write_json(ROOT/'last-repair-report.json',dict(app=app,folder=str(target),
                           pairs=pairs,attempt=attempt+1,checked=len(entries),
                           errors=details,ok=not bad))
                if not bad:break
                mark('Повреждена');depots=[tuple(x) for x in pairs];config.max_downloads=1
            ansi.progress=old_progress
            if bad:
                status(f'Не удалось восстановить {len(bad)} файлов. Запуск заблокирован.',done=True,ok=False,folder=str(target));return
            check_slot()
            job['size']=sum(x[1] for x in entries);job['progress']=100;mark('Проверена')
            result=single_library.finish(ROOT,Path.home(),app,steamid,target,job,config_meta,lambda:single_library.write_slot_idle(Path.home(),app,config_meta))
            status(f'Файлы проверены: {len(entries)}. Передаём установку Steam.',done=True,ok=True,folder=str(target),progress=100,native_app=str(app),native_branch=branch)
    except AuthenticationFailure as exc:
        exc.logon = logon.copy()
        if operation=='login':
            exc.qr_stage = ('credentials_received' if store.login_tokens else
                            'qr_shown' if qr_displayed else 'before_qr')
        raise
    finally:
        if CACHE is None or CACHE.session is not downloader.steam3:
            pending_error = sys.exc_info()[0] is not None
            try:
                downloader.shutdown_steam3()
            except Exception:
                if not pending_error:raise



def saved_login_available():
    # Read the saved session, never print the token. Called only after explicit QR login failed.
    try:
        from pydepotdownloader.account_settings_store import AccountSettingsStore
        from pydepotdownloader import protobuf_net
        from credentials import load
        store=load(ROOT,ACCOUNT,AccountSettingsStore,protobuf_net)
        return len(store.login_tokens)==1 and bool(next(iter(store.login_tokens.values())))
    except Exception:return False


def run_operation():
    global QR_RESET_DONE
    QR_RESET_DONE=False
    try:
        main()
        return 0
    except native_bridge.Stop as e:
        account_status=native_bridge.account_state(Path.home(),(read_json(LIBRARY,{}) or {}).get('steamid')) if PHASE=='download_prepare' else None
        status(str(e),done=True,ok=False,official_account=account_status);return 1
    except BaseException as e:
        if CACHE is not None:
            try:CACHE.clear()
            except Exception:pass
        retry=(QR_RESET_DONE and len(sys.argv)>1 and sys.argv[1]=='login' and not isinstance(e,(InterruptedError,KeyboardInterrupt,SystemExit)) and saved_login_available())
        if isinstance(e,AuthenticationFailure):
            # Do not immediately retry a definitive failure or rate limit from Valve.
            retry=retry and e.logon.get('code') in (None,1)
            qr_hint={
                'credentials_received':' Данные для входа получены, но авторизация не завершена.',
                'qr_shown':' QR-код был показан, но данные для входа не получены.',
                'before_qr':' Не удалось показать QR-код.',
            }.get(e.qr_stage,'')
            status(str(e)+qr_hint+logon_hint(e.logon)+' Подключение: WebSocket/TLS.',done=True,ok=False,retry_saved_login=retry,
                   auth_reason=e.reason,auth_qr_stage=e.qr_stage,
                   auth_logon_stage=e.logon.get('stage'),auth_eresult=e.logon.get('code'),
                   auth_transport='WebSocket/TLS')
        else:
            status(f'Ошибка: {type(e).__name__}. Этап: {PHASE}.', done=True, ok=False,retry_saved_login=retry)
        return 1
    finally:
        try:
            if len(sys.argv)<2 or sys.argv[1] not in ('preview','auto_preview','probe','versions','achievements','playtime','sync_cloud'):
                write_json(ROOT/'inventory.json',dict(games=inventory(ROOT,Path.home())))
        except Exception:pass

if __name__ == '__main__':
    os.umask(0o077)
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    lock=(ROOT/'worker.lock').open('a')
    try:fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:sys.exit(75)
    def stop_worker(signum,frame):raise InterruptedError('stopped')
    signal.signal(signal.SIGTERM,stop_worker)
    sys.exit(run_operation())
