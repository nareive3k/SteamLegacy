#!/usr/bin/env python3
"""Experimental clean install: pinned Valve manifest, checked packages, native updater.
No old disk required. No current-version fallback. Never replaces existing data.
"""
import contextlib
import functools
import fcntl
import hashlib
import http.server
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import zipfile
from urllib.parse import urlsplit
from pathlib import Path
import bootstrap_steam as b
import onboarding

ARCHIVE='https://web.archive.org/web/20240918104445id_/media.steampowered.com/client/'
# A separately catalogued archive of the exact macOS release. Never trust
# its contents unless they match the existing reference digest.
RELEASE_ARCHIVE='https://archive.org/download/steam_steamcmd_packages/steam_client_osx/1726604483/'
ARCHIVE_IF=ARCHIVE.replace('id_/', 'if_/')
CDNS=('https://client-update.steamstatic.com/', 'https://client-update.fastly.steamstatic.com/', 'https://media.steampowered.com/client/', RELEASE_ARCHIVE, ARCHIVE, ARCHIVE_IF)
MANIFEST_URLS=tuple(RELEASE_ARCHIVE+n for n in ('steam_client_osx.manifest','steam_client_osx'))+tuple(base+n for base in (ARCHIVE,ARCHIVE_IF) for n in ('steam_client_signed_osx','steam_client_osx'))
MANIFEST_NAMES=('steam_client_signed_osx','steam_client_osx')
PACKAGE=re.compile(r'[A-Za-z0-9_-]+\.zip(?:\.vz)?\.[a-f0-9]{40}(?:_[0-9]+)?\Z')
HEX=re.compile(r'[a-f0-9]{64}\Z')


def fetch(urls, dest, digest, size=None):
    """Only verified bytes ever enter the package directory."""
    if os.path.lexists(dest):
        st=dest.lstat()
        b.need(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1,'Небезопасный файл кэша: '+dest.name)
        if (size is None or st.st_size==size) and b.sha(dest)==digest:
            print('Steam: проверенный файл уже в кэше:',dest.name,flush=True);return
    for url in urls:
        fd,tmp=tempfile.mkstemp(prefix='.download-',dir=dest.parent)
        os.close(fd);part=Path(tmp)
        print('Загрузка:',url,flush=True)
        try:
            subprocess.run(['/usr/bin/curl','--fail','--location','--show-error','--connect-timeout','20','--max-time','900','--proto','=https','--proto-redir','=https','--output',str(part),url],check=True)
            actual_size=part.stat().st_size
            actual_digest=b.sha(part)
            if (size is None or actual_size==size) and actual_digest==digest:
                part.rename(dest);return
            print('Отклонено: размер или SHA-256 не совпадает. Получено %d байт; SHA-256 %s; ожидается %s'%(actual_size,actual_digest,digest),flush=True)
        except (OSError,subprocess.CalledProcessError,b.SetupError):
            pass
        finally:
            part.unlink(missing_ok=True)
    raise b.SetupError('Не удалось получить проверенный файл: '+dest.name)


def package_index(raw):
    b.need(hashlib.sha256(raw).hexdigest()==onboarding.MANIFEST_HASH,'SHA-256 архивного манифеста не совпадает')
    text=raw.decode('utf-8-sig');nodes=onboarding.scan(text)
    def val(path):
        n=nodes.get(path)
        return text[n[1]:n[2]] if n and n[0]=='value' else None
    b.need(val(('osx','version'))==onboarding.BUILD,'Версия архивного Steam не совпадает')
    out={}; app=None
    for path in nodes:
        if len(path)<3 or path[0]!='osx' or path[-1] not in ('file','zipvz') or 'steamchina' in path: continue
        name=val(path); parent=path[:-1]; compressed=path[-1]=='zipvz'
        digest=val(parent+('sha2vz' if compressed else 'sha2',))
        b.need(name and PACKAGE.fullmatch(name) and digest and HEX.fullmatch(digest),'Неподдерживаемая запись пакета в манифесте')
        size=name.rsplit('_',1)[-1] if compressed else val(parent+('size',))
        b.need(size and size.isdigit() and 0<int(size)<=1024**3,'Некорректный размер пакета')
        entry=(digest,int(size));b.need(name not in out or out[name]==entry,'Конфликт пакетов')
        out[name]=entry
        if path==('osx','appdmg_osx','file'):app=name
    b.need(app and len(out)>3 and any(n.startswith('steam_osx') for n in out),'Не найден полный набор Steam-пакетов')
    return out,app


def get_packages(folder):
    manifest=folder/'steam_client_signed_osx'
    fetch(MANIFEST_URLS,manifest,onboarding.MANIFEST_HASH)
    raw=manifest.read_bytes(); packages,app=package_index(raw)
    # Atomically publish the alias without following a pre-existing link.
    fd,tmp=tempfile.mkstemp(prefix='.manifest-',dir=folder)
    try:
        with os.fdopen(fd,'wb') as f:f.write(raw)
        os.replace(tmp,folder/'steam_client_osx')
    finally:Path(tmp).unlink(missing_ok=True)
    b.need(sum(size for _,size in packages.values())<=3*1024**3,'Слишком большой набор пакетов')
    # Download both formats to avoid altering the signed manifest or depending on
    # the updater's fallback behavior. Missing any required package is fatal.
    for i,(name,(digest,size)) in enumerate(packages.items(),1):
        print('Steam: пакет %d/%d'%(i,len(packages)),flush=True)
        fetch([base+name for base in CDNS],folder/name,digest,size)
    return folder/app, set(packages)|set(MANIFEST_NAMES)


def safe_zip(archive,dest):
    # Valve packages may contain a signature/prefix before their ZIP local
    # headers. zipfile uses the central directory; ditto can reject the prefix.
    # Extract only the expected regular tarball, without changing package bytes.
    with zipfile.ZipFile(archive) as z:
        names=set(); tar_name='SteamMacBootstrapper.tar.gz'; tar_item=None
        for item in z.infolist():
            p=Path(item.filename)
            b.need(not p.is_absolute() and '..' not in p.parts and '\\' not in item.filename,'Небезопасный путь ZIP')
            b.need(str(p) not in names,'Повторяющийся путь ZIP')
            names.add(str(p))
            if str(p)==tar_name:
                kind=stat.S_IFMT(item.external_attr >> 16)
                b.need(not item.is_dir() and kind in (0,stat.S_IFREG) and 0<item.file_size<=128*1024**2,'Неверный тип или размер bootstrapper tar')
                tar_item=item
        if tar_item is not None:
            with z.open(tar_item) as src,(dest/tar_name).open('xb') as out:
                shutil.copyfileobj(src,out)
            print('Bootstrapper: ZIP прочитан через центральный каталог; tar.gz извлечён.',flush=True)
            return
        # Retain the existing direct-bundle route for plain ZIP archives only.
        with archive.open('rb') as f:
            b.need(f.read(4)==b'PK\x03\x04','Не найден SteamMacBootstrapper.tar.gz в пакете Steam')
    subprocess.run(['/usr/bin/ditto','-x','-k',str(archive),str(dest)],check=True)


def extract_app(archive,stage):
    stage.mkdir();safe_zip(archive,stage)
    app=stage/'Steam.app'; tar=stage/'SteamMacBootstrapper.tar.gz'
    if not app.exists() and tar.is_file() and not tar.is_symlink():
        with tarfile.open(tar,'r:gz') as f: f.extractall(stage,filter='data')
    b.runtime_tree(app)
    with (app/'Contents/Info.plist').open('rb') as f:
        import plistlib
        b.need(plistlib.load(f).get('CFBundleIdentifier')=='com.valvesoftware.steam','Неверный bundle ID')
    subprocess.run(['/usr/bin/codesign','--verify','--strict','--deep','-R=anchor apple generic and certificate leaf[subject.OU] = "MXGJJ98X76"',str(app)],check=True)
    print('Bootstrapper: подпись Valve проверена.',flush=True)
    # Apple lipo consumes every remaining argument as an architecture.
    subprocess.run(['/usr/bin/lipo',str(app/b.MAC/'steam_osx'),'-verify_arch','x86_64'],check=True)
    print('Bootstrapper: архитектура x86_64 проверена.',flush=True)
    return app


@contextlib.contextmanager
def mirror(folder, allowed):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def permitted(self):
            path=urlsplit(self.path).path
            return path.startswith('/') and path[1:] in allowed
        def do_GET(self):
            if not self.permitted():self.send_error(404);return
            super().do_GET()
        def do_HEAD(self):
            if not self.permitted():self.send_error(404);return
            super().do_HEAD()
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),functools.partial(Handler,directory=str(folder)))
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    try:yield 'http://127.0.0.1:%d'%server.server_port
    finally:server.shutdown();server.server_close();worker.join()


def clean(home):
    app,data=b.destination(home)
    b.need(not any(os.path.lexists(p) for p in (app,b.SYSTEM_APP,data)),'Автозагрузка Steam только для чистой системы. Существующая установка не изменяется.')
    b.no_steam();return app,data


@contextlib.contextmanager
def package_cache(home):
    folder=home/'Library/Application Support/SteamLegacy/Runtime'/('SteamPackages-'+onboarding.BUILD)
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    st=folder.lstat()
    b.need(stat.S_ISDIR(st.st_mode) and st.st_uid==os.getuid() and not (st.st_mode & 0o077),'Небезопасный каталог кэша пакетов')
    fd=os.open(folder/'.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    try:
        st=os.fstat(fd)
        b.need(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1,'Небезопасная блокировка кэша')
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise b.SetupError('Установка Steam уже выполняется')
        yield folder
    finally:os.close(fd)


def run_updater(target,url):
    # -exitsteam can return 254 even after the updater reports completion.
    # Neither 0 nor 254 alone is success: the caller MUST validate the runtime.
    args=[str(target/b.MAC/'steam_osx'),'-forcesteamupdate','-forcepackagedownload','-overridepackageurl',url,'-exitsteam']
    result=subprocess.run(args,cwd=target/b.MAC,check=False,timeout=900)
    if result.returncode not in (0,254):
        raise subprocess.CalledProcessError(result.returncode,args)
    print('Steam updater: exit %d; проверяем установленную сборку.'%result.returncode,flush=True)


def cleanup_verified_packages(folder,allowed,inner=None):
    keep=set()
    if inner is not None and (inner/b.MAC/'steam_osx').is_file():
        actual=b.sha(inner/b.MAC/'steam_osx')
        if actual!=onboarding.BINARY_HASH:
            raw=onboarding.installed_manifest(str(inner/b.MAC))
            proof=onboarding.package_proof(actual,raw,str(folder))
            b.need(proof is not None,'Не удалось сохранить доказательство происхождения бинарника')
            keep.add(proof)
            print('Steam: сохранён один проверочный пакет для последующих проверок запуска:',proof,flush=True)
    for name in sorted(allowed-keep):
        try:(folder/name).unlink(missing_ok=True)
        except OSError as e:print('Не удалось очистить кэш:',name,e,flush=True)


def finish_existing(home):
    # A previous installer may have stopped after Steam installed itself.
    # No updater invocation, no deletion of installed data, no network.
    target,data=b.destination(home)
    folder=home/'Library/Application Support/SteamLegacy/Runtime'/('SteamPackages-'+onboarding.BUILD)
    if not os.path.lexists(folder):return
    with package_cache(home) as folder:
        manifest=folder/'steam_client_signed_osx'
        if not os.path.lexists(manifest):return
        b.validate(target,data/b.INNER,True)
        try:b.no_steam()
        except b.SetupError:
            print("Steam работает; очистка установочного кэша отложена.",flush=True);return
        b.need(b.sha(manifest)==onboarding.MANIFEST_HASH,'Неверный манифест установочного кэша')
        packages,_=package_index(manifest.read_bytes())
        cleanup_verified_packages(folder,set(packages)|set(MANIFEST_NAMES),data/b.INNER)
        print('Ранее установленный Steam 1726604483 проверен. Повторная загрузка не нужна.',flush=True)


def install_online(home):
    target,data=clean(home)
    with package_cache(home) as folder, tempfile.TemporaryDirectory(prefix='sl-steam-stage-') as tmp:
        work=Path(tmp)
        archive,allowed=get_packages(folder)
        source=extract_app(archive,work/'bootstrap')
        clean(home);target.parent.mkdir(parents=True,exist_ok=True)
        b.need(not target.parent.is_symlink(),'Небезопасный путь Steam.app')
        # Publish only a verified Valve bootstrapper. All downloaded packages are pinned.
        with tempfile.TemporaryDirectory(prefix='.sl-online-',dir=target.parent) as temp:
            staged=Path(temp)/'Steam.app';b.copy(source,staged);clean(home);staged.rename(target)
        try:
            with mirror(folder,allowed) as url:
                print('Штатный установщик Steam: локальное зеркало проверенных пакетов',flush=True)
                run_updater(target,url)
        finally:
            # Even on failure protect outer app. Do not remove any data the native updater wrote.
            b.protect(target)
        b.no_steam()
        b.validate(target,data/b.INNER,True)
        # Remove only this release's known package files after verification.
        cleanup_verified_packages(folder,allowed,data/b.INNER)
        print('Steam 1726604483 установлен. Манифест и бинарник совпали; обычный запуск ещё не проверен.',flush=True)


if __name__=='__main__':
    import sys
    try:
        if sys.argv[1:]==['--finish-existing']:finish_existing(Path.home())
        elif not sys.argv[1:]:install_online(Path.home())
        else:raise b.SetupError('Неизвестный параметр установки')
    except (b.SetupError,onboarding.Stop,OSError,ValueError,subprocess.SubprocessError,tarfile.TarError,zipfile.BadZipFile) as e:
        raise SystemExit('Steam online bootstrap: '+str(e)+'\nОбычный запуск не разрешён. Существующие данные не удаляются.')
