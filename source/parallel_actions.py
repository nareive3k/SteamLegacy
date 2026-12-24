"""Bounded read-only compatibility and verified installed-game launch during a transfer."""
import json, os, re, socket, sys, copy, time, platform
from pathlib import Path
from types import SimpleNamespace
import native_bridge as nb
from cloud_slot import Stop, need

TRANSFER_OPS=frozenset(('download_approved','repair','resume'))
def id_valid(value):
    return isinstance(value,str) and re.fullmatch(r'[1-9][0-9]{0,9}',value) and int(value)<2**32

def launch(root,home,app,active,steam_path,*,running,reader=nb.load_vdf):
    need(id_valid(app) and id_valid(active) and app!=active,
         'Нельзя запускать скачиваемую игру.')
    need(running(),'Steam должен оставаться запущенным. Загрузка не прерывается.')
    library=nb.read_json(root/'library.json')
    account=str(library.get('steamid',''))
    need(re.fullmatch(r'[0-9]{17}',account),'Аккаунт не подтверждён.')
    data=nb.registered(root,home,app,account,reader)
    active_marker=nb.marker(root,active)
    need(not active_marker or Path(active_marker['folder']).resolve()!=Path(data['folder']).resolve(),
         'Папка игры совпадает с текущей загрузкой.')
    uri=nb.launch(root,home,app,account,steam_path,running,reader)
    need(uri=='steam://run/'+app,'Игра не зарегистрирована; установка во время загрузки запрещена.')
    import process_session
    before=None
    try:
        from manual_cloud_paths import capture_cache
        before=capture_cache(root,home,app,account,data['folder'])
    except Exception:pass
    token=process_session.arm(root,app,data['folder'],save_snapshot=before)
    need(running() and nb.registered(root,home,app,account,reader)==data and
         str(nb.read_json(root/'library.json').get('steamid',''))==account,
         'Steam или установка изменились. Запуск отменён.')
    return dict(ok=True,native_app=app,native_uri=uri,native_steam=str(steam_path),native_intent='preflight',cloud_cursor=token)

def isolated_session(session):
    # Share only the authenticated message transport; mutable per-download
    # maps and CDN auth promises must not be shared with a cancellable probe.
    s=copy.copy(session)
    for name in ('app_info','package_info','app_tokens','package_tokens','depot_keys'):
        setattr(s,name,dict(getattr(session,name,{})))
    s.cdn_auth_tokens={}
    s.request_free_app_license=lambda *_:False
    s.check_app_beta_password=lambda *_:None
    return s

def probe(root,session,args):
    import backend as b
    from compat import Budget, inspect, os_number
    import smart_compat
    from pydepotdownloader.content_downloader import ContentDownloader
    from pydepotdownloader.download_config import DownloadConfig
    need(len(args)==5 and args[0] in ('auto_preview','preview'),'Неверный запрос анализа.')
    app,branch,depot,manifest=b.parse_download(args[1:])
    account=str(session.steam_id.as_64)
    need(str(nb.read_json(root/'library.json').get('steamid',''))==account,
         'Аккаунт изменился.')
    need(session.is_logged_on and session.steam_client.logged_on and not session.b_aborted,
         'Дождись подключения Valve.')
    d=ContentDownloader(DownloadConfig(use_qr_code=False,remember_password=False,max_downloads=2,verify_all=True,use_websocket=True),
                        SimpleNamespace(content_server_penalty={}))
    d.steam3=isolated_session(session)
    d.steam3.request_app_info(app)
    need(d.account_has_access(app,app),'Нет лицензии на игру.')
    rows=b.branch_rows(d.get_steam3_app_section(app,'depots') or {})
    obs=smart_compat.observations(root,app,account,b.host_key())
    if args[0]=='auto_preview':
        candidates=[(v,[],False) for v in smart_compat.ordered_branches(rows,obs,os_number(platform.mac_ver()[0] or '10.14.6'))]
    else:
        pairs=[]
        if depot:
            mid=manifest or d.get_steam3_depot_manifest(depot,app,branch)
            need(mid and mid<2**64-1,'Не подтверждён манифест.')
            pairs=[(depot,mid)]
        candidates=[(branch,pairs,bool(manifest))]
    budget=Budget();results=[];cache={}
    for branch,pairs,explicit in candidates:
        result=smart_compat.annotate(inspect(d,app,branch,pairs,budget,lambda _:None,explicit,cache),obs)
        results.append(result)
        if smart_compat.enough(result) or time.monotonic()>budget.deadline or budget.used>=budget.limit:break
    need(bool(results),'Совместимая ветка не определена.')
    best=smart_compat.best_result(results)
    need(str(nb.read_json(root/'library.json').get('steamid',''))==account,'Аккаунт изменился.')
    return dict(ok=True,app=str(app),steamid=account,probe=best)

def endpoint(root,owner):
    return str(root/('cp%u.sock'%owner))

def request(root,owner,args):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(180)
        s.connect(endpoint(root,owner))
        s.sendall(json.dumps(args).encode()+b'\n')
        data=bytearray()
        while len(data)<262144:
            part=s.recv(4096)
            if not part:break
            data.extend(part)
        need(len(data)<262144,'Не удалось получить анализ.')
        out=json.loads(data)
        need(isinstance(out,dict),'Неверный ответ анализа.')
        return out

def main(args):
    home=Path.home();root=home/'Library/Application Support/SteamLegacy'
    if len(args)==4 and args[0]=='launch':
        import subprocess
        def running():
            # Only the official existing Steam process may be reused.
            return subprocess.run(['/usr/bin/pgrep','-x','steam_osx'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
        return launch(root,home,args[1],args[2],args[3],running=running)
    if len(args)==6 and args[0]=='probe':
        return request(root,os.getppid(),args[1:])
    raise Stop('Неверный запрос.')
if __name__=='__main__':
    try:out=main(sys.argv[1:])
    except (Stop,nb.Stop) as e:out=dict(ok=False,message=str(e))
    except Exception as e:out=dict(ok=False,message='Параллельная проверка не завершена: '+type(e).__name__)
    print(json.dumps(out,ensure_ascii=False))
