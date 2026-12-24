"""Shared validation and signed HTTPS/Steam protocol primitives."""
import os,re,hashlib,stat,tempfile
from pathlib import Path
from urllib.parse import urlsplit
LIMIT=16*1024*1024
class Stop(Exception): pass
class ReadbackRetry(Stop): pass
READ_DELAYS=(0,2,5,10)
RETRY_HTTP={401,403,404,408,425,429,500,502,503,504}
def need(ok,msg):
    if not ok: raise Stop(msg)
def sig(data):return (len(data),hashlib.sha1(data).hexdigest())
def safe(p,root):
    need(p.is_relative_to(root) and not any(q.is_symlink() for q in (p,*p.parents)), 'Unsafe path or symlink')
    return p
def read(p,root):
    """Read a stable regular file without following a swapped symlink/FIFO."""
    safe(p,root)
    rel=p.relative_to(root)
    need(bool(rel.parts),'Invalid file path')
    fds=[]
    def identity(a):
        return a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns,a.st_ctime_ns
    try:
        fd=os.open(str(root),os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        fds.append(fd)
        for part in rel.parts[:-1]:
            fd=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            fds.append(fd)
        raw=os.open(rel.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(raw,'rb') as f:
            a=os.fstat(f.fileno())
            need(stat.S_ISREG(a.st_mode) and a.st_nlink==1 and a.st_size<=LIMIT,'Invalid file size/type')
            b=f.read(LIMIT+1)
            c=os.fstat(f.fileno())
        safe(p,root)
        need(len(b)==a.st_size and identity(a)==identity(c)==identity(p.lstat()),'File changed while reading')
        return b
    finally:
        for fd in reversed(fds):os.close(fd)
def rpc(client,name,params):
    from gevent import Timeout
    from cloud_netdiag import failure_reason
    try:r=client.send_um_and_wait('Cloud.'+name+'#1',params,timeout=30)
    except InterruptedError:raise
    except (Exception,Timeout) as e:
        raise Stop('Cloud: Valve API '+name+' — '+failure_reason(e)+'.') from None
    need(r is not None,'Steam не ответил на '+name+' за 30 с')
    code=int(r.header.eresult)
    if code!=1:
        reason={3:'нет соединения',9:'файл не найден',10:'служба занята',15:'нет доступа',16:'время ожидания истекло',
                20:'служба недоступна',21:'нужен вход в Steam',25:'превышен лимит',
                29:'повторный запрос',32:'Steam не сохранил файл',44:'только чтение',
                84:'слишком много запросов, повтори позже'}
        raise Stop('%s — %s (EResult %d)'%(name,reason.get(code,'Steam отклонил запрос'),code))
    return r.body

def allowed_url(url):
    try:
        u=urlsplit(url);h=(u.hostname or '').lower();port=u.port
    except ValueError:raise Stop('Некорректный адрес хранилища Steam') from None
    need(u.scheme=='https' and port in (None,443) and u.username is None and u.password is None and not u.fragment
         and not re.search(r'[\x00-\x20\x7f\\]',url) and re.fullmatch('[a-z0-9.-]+',h),'Небезопасный адрес хранилища Steam')
    need(any(h==s or h.endswith('.'+s) for s in ('steamcloud.com','steamusercontent.com','steamcontent.com','steampowered.com','steamstatic.com','storage.googleapis.com','amazonaws.com','cloudfront.net','blob.core.windows.net')),'Неизвестный сервер хранилища Steam');return url

def storage_request(response,content_length):
    """Validate the signed HTTPS route and required headers for PUT or GET."""
    host,path=str(response.url_host),str(response.url_path)
    need(response.use_https and re.fullmatch(r'[A-Za-z0-9.-]+(?::443)?',host)
         and path.startswith('/') and not path.startswith('//'),'Неверный адрес передачи Steam')
    url=allowed_url('https://'+host+path)
    headers={};seen=set()
    for header in response.request_headers:
        key,value=str(header.name),str(header.value)
        lower=key.lower()
        need(re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+",key) and not re.search(r'[\x00-\x1f\x7f]',value)
             and lower not in seen and lower not in ('cookie','proxy-authorization','transfer-encoding','connection'),
             'Некорректные заголовки хранилища Steam')
        seen.add(lower)
        if lower=='host':need(value.lower()==host.lower(),'Сервер передачи отличается')
        if lower=='content-length':need(value==str(content_length),'Размер передачи отличается')
        headers[key]=value
    return url,headers
def methods():
    from steam.core.msg import get_um
    required={'EnumerateUserFiles':{'appid','extended_details','count','start_index'},'BeginAppUploadBatch':{'appid','machine_name','files_to_upload','files_to_delete'},'BeginHTTPUpload':{'appid','file_size','filename','file_sha','is_public','platforms_to_sync','upload_batch_id'},'CommitHTTPUpload':{'appid','transfer_succeeded','filename','file_sha'},'CompleteAppUploadBatchBlocking':{'appid','batch_id','batch_eresult'}}
    required['GetAppFileChangelist']={'appid','synced_change_number'}
    required['ClientFileDownload']={'appid','filename'}
    for name,fields in required.items():
        typ=get_um('Cloud.'+name+'#1');have=set(typ.DESCRIPTOR.fields_by_name) if typ is not None else set()
        print('Protocol '+name+': '+('PASS' if fields<=have else 'MISSING'),flush=True)
        need(fields<=have,'Installed Steam protocol lacks required method/fields: '+name)



def atomic_bytes(p,root,data,mode=0o600):
    safe(p,root);fd,tmp=tempfile.mkstemp(prefix='.cloud-',dir=str(p.parent))
    try:
        with os.fdopen(fd,'wb') as f:os.fchmod(f.fileno(),mode);f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(tmp,p)
        need(read(p,root)==data,'Verification after local write failed')
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
