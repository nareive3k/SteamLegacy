"""Bounded, non-executing inspection of Steam content. No credentials or chunks persisted."""
import hashlib, os, platform, tempfile, time, shutil
from pathlib import Path, PurePosixPath
from local import macho, version_string, read_json

class BudgetError(Exception): pass
class Budget:
    def __init__(self,limit=48*1024*1024,seconds=150):
        self.limit=limit; self.used=0; self.deadline=time.monotonic()+seconds
    def reserve(self,n):
        if n<=0 or n>4*1024*1024 or self.used+n>self.limit or time.monotonic()>self.deadline:raise BudgetError('limit')
        self.used+=n

class RemoteFile:
    def __init__(self,file,fetch,budget):
        self.size=int(file.total_size);self.chunks=sorted(file.chunks,key=lambda c:c.offset);self.fetch=fetch;self.budget=budget;self.pos=0;self.last=None;self.data=b''
    def seek(self,offset,whence=0):
        self.pos=offset if whence==0 else self.pos+offset if whence==1 else self.size+offset
        if self.pos<0:raise ValueError('negative seek')
        return self.pos
    def read(self,n):
        if n<0 or n>16*1024*1024:raise BudgetError('read limit')
        out=bytearray();end=min(self.size,self.pos+n)
        while self.pos<end:
            c=next((c for c in self.chunks if c.offset<=self.pos<c.offset+c.cb_original),None)
            if c is None:raise ValueError('missing chunk')
            if self.last!=c.offset:
                self.budget.reserve(max(int(c.cb_original),int(c.cb_compressed)))
                data=self.fetch(c)
                if not data or len(data)!=c.cb_original or hashlib.sha1(data).digest()!=bytes(c.sha):raise ValueError('bad chunk')
                self.last=c.offset;self.data=data
            start=self.pos-c.offset;count=min(end-self.pos,len(self.data)-start)
            out+=self.data[start:start+count];self.pos+=count
        return bytes(out)

def os_number(s):
    v=([int(x) for x in s.split('.')]+[0,0,0])[:3];return v[0]<<16|v[1]<<8|v[2]

def host_cpu():
    import subprocess
    try:
        import platform
        if platform.system()!='Darwin':return None
        out=subprocess.check_output(['/usr/sbin/sysctl','-n','machdep.cpu.features','machdep.cpu.leaf7_features'],stderr=subprocess.DEVNULL,timeout=3).decode()
        return set(out.upper().split())
    except (OSError,subprocess.SubprocessError):return None

def assess(m,host,features=None):
    if not m:return 'unknown','Не распознан Mach-O'
    if not m.get('intel'):return 'bad','Нет Intel-среза'
    if m.get('bits')==64 and m.get('cpu_subtype')==8:
        if features is None:return 'unknown','x86_64h: набор инструкций не проверен'
        if not {'AVX2','BMI1','BMI2','FMA'} <= features:return 'bad','x86_64h требует AVX2/BMI/FMA'
    if not m.get('platform_ok',True):return 'bad','Не macOS'
    if m.get('chained') and host<0x0b0000:return 'bad','Chained Fixups не поддерживаются'
    if m.get('minos',0)>host:return 'bad','Требуется macOS '+version_string(m['minos'])
    if m.get('bits')==32 and host>=0x0a0f00:return 'bad','32-битное приложение'
    if m.get('unknown_required'):return 'unknown','Неизвестные обязательные команды Mach-O'
    if not m.get('minos'):return 'unknown','Минимальная ОС не указана'
    return 'pass','Заголовок совместим'

def manifest_sizes(files):
    """Logical final file size, and compressed chunk estimate (no HTTP overhead)."""
    size=0; compressed=0; known=True; seen=set()
    for d,f in files.values():
        size+=int(f.total_size)
        chunks=getattr(f,'chunks',None)
        if chunks is None or (f.total_size and not chunks): known=False; continue
        for c in chunks:
            n=getattr(c,'cb_compressed',None)
            sha=getattr(c,'sha',None)
            if n is None or int(n)<=0 or not sha:known=False;continue
            key=(int(d.depot_id),bytes(sha))
            if key not in seen:seen.add(key);compressed+=int(n)
    return size,compressed if known else None


# Resources in bundles sometimes carry the executable bit in Steam manifests.
# Do not treat ordinary resource files as candidate Mach-O code. An explicit
# launch target always takes precedence, even when its suffix is unusual.
RESOURCE_SUFFIXES={'.nib','.plist','.strings','.stringsdict','.xib','.storyboardc',
                   '.png','.jpg','.jpeg','.icns','.tiff','.gif','.json','.xml',
                   '.txt','.rtf','.html','.css','.js','.wav','.ogg','.mp3','.pak'}

def binary_format(stream):
    """Classify by magic, not extension. Leave the reader at offset zero."""
    stream.seek(0)
    head=stream.read(8)
    stream.seek(0)
    if head.startswith(b'\x7fELF'):return 'elf'
    if head.startswith(b'MZ'):return 'pe'
    if head.startswith(b'#!'):return 'script'
    return 'other'


def candidate_kind(name,hints,executable=False):
    path=PurePosixPath(name)
    exact=name in hints
    # .app launch hints describe a bundle, not all of its resources.
    in_bundle=any(h.lower().endswith('.app') and name.startswith(h+'/Contents/MacOS/') for h in hints)
    if exact and not name.lower().endswith('.app'):return 'primary'
    if path.suffix.lower() in RESOURCE_SUFFIXES or any(x.lower().endswith(('.nib','.storyboardc')) for x in path.parts):return None
    if path.suffix.lower() in ('.dylib','.so'):return 'library'
    if in_bundle or '/Contents/MacOS/' in name or '.framework/Versions/' in name or executable or path.name=='deadcells':return 'candidate'
    return None

def inspect(downloader,app,branch,depots,budget,notify,explicit=False,cache=None):
    """Resolve exact downloader plan in a disposable directory; intercept BEFORE game writes."""
    from pydepotdownloader.content_downloader import CancellationTokenSource, manifest_files
    from native_bridge import depot_language
    from steam.enums import EDepotFileFlag
    import gevent
    from pydepotdownloader import util
    config=downloader.config; old_dir=config.install_directory; old_hook=downloader.download_steam3; old_info=downloader.get_depot_info; skipped=[]
    result={'branch':branch,'pairs':[],'state':'unknown','reason':'Нет данных','minos':'?','bytes':0,'size':0,'size_known':False,'download':None,'scope':'depot' if depots else 'full','explicit':bool(explicit)}
    before=budget.used; valid_plan=False; cache_key=None; features=host_cpu()
    def tracked(*args,**kwargs):
        info=old_info(*args,**kwargs)
        if info is None and (not args or downloader.account_has_access(args[1],args[0])):skipped.append(args[0] if args else '?')
        return info
    def hook(infos):
        nonlocal valid_plan,cache_key
        result['pairs']=[[int(x.depot_id),int(x.manifest_id)] for x in infos]
        if not infos or skipped:raise ValueError('missing depot')
        if depots and result['pairs']!=[list(p) for p in depots]:raise ValueError('incomplete depot plan')
        if not explicit and any(x.branch!=branch for x in infos):raise ValueError('branch fallback')
        cache_key=f"7:{app}:{sorted(features or [])}:{platform.mac_ver()[0]}:{platform.machine()}:{branch}:{explicit}:{bool(depots)}:{result['pairs']}"
        if cache is not None and cache_key in cache:
            valid_plan=True;result.update(cache[cache_key]);result['cached']=True
            if result.get('size',0)>shutil.disk_usage(Path.home()).free:result.update(state='bad',reason='Недостаточно места для установки')
            return
        downloader.cdn_pool.update_server_list();cts=CancellationTokenSource();files={}
        for d in infos:
            notify('Получение манифеста '+str(d.depot_id)+'…')
            code=downloader.steam3.get_depot_manifest_request_code(d.depot_id,d.app_id,d.manifest_id,d.branch)
            if not code:raise ValueError('manifest code unavailable')
            def get(server,token):return downloader.cdn_pool.cdn_client.download_manifest(d.depot_id,d.manifest_id,code,server,d.depot_key,downloader.cdn_pool.proxy_server,token)
            mf=downloader.download_from_cdn(cts,d,'manifest',get,abort_on_404=True)
            if mf is None or int(mf.depot_id)!=int(d.depot_id) or int(mf.gid)!=int(d.manifest_id) or mf.filenames_encrypted:raise ValueError('manifest missing or inconsistent')
            # Include metadata in accounting where serialized size is available; no disk cache.
            if hasattr(mf,'payload') and hasattr(mf.payload,'ByteSize'):
                n=mf.payload.ByteSize()
                if n>16*1024*1024 or budget.used+n>budget.limit:raise BudgetError('manifest budget')
                budget.used+=n
            for f in manifest_files(mf):
                if not f.flags & EDepotFileFlag.Directory:files[f.file_name.replace('\\','/')]=(d,f)
        if not files:raise ValueError('empty manifest')
        valid_plan=True
        result['size'],result['download']=manifest_sizes(files)
        result['size_known']=True
        hints=[]; launch=downloader.get_steam3_app_section(app,'config') or {}
        for row in (launch.get('launch') or {}).values():
            if not isinstance(row,dict):continue
            oslist=str((row.get('config') or {}).get('oslist','')).split(',')
            if oslist==[''] or 'macos' in oslist:
                if row.get('executable'):hints.append(str(row['executable']).replace('\\','/').lstrip('./'))
        candidates=[]
        for name,(d,f) in files.items():
            role=candidate_kind(name,hints,bool(f.flags & EDepotFileFlag.Executable))
            if role and f.total_size:candidates.append((name,d,f,role))
        candidates.sort(key=lambda x:(x[3]!='primary',x[3]=='library',x[0]))
        host=os_number(platform.mac_ver()[0] or '10.14.6'); main=0; unknown=[]; bad=[]; minos=0; inspected=0
        for name,d,f,role in candidates:
            notify('Предварительная проверка: '+Path(name).name)
            def fetch(c):
                return downloader.download_from_cdn(cts,d,'compatibility chunk',lambda server,token:downloader.cdn_pool.cdn_client.download_depot_chunk(d.depot_id,c,server,d.depot_key,downloader.cdn_pool.proxy_server,token))
            try:
                stream=RemoteFile(f,fetch,budget)
                fmt=binary_format(stream)
                m=None if fmt in ('elf','pe','script') else macho(stream)
            except (BudgetError,ValueError):unknown.append('Лимит / ошибка чтения');break
            inspected+=1
            primary=role=='primary' or bool(m and m.get('kind')==2 and (not hints or name=='deadcells' or any(h.lower().endswith('.app') and name.startswith(h+'/Contents/MacOS/') for h in hints)))
            if fmt in ('elf','pe'):
                if primary:
                    main+=1;bad.append(Path(name).name+': Не macOS ('+fmt.upper()+')')
                continue
            if fmt=='script':
                if primary:unknown.append(Path(name).name+': штатный скрипт; дочерний Mach-O проверяется при запуске')
                continue
            if primary:main+=1
            if m:minos=max(minos,m.get('minos',0))
            # Unknown non-Mach-O executable candidates could be scripts or
            # data; keep uncertainty for actual launch targets and libraries.
            if not m and role=='candidate' and not primary:
                unknown.append(Path(name).name+': тип исполняемого файла не подтверждён');continue
            verdict,why=assess(m,host,features)
            # Optional auxiliary files can differ. Do not label the whole game incompatible based on them alone.
            if verdict=='bad' and primary:bad.append(Path(name).name+': '+why)
            elif verdict!='pass':unknown.append(Path(name).name+': '+why)
            if m:
                for dep in m.get('deps',[]):
                    if dep.startswith(('/usr/lib/','/System/Library/')) and not os.path.exists(dep):unknown.append('Не найдена '+dep)
        result['minos']=version_string(minos) if minos else '?';result['inspected']=inspected
        if bad:result.update(state='bad' if main==1 else 'unknown',reason='; '.join(bad[:3]))
        elif not main or unknown or not candidates or inspected!=len(candidates):result.update(state='unknown',reason='; '.join(unknown[:3]) or 'Главный бинарник не определён')
        else:result.update(state='pass',reason='Заголовки проверены; графика, CPU и Steamworks не гарантированы')
        if depots and result['state']=='pass':result.update(state='unknown',reason='Выбран отдельный depot: полнота набора не доказана')
        if cache is not None and result['state'] in ('pass','bad'):cache[cache_key]=dict(result)
        if result['size']>shutil.disk_usage(Path(old_dir) if old_dir and Path(old_dir).exists() else Path.home()).free:
            result.update(state='bad',reason='Недостаточно места для установки')
    try:
        with tempfile.TemporaryDirectory(prefix='steamlegacy-probe-') as tmp:
            config.install_directory=tmp;downloader.download_steam3=hook;downloader.get_depot_info=tracked
            language=None if depots else depot_language(Path.home(),app,downloader.get_steam3_app_section(app,'depots'),branch)
            with gevent.Timeout(max(1,min(60,budget.deadline-time.monotonic()))):
                downloader.download_app(app,list(depots),branch,'macos',None,language,False,False)
    except (Exception,gevent.Timeout) as e:
        result.update(state='unknown',reason='Проверка не завершена: '+type(e).__name__)
    finally:config.install_directory=old_dir;downloader.download_steam3=old_hook;downloader.get_depot_info=old_info
    if not valid_plan:result['pairs']=[]
    result['bytes']=budget.used-before
    return result
