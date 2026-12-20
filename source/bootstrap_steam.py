#!/usr/bin/env python3
"""Import only a locally trusted Steam runtime, never Steam account data or games.
No network, no launching Steam, no overwrite of an existing installation.
The two reference hashes originate in the existing onboarding gate.
"""
import argparse, hashlib, os, plistlib, re, shutil, subprocess, tempfile
from pathlib import Path
import onboarding

CFG=b'BootStrapperInhibitAll=enable\nBootStrapperForceSelfUpdate=disable\n'
INNER=Path('Steam.AppBundle/Steam')
MAC=Path('Contents/MacOS')
SYSTEM_APP=Path('/Applications/Steam.app')
MARKER='.steamlegacy-runtime-installing'
MARKER_BYTES=b'SteamLegacy:1726604483:runtime-only:v1\n'
class SetupError(Exception): pass

def need(ok, text):
    if not ok: raise SetupError(text)

def sha(path):
    need(path.is_file() and not path.is_symlink(),'Отсутствует обычный файл эталонной сборки: '+path.name)
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()

def runtime_tree(path):
    need(path.is_dir() and not path.is_symlink(),'Нет обычного каталога Steam runtime')
    # The bundle is executable code from the user's own working installation.
    # Reject credential/game directories, external symlinks and special files.
    for base,dirs,files in os.walk(path,followlinks=False):
        for name in dirs+files:
            p=Path(base)/name; low=name.lower()
            need(low not in {'userdata','steamapps','loginusers.vdf','config.vdf','account.config','localconfig.vdf','registry.vdf','remotecache.vdf'} and not re.fullmatch(r'ssfn\d+',low),'Внутри runtime найдены данные аккаунта или игр; перенос остановлен')
            if p.is_symlink():
                try: p.resolve().relative_to(path.resolve())
                except (ValueError,RuntimeError): raise SetupError('Внешняя или циклическая ссылка внутри Steam runtime')
            else: need(p.is_dir() or p.is_file(),'Специальный файл внутри Steam runtime')

def validate(app,inner,check_cfg=False):
    runtime_tree(app);runtime_tree(inner)
    with (app/'Contents/Info.plist').open('rb') as f: info=plistlib.load(f)
    need(info.get('CFBundleIdentifier')=='com.valvesoftware.steam','Это не стандартный Steam.app')
    need((app/MAC/'steam_osx').is_file() and os.access(app/MAC/'steam_osx',os.X_OK),'Нет исполняемого внешнего Steam')
    raw=onboarding.installed_manifest(str(inner/MAC));binary=inner/MAC/'steam_osx'
    need(raw is not None and onboarding.digest(raw)==onboarding.MANIFEST_HASH,'SHA-256 манифеста не совпадает с эталоном 1726604483')
    need(onboarding.binary_matches(str(binary),raw) and os.access(binary,os.X_OK),'SHA-256 или права внутреннего Steam не совпадают с эталоном')
    need(re.match(br'\s*"osx"\s*\{\s*"version"\s*"1726604483"',raw),'Версия манифеста не совпадает')
    cfg=app/MAC/'steam.cfg';status=onboarding.config(str(cfg))
    need(status in (('PRESENT_EXPECTED_VALUES',) if check_cfg else ('ABSENT','PRESENT_EXPECTED_VALUES')),'Нестандартный steam.cfg; не перезаписываем')

def protect(app):
    p=app/MAC/'steam.cfg'
    if onboarding.config(str(p))=='ABSENT':
        with p.open('xb') as f: f.write(CFG)
    need(onboarding.config(str(p))=='PRESENT_EXPECTED_VALUES','Не удалось подтвердить защитную конфигурацию')

def source_from_home(home):
    home=home.resolve(); root=home.parent.parent
    apps=[p for p in (home/'Applications/Steam.app',root/'Applications/Steam.app') if os.path.lexists(p)]
    need(len(apps)==1,'В выбранной старой системе должен быть ровно один стандартный Steam.app')
    return apps[0],home/'Library/Application Support/Steam'/INNER

def source_from_seed(seed):
    return seed/'Steam.app',seed/INNER

def copy(src,dst):
    subprocess.run(['/usr/bin/ditto',str(src),str(dst)],check=True)

def no_steam():
    for name in ('steam_osx','steamwebhelper','Steam'):
        r=subprocess.run(['/usr/bin/pgrep','-u',str(os.getuid()),'-x',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        need(r.returncode==1,'Закрой оригинальный Steam перед переносом или установкой')

def prepare(app,inner,dst_app,dst_inner):
    validate(app,inner)
    dst_inner.parent.mkdir(parents=True,exist_ok=True)
    copy(app,dst_app);copy(inner,dst_inner)
    protect(dst_app);validate(dst_app,dst_inner,True)

def export_runtime(home,dest):
    no_steam();app,inner=source_from_home(home)
    need(not os.path.lexists(dest),'SteamRuntime уже существует; не заменяем')
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.sl-export-',dir=dest.parent) as tmp:
        stage=Path(tmp)/'SteamRuntime';stage.mkdir()
        prepare(app,inner,*source_from_seed(stage))
        need(not os.path.lexists(dest),'Папка экспорта появилась; не заменяем')
        stage.rename(dest)
    print('SteamRuntime экспортирован: только два каталога приложения, без библиотеки и сессии.')

def destination(home):
    return home/'Applications/Steam.app',home/'Library/Application Support/Steam'

def can_resume(home):
    target_app,target_data=destination(home);marker=target_data/MARKER
    if any(os.path.lexists(p) for p in (target_app,SYSTEM_APP)):return False
    try:
        if target_data.is_symlink() or marker.is_symlink() or not marker.is_file() or marker.read_bytes()!=MARKER_BYTES:return False
        if {p.name for p in target_data.iterdir()}!={MARKER,'Steam.AppBundle'}:return False
        if (target_data/'Steam.AppBundle').is_symlink() or {p.name for p in (target_data/'Steam.AppBundle').iterdir()}!={'Steam'}:return False
        inner=target_data/INNER;runtime_tree(inner)
        return sha(inner/MAC/'steam_osx')==onboarding.BINARY_HASH and sha(inner/MAC/'package/steam_client_signed_osx.manifest')==onboarding.MANIFEST_HASH
    except (OSError,ValueError,SetupError):return False

def install_runtime(app,inner,home):
    no_steam();target_app,target_data=destination(home)
    resume=can_resume(home)
    # Existing app or data is never removed or replaced, including broken links.
    need(not any(os.path.lexists(p) for p in (target_app,SYSTEM_APP)) and (not os.path.lexists(target_data) or resume),'Существующая установка Steam не изменяется. Проверь мастер настройки.')
    for p in (target_app.parent,target_data.parent):
        p.mkdir(parents=True,exist_ok=True);need(not p.is_symlink(),'Небезопасный путь установки')
    with tempfile.TemporaryDirectory(prefix='.sl-steam-',dir=target_app.parent) as a, tempfile.TemporaryDirectory(prefix='.sl-steam-',dir=target_data.parent) as d:
        sa=Path(a)/'Steam.app';sd=Path(d)/'Steam';sd.mkdir(mode=0o700)
        if resume:
            validate(app,inner);copy(app,sa);protect(sa);validate(sa,target_data/INNER,True)
        else:
            prepare(app,inner,sa,sd/INNER)
            (sd/MARKER).write_bytes(MARKER_BYTES)
        no_steam()
        need(not any(os.path.lexists(p) for p in (target_app,SYSTEM_APP)) and (can_resume(home) if resume else not os.path.lexists(target_data)),'Появилась другая установка Steam; ничего не заменяем')
        if not resume:sd.rename(target_data)
        try:sa.rename(target_app)
        except OSError:
            raise SetupError('Runtime подготовлен, Steam.app не опубликован. Повтори установку: собственная незавершённая операция будет распознана.')
    validate(target_app,target_data/INNER,True)
    (target_data/MARKER).unlink(missing_ok=True)
    print('Steam 1726604483 установлен; проверены два эталонных SHA-256 и steam.cfg. Запуск ещё не проверен.')

def main():
    p=argparse.ArgumentParser();g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--export',type=Path);g.add_argument('--seed',type=Path);g.add_argument('--old-home',type=Path);g.add_argument('--can-resume',action='store_true')
    a=p.parse_args();home=Path.home()
    if a.can_resume: raise SystemExit(0 if can_resume(home) else 1)
    if a.export: export_runtime(home,a.export)
    else: install_runtime(*(source_from_seed(a.seed) if a.seed else source_from_home(a.old_home)),home)
if __name__=='__main__':
    try: main()
    except (SetupError,onboarding.Stop,OSError,ValueError,subprocess.CalledProcessError) as e:
        raise SystemExit('Steam bootstrap: '+str(e))
