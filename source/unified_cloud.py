"""Valve protocol and Auto-Cloud path adapter for the manual Cloud engine."""
import json, re, time, hashlib, fnmatch
from pathlib import Path
import native_bridge as nb
from cloud_slot import Stop, need, rpc, sig, safe, allowed_url, ReadbackRetry, READ_DELAYS
from cloud_discovery import rule_rows, locate, roots, local_rev, scan_local, MAX_BYTES, MAX_FILES
from cloud_restore import fetch
PLATFORMS={'all','windows','macos','linux','android','iphoneos','switch'}

STEAM64_BASE=76561197960265728
MAX_TOTAL=64*1024*1024
# A native-only ACF identifies depots but cannot prove which files they ship.
# This sentinel cannot collide with a legal depot filename.
EXTERNAL_DEPOTS=frozenset({'\x00external'})


def ci(d,key):
    if not isinstance(d,dict):return None
    a=[v for k,v in d.items() if str(k).lower()==key.lower()]
    need(len(a)<=1,'Cloud: неоднозначная конфигурация Steam')
    return a[0] if a else None

def native_disabled(home,app,steamid,reader=nb.load_vdf,live=False):
    aid=int(steamid)-STEAM64_BASE
    need(0<aid<2**32,'Cloud: неверный AccountID')
    base=nb.steam_base(home)/'userdata'/str(aid)
    configs=[(base/'config/localconfig.vdf','UserLocalConfigStore'),(base/'7/remote/sharedconfig.vdf','UserRoamingConfigStore')]
    values=[]; global_values=[]
    for p,k in configs:
        if not p.exists() and not p.is_symlink():continue
        safe(p,home)
        d=reader(p)
        for key in (k,'Software','Valve','Steam'):
            d=ci(d,key)
        g=ci(d,'CloudEnabled')
        if g is not None:global_values.append(str(g))
        d=ci(ci(ci(d,'Apps'),str(app)),'CloudEnabled')
        if d is not None:values.append(str(d))
    global_off=bool(global_values) and all(v=='0' for v in global_values)
    if live:
        need(global_off,'Cloud: отключи глобальный Steam Cloud в настройках клиента; запись пока не разрешена')
        # Global switch is documented by Valve to disable Cloud for all apps.
        # Per-app preferences are retained by Steam and need not be overwritten.
        # Disk configuration remains a pilot: verify the actual UI on the pinned build.
    else:
        need(global_off or (bool(values) and all(v=='0' for v in values)),'Cloud: отключи штатный Steam Cloud в настройках клиента или свойствах игры')

def _recover_platforms(client,app,rows):
    """Use Valve's per-file platform mask only for the exact same revision.

    An empty EnumerateUserFiles platform list is not permission to upload
    with "all". GetAppFileChangelist reports ERemoteStoragePlatform bits.
    """
    missing={n for n,(_,pl,_) in rows.items() if not pl}
    if not missing:return
    try:reply=rpc(client,'GetAppFileChangelist',dict(appid=int(app),synced_change_number=0))
    except Stop:return  # Preserve the read-only policy if this RPC is unavailable.
    if reply.is_only_delta:return
    prefixes=reply.path_prefixes
    # https://partner.steamgames.com/doc/api/ISteamRemoteStorage#ERemoteStoragePlatform
    desktop={1:'windows',2:'macos',8:'linux'}
    desktop_mask=sum(desktop)
    seen=set()
    for file in reply.files:
        if file.persist_state!=0:continue
        index=file.path_prefix_index
        if (prefixes and index>=len(prefixes)) or (not prefixes and index):continue
        name=(prefixes[index] if prefixes else '')+file.file_name
        if name not in missing:continue
        rev,_,link=rows[name]
        need(name not in seen and (file.raw_file_size,file.sha_file.hex())==rev,
             'Cloud: список файлов изменился при проверке платформ')
        seen.add(name)
        if not file.HasField('platforms_to_sync'):continue
        mask=file.platforms_to_sync
        if mask==0xffffffff:platforms=('all',)
        elif not (mask&2):platforms=('non-mac',)  # Includes k_ERemoteStoragePlatformNone.
        elif mask&~desktop_mask:continue  # Do not silently drop unsupported bits on upload.
        else:platforms=tuple(sorted(v for bit,v in desktop.items() if mask&bit))
        rows[name]=(rev,platforms,link)

def get_rows(client,app):
    from cloud_restore import CloudDownload
    rows={};index=0;total=None
    while True:
        r=rpc(client,'EnumerateUserFiles',dict(appid=int(app),extended_details=True,count=100,start_index=index));n=int(r.total_files)
        need(0<=n<=MAX_FILES and (total is None or total==n),'Cloud: список изменился');total=n
        for f in r.files:
            name=str(f.filename);size=int(f.file_size);sha=str(f.file_sha).lower();pl=tuple(sorted(str(x).lower() for x in getattr(f,'platforms_to_sync',())))
            need(int(f.appid) in (0,int(app)) and name not in rows and 0<len(name)<=1024 and not any(ord(c)<32 for c in name) and 0<=size<=MAX_BYTES and re.fullmatch('[0-9a-f]{40}',sha),'Cloud: неверные метаданные файла')
            need(len(set(pl))==len(pl) and set(pl)<=PLATFORMS,'Cloud: неизвестные платформы')
            link=str(f.url)
            if not link or link.startswith('http://'):
                link=CloudDownload(client,int(app),name)
            rows[name]=((size,sha),pl,link)
        index+=len(r.files)
        if index==total:
            _recover_platforms(client,app,rows)
            return rows
        need(index<total and len(r.files)>0,'Cloud: неполный список')

def revisions(rows):return {n:(v[0],v[1]) for n,v in rows.items()}


# Remote Storage has no standard mapping to a game's offline files. Enrol only
# existing data files whose exact bytes match a root=0 remote record. Never
# infer a missing path from a filename or overwrite an unbound local file.
DATA_SUFFIXES={'.sav','.save','.dat','.json','.bin','.slot','.srm','.state'}
MAX_SCAN_ENTRIES=20000



def put_error_reason(error):
    """Only fixed labels from exception types and errno, never exception text."""
    import errno, socket, ssl
    from requests import exceptions as req
    from urllib3 import exceptions as urllib
    seen=set();pending=[error];nodes=[]
    while pending and len(seen)<24:
        node=pending.pop()
        if not isinstance(node, BaseException) or id(node) in seen:continue
        seen.add(id(node));nodes.append(node)
        pending.extend((node.__cause__,node.__context__,getattr(node,'reason',None),getattr(node,'original_error',None)))
        pending.extend(x for x in node.args[:12] if isinstance(x,BaseException))
    def has(*types):return any(isinstance(x,types) for x in nodes)
    def is_errno(*values):return any(isinstance(x,OSError) and x.errno in values for x in nodes)
    if has(req.SSLError,urllib.SSLError,ssl.SSLError):return 'ошибка TLS'
    if has(socket.gaierror,getattr(urllib,'NameResolutionError',socket.gaierror)):return 'не удалось разрешить имя сервера (DNS)'
    if has(req.ConnectTimeout):return 'истекло время подключения'
    if has(req.ReadTimeout,urllib.ReadTimeoutError):return 'истекло время ожидания ответа'
    if has(ConnectionRefusedError) or is_errno(errno.ECONNREFUSED):return 'соединение отклонено'
    if has(ConnectionResetError) or is_errno(errno.ECONNRESET):return 'соединение сброшено'
    if has(BrokenPipeError) or is_errno(errno.EPIPE):return 'соединение оборвалось при отправке'
    # NewConnectionError is a subclass of ConnectTimeoutError, but does not
    # itself prove a timeout. Only classify the unambiguous timeout wrapper.
    if any(isinstance(x,urllib.ConnectTimeoutError) and not isinstance(x,urllib.NewConnectionError) for x in nodes):
        return 'истекло время подключения'
    return 'нет HTTP-ответа; причина соединения не определена'



_STORAGE_ERROR_CODES=frozenset("""
    AccessDenied AuthenticationFailed AuthorizationFailure AuthorizationPermissionMismatch
    BadDigest BlobAlreadyExists BlobNotFound ConditionNotMet ContentLengthMismatch
    EntityTooLarge ExpiredToken IncorrectBlobType InternalError InvalidAuthenticationInfo
    InvalidBlobType InvalidBlockList InvalidDigest InvalidHeaderValue InvalidQueryParameterValue
    InvalidRequest InvalidResourceName MalformedHeader MissingContentLength MissingRequiredHeader
    OperationTimedOut RequestBodyTooLarge RequestExpired RequestTimeTooSkewed ResourceNotFound
    ServerBusy ServiceUnavailable SignatureDoesNotMatch SlowDown UnsupportedHeader
""".split())
_STORAGE_ERROR_CODE_XML=re.compile(
    rb'^\s*(?:<\?xml[^?]{0,192}\?>\s*)?<Error\s*>\s*<Code>([A-Za-z]{1,48})</Code>'
)


def storage_diagnostic(response,code):
    """Emit only HTTP status and an enumerated vendor code; never an arbitrary message."""
    label='HTTP %d'%code
    if not 400<=code<=599:return label
    headers=getattr(response,'headers',{})
    value=headers.get('x-ms-error-code')
    if isinstance(value,str) and value in _STORAGE_ERROR_CODES:return label+' · '+value
    content_type=headers.get('Content-Type','')
    encoding=headers.get('Content-Encoding','')
    if not isinstance(content_type,str) or not isinstance(encoding,str):return label
    mime=content_type.partition(';')[0].strip().lower()
    if mime not in ('application/xml','text/xml') or encoding.strip().lower() not in ('','identity'):return label
    from gevent import Timeout
    try:
        # Keep error-body diagnostics optional, bounded and uncompressed.
        with Timeout(1.0):
            body=response.raw.read(2048,decode_content=False)
        m=_STORAGE_ERROR_CODE_XML.match(body) if isinstance(body,bytes) else None
        value=m[1].decode('ascii') if m else None
        if value in _STORAGE_ERROR_CODES:return label+' · '+value
    except InterruptedError:raise
    except (Exception,Timeout):pass
    return label


def upload_stage(client,method,params,label,call):
    """Attach the failed control stage without leaking an exception body."""
    from gevent import Timeout
    try:return call(client,method,params)
    except InterruptedError:raise
    except (Exception,Timeout) as e:
        # EResult can be useful; keep only the validated number from our RPC
        # wrapper, not arbitrary strings from the remote response.
        m=re.search(r'\(EResult ([0-9]{1,5})\)$',str(e)) if isinstance(e,Stop) else None
        raise Stop('Cloud: '+label+(' (EResult '+m[1]+')' if m else '')+'.') from None


def upload_cleanup(client,method,params):
    """Keep the original PUT error when ending the failed transfer also fails."""
    import sys
    primary_pending=sys.exc_info()[0] is not None
    try:return rpc(client,method,params)
    except (KeyboardInterrupt,SystemExit,InterruptedError):raise
    except BaseException:
        if not primary_pending:raise
        return None


def upload(client,http,app,name,data,platforms,check,*,before_put=None):
    from requests.exceptions import RequestException
    from cloud_slot import storage_request
    need(set(platforms)<=PLATFORMS and ('all' in platforms or 'macos' in platforms),
         'Cloud: платформы отправки не подтверждены')
    desired=sig(data);check()
    r=upload_stage(client,'BeginAppUploadBatch',dict(appid=app,machine_name='SteamLegacy',files_to_upload=[name],files_to_delete=[]),
                   'Valve не открыла отправку; HTTP PUT ещё не выполнялся',rpc)
    batch=int(r.batch_id);need(batch>0,'Cloud: нет идентификатора операции');put=False;committed=False
    try:
        check();r=upload_stage(client,'BeginHTTPUpload',dict(appid=app,file_size=desired[0],filename=name,file_sha=desired[1],is_public=False,platforms_to_sync=list(platforms),upload_batch_id=batch),
                                'Valve не выдала разрешение на отправку; HTTP PUT ещё не выполнялся',rpc)
        try:
            url,headers=storage_request(r,len(data))
            check()
            if before_put is not None:before_put()
            try:
                with http.put(url,data=data,headers=headers,timeout=(15,60),allow_redirects=False,stream=True) as resp:
                    code=int(resp.status_code)
                    if code not in (200,201,204):
                        raise Stop('Cloud: хранилище вернуло ошибку на HTTPS PUT ('+storage_diagnostic(resp,code)+').')
            except RequestException as e:
                reason=put_error_reason(e)
                if reason.startswith('нет HTTP-ответа; '):reason=reason.split('; ',1)[1]
                raise Stop('Cloud: HTTPS PUT не подтверждён: '+reason+'. HTTP-ответ не получен.') from None
            # Saves may have changed or the game may have restarted during PUT.
            check();put=True
        finally:
            params=dict(appid=app,transfer_succeeded=put,filename=name,file_sha=desired[1])
            label='хранилище приняло PUT (HTTP %d), но Valve не подтвердила запись (CommitHTTPUpload)'%code if put else ''
            c=upload_stage(client,'CommitHTTPUpload',params,label,rpc) if put else upload_cleanup(client,'CommitHTTPUpload',params)
            committed=put and c is not None and bool(c.file_committed)
        need(committed,'Cloud: '+label+'.')
    finally:
        params=dict(appid=app,batch_id=batch,batch_eresult=1 if committed else 2)
        if committed:
            upload_stage(client,'CompleteAppUploadBatchBlocking',params,
                         'Valve подтвердила запись, но не закрыла операцию; проверь Cloud, не отправляй заново',rpc)
        else:upload_cleanup(client,'CompleteAppUploadBatchBlocking',params)

def verify_uploaded(client,http,app,name,data,expected,platforms,guard,fetcher=None):
    """Retry reads only. A committed file is not synchronized until bytes match."""
    if fetcher is None:fetcher=fetch
    desired=sig(data)
    updated=dict(expected);updated[name]=(desired,platforms)
    for delay in READ_DELAYS:
        if delay:time.sleep(delay)
        guard();rows=get_rows(client,app);fresh=revisions(rows)
        if fresh!=updated:
            need(fresh==expected,'Cloud: неожиданная ревизия после отправки')
            continue
        try:remote=fetcher(http,rows[name][2],desired)
        except ReadbackRetry:continue
        need(remote==data,'Cloud: записанные байты не совпадают; повторной отправки не было')
        guard();need(revisions(get_rows(client,app))==updated,'Cloud: ревизия изменилась во время проверки записи')
        return updated
    raise Stop('Cloud: Valve подтвердила запись, но скачивание для проверки не подтвердило результат. Повторной отправки не было.')


def expand_account_path(value,steamid):
    """Only Valve's documented Auto-Cloud account placeholders."""
    sid=str(steamid)
    need(bool(re.fullmatch(r'[0-9]{17}',sid)) and 0<int(sid)-STEAM64_BASE<2**32,'Cloud: неверный SteamID')
    if not isinstance(value,str):return value
    return value.replace('{64BitSteamID}',sid).replace('{Steam3AccountID}',str(int(sid)-STEAM64_BASE))


def normalize_auto_ufs(ufs,steamid):
    """Resolve documented account placeholders and explicit OS restrictions.
    Unknown platform declarations remain errors; never map another OS's files
    into a macOS directory.
    """
    import copy
    need(isinstance(ufs,dict),'Cloud: неизвестные метаданные')
    data=copy.deepcopy(ufs);source=data.get('savefiles',{})
    need(isinstance(source,dict),'Cloud: неверный список правил Auto-Cloud')
    aliases={'osx':'macos','win32':'windows','steamos':'linux'}
    supported=PLATFORMS|set(aliases)
    out={}
    for key,r in source.items():
        need(isinstance(r,dict),'Cloud: неверное правило Auto-Cloud')
        osname=str(r.get('os','')).lower()
        need(not osname or osname in supported,'Cloud: неизвестная ОС правила')
        declared=r.get('platforms')
        if declared is not None:
            need(isinstance(declared,dict) and bool(declared) and all(str(k).isdigit() and isinstance(v,str) and v.lower() in supported for k,v in declared.items()),'Cloud: неизвестный список платформ правила')
            values={aliases.get(v.lower(),v.lower()) for v in declared.values()}
            if osname:
                current=aliases.get(osname,osname)
                need(values=={current},'Cloud: противоречивые платформы правила')
            if 'all' in values:need(values=={'all'},'Cloud: противоречивые платформы правила')
            if not (values&{'macos','all'}):continue
            r['platforms']={str(i):v for i,v in enumerate(sorted(values))}
            r['os']='macos' if 'macos' in values else 'all'
        elif osname not in ('','all','macos','osx'):continue
        r['path']=expand_account_path(r.get('path',''),steamid)
        if r['path']=='.':r['path']=''
        out[key]=r
    data['savefiles']=out
    for name in ('rootoverrides','root_overrides'):
        table=data.get(name,{})
        if isinstance(table,dict):
            for row in table.values():
                if not isinstance(row,dict):continue
                if 'addpath' in row:row['addpath']=expand_account_path(row['addpath'],steamid)
                transforms=row.get('pathtransforms',{})
                if isinstance(transforms,dict):
                    for transform in transforms.values():
                        if not isinstance(transform,dict):continue
                        for k in ('find','replace'):
                            if k in transform:transform[k]=expand_account_path(transform[k],steamid)
    return data

def _auto_prefix(rule,start,paths,rows,base):
    """Keep the original remote root, even when macOS uses a different root.

    An empty rule starts with Steam's %Root%path spelling. Once files exist,
    only reuse a consistent, previously synchronized spelling and policy.
    """
    prefix='%'+rule['root']+'%'
    styles=set()
    for old,q in paths.items():
        if old not in rows or not q.is_relative_to(start):continue
        rel=q.relative_to(start).parts
        if not rel or (len(rel)>1 and not rule['recursive']) or not fnmatch.fnmatchcase(rel[-1],rule['pattern']):continue
        raw='/'.join((*rule['path'],*rel))
        pl=rows[old][1]
        if old not in base or not old.endswith(raw) or not ({'all','macos'} & set(pl)):return None
        head=old[:-len(raw)]
        if head.lower() not in ('',prefix.lower(),prefix.lower()+'/'):return None
        styles.add((head,pl))
    if not styles:return prefix,rule['policy']
    if len(styles)==1:return next(iter(styles))
    return None

def _auto_metadata(path):
    n=re.sub(r'^%[a-z]+%', '', path.name.casefold())
    return n in ('steam_autocloud.vdf','steam_cloud.dat','.ds_store') or n.startswith(('._','.steamlegacy','.sl-restore-'))


def auto_review_plan(home,folder,ufs,rows,base,binding,shipped):
    """Map files independently of local directory existence. A valid rule
    with no files on either side can be watched through the first game run.
    """
    from cloud_discovery import path_key
    original=ufs
    steamid=binding['account'];ufs=normalize_auto_ufs(ufs,steamid)
    rules,issues=rule_rows(ufs)
    need(bool(rules) and not issues,'Cloud: схема Auto-Cloud не подтверждена: '+('; '.join(sorted(set(issues))) if issues else 'нет правил macOS'))
    # Some listings omit platform flags. A root declared exclusively for a
    # different OS cannot be used on this Mac, even if its flag says "all".
    foreign_roots={str(rule.get('root','')).lower() for k,rule in original['savefiles'].items()
                   if k not in ufs['savefiles']} - {r['root'].lower() for r in rules}
    rules_hash=hashlib.sha256(json.dumps(rules,sort_keys=True).encode()).hexdigest()
    normalized={expand_account_path(n,steamid):n for n in rows}
    names={path_key(n) for n in normalized}
    need(len(normalized)==len(rows) and len(names)==len(rows),'Cloud: коллизия облачных имён')
    dirs=roots(folder,home);paths={};seen=set();skipped={};actions={};conflicts={};policies={}
    need(isinstance(shipped,(set,frozenset)) and bool(shipped),'Cloud: нет проверенного списка файлов игры')
    external=shipped==EXTERNAL_DEPOTS
    shipped={path_key(n) for n in shipped}
    locations=sorted({dirs[r['local_root']].joinpath(*r['local_path']) for r in rules})
    for start in locations:
        safe(start,home)
        need(not external or not start.is_relative_to(folder),'Cloud: для сохранений внутри игры требуется проверенный список файлов депота')
    def depot_file(p):
        return p.is_relative_to(folder) and (external or path_key(p.relative_to(folder)) in shipped)
    def checked(p):
        safe(p,home)
        need(not depot_file(p),'Cloud: путь принадлежит игровому депоту')
        need(not any(part.casefold().startswith(('.steamlegacy','.depotdownloader')) for part in p.relative_to(home).parts),'Cloud: служебная папка установки')
        return p
    foreign=[]
    for n,(rev,pl,_) in sorted(rows.items()):
        if _auto_metadata(Path(n)):skipped[n]='служебный файл';continue
        root_name=re.match(r'%([a-z]+)%',n.lower())
        if (pl and 'all' not in pl and 'macos' not in pl) or (
                'macos' not in pl and root_name and root_name.group(1) in foreign_roots):
            foreign.append(n);continue
        p,why=locate(expand_account_path(n,steamid),rules,dirs,allow_unprefixed=True)
        need(p is not None,'Cloud: нет однозначного пути: '+why)
        p=checked(p);key=path_key(p);need(key not in seen,'Cloud: конфликт путей');seen.add(key);paths[n]=p;policies[n]=pl
    for n in foreign:skipped[n]='сохранение предназначено для другой платформы'
    need(set(base)<=set(paths),'Cloud: изменился набор подтверждённых путей')
    inventory=scan_local(ufs,normalized,folder,home,allow_unprefixed=True,exclude=depot_file,names_only=True)
    need(inventory['complete'],'Cloud: локальные пути не подтверждены: '+('; '.join(inventory['issues'])))
    for n,p in paths.items():
        l=local_rev(p);r=rows[n][0];b=tuple(base[n]) if n in base else None;pl=policies[n]
        if l==r:a='equal'
        elif l is None:a='download'
        elif b is None:conflicts[n]=(l,r,pl);continue
        elif l==b:a='download'
        elif r==b:a='upload'
        else:conflicts[n]=(l,r,pl);continue
        if a=='upload' and not (pl and ('all' in pl or 'macos' in pl)):
            skipped[n]='платформы отправки не подтверждены';continue
        actions[n]=(a,l,r)
    # Reverse-map new local files to their original UFS rule.
    for row in inventory['files']:
        canonical=row['name']
        if canonical in normalized:continue
        if _auto_metadata(Path(canonical)):skipped[canonical]='служебный файл';continue
        p,why=locate(canonical,rules,dirs,allow_unprefixed=True)
        need(p is not None,'Cloud: неизвестный локальный путь')
        p=checked(p);key=path_key(p)
        if key in seen:raise Stop('Cloud: коллизия локальных путей')
        m=re.fullmatch(r'%([A-Za-z]+)%/?(.+)',canonical)
        if not m:skipped[canonical]='неизвестное имя нового файла';continue
        source,raw=m.groups()
        matching=[]
        for rule in rules:
            if rule['root']!=source:continue
            start=dirs[rule['local_root']].joinpath(*rule['local_path'])
            if not p.is_relative_to(start):continue
            rel=p.relative_to(start).parts
            if not rel or (len(rel)>1 and not rule['recursive']) or not fnmatch.fnmatchcase(rel[-1],rule['pattern']):continue
            matching.append((rule,start))
        if len(matching)!=1:skipped[canonical]='неоднозначное правило нового файла';continue
        rule,start=matching[0]
        style=_auto_prefix(rule,start,paths,rows,base)
        if style is None:skipped[canonical]='нет единой подтверждённой схемы нового имени';continue
        prefix,pl=style;n=prefix+raw
        need(len(n)<=1024 and path_key(n) not in names,'Cloud: коллизия или слишком длинное имя')
        names.add(path_key(n))
        need(locate(n,rules,dirs,allow_unprefixed=True)[0]==p,'Cloud: новое имя не соответствует правилу')
        l=local_rev(p);need(l is not None,'Cloud: новый файл исчез')
        paths[n]=p;seen.add(key);policies[n]=pl;actions[n]=('upload',l,None)
    return dict(rules_hash=rules_hash, paths=paths, actions=actions,
                conflicts=conflicts, skipped=skipped, policies=policies)
