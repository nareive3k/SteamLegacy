"""Verified readback and atomic create-only publication."""
import io, os, uuid, zipfile, zlib
from dataclasses import dataclass
from cloud_slot import Stop, need, sig, allowed_url, ReadbackRetry, RETRY_HTTP, rpc, storage_request
from cloud_discovery import local_rev, MAX_BYTES
from cloud_netdiag import TransportReadbackRetry, host_marker

@dataclass(frozen=True,repr=False)
class CloudDownload:
    """Resolve a current file-specific download grant without persisting it."""
    client: object
    app: int
    name: str
    listed_url: str = ""

    def request(self,expected):
        response=rpc(self.client,'ClientFileDownload',dict(appid=self.app,filename=self.name))
        need(response.appid in (0,self.app) and not response.is_explicit_delete
             and (response.raw_file_size,response.sha_file.hex())==expected,
             'Cloud: ревизия файла изменилась, повтори проверку')
        need(not response.encrypted,'Cloud: зашифрованные файлы не поддерживаются')
        return storage_request(response,0)

def verified_payload(raw,expected):
    """Raw saves may themselves be ZIPs. Unwrap only on a hash mismatch.

    A compressed Cloud transfer can contain a single zipped file. Read only
    its bytes in memory, never use archive filenames on disk. Check Steam's
    original size and SHA-1 even if the archive CRC is valid.
    """
    if sig(raw)==expected:return raw
    if raw.startswith(b'PK\x03\x04'):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                entries=archive.infolist()
                need(len(entries)==1 and entries[0].file_size==expected[0] and not entries[0].is_dir()
                     and entries[0].compress_type in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED)
                     and not entries[0].flag_bits&1,'Неподдерживаемый архив Steam Cloud')
                with archive.open(entries[0]) as stream:raw=stream.read(expected[0]+1)
        except (ValueError,RuntimeError,zipfile.BadZipFile,EOFError,zlib.error):
            raise Stop('Некорректный архив Steam Cloud') from None
    need(sig(raw)==expected,'SHA-1 или размер не совпадает')
    return raw

def fetch(http,url,expected):
    need(0<=expected[0]<=MAX_BYTES,'Недопустимый размер файла Steam Cloud')
    if not isinstance(url,CloudDownload):
        return _fetch(http,allowed_url(url),{},expected)
    target=url
    if not target.listed_url or target.listed_url.startswith('http://'):
        address,headers=target.request(expected)
        return _fetch(http,address,headers,expected)
    listed=allowed_url(target.listed_url)
    try:
        return _fetch(http,listed,{},expected)
    except TransportReadbackRetry as e:
        if e.status!=404:raise
        # The list can expose a CDN path which no longer resolves. Request
        # a file-specific grant for the original app/name and exact revision.
        # A 404 is never evidence of deletion or permission to write.
        original=str(e)
    try:
        address,headers=target.request(expected)
    except Stop as e:
        raise Stop(original+' Valve не выдала актуальную ссылку: '+str(e)) from None
    if address==listed and not headers:
        raise Stop(original+' Valve вернула ту же ссылку; файл не подтверждён.') from None
    try:
        return _fetch(http,address,headers,expected)
    except TransportReadbackRetry as e:
        # Keep retry type for existing committed-file readback polling. For a
        # missing old revision the outer engine still stops before permitting PUT.
        reason=str(e)
        e.args=(original+' Проверка по актуальной ссылке Valve: '+reason,)
        raise e from None

def _fetch(http,url,headers,expected):
    from requests.exceptions import RequestException
    received=bytearray()
    try:
        with http.get(url,headers=headers,timeout=(8,15),allow_redirects=False,stream=True) as resp:
            code=int(resp.status_code)
            if code in RETRY_HTTP:raise TransportReadbackRetry(url,status=code)
            need(code==200,'Cloud: HTTPS GET '+host_marker(url)+' — HTTP '+str(code))
            for chunk in resp.iter_content(65536):
                received.extend(chunk)
                overhead=65536 if received.startswith(b'PK\x03\x04') else 0
                need(len(received)<=expected[0]+overhead,'Файл больше ожидаемого')
    except RequestException as e:raise TransportReadbackRetry(url,error=e) from None
    return verified_payload(bytes(received),expected)

def publish(home,p,data,check):
    # Walk directories without following symlinks; hold directory descriptors until publish.
    # A hard link is an atomic create-if-absent, not a replace.
    rel=p.relative_to(home);fds=[];tmp=None
    try:
        fd=os.open(str(home),os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);fds.append(fd)
        for part in rel.parts[:-1]:
            try:n=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            except FileNotFoundError:
                try:os.mkdir(part,0o700,dir_fd=fd)
                except FileExistsError:pass
                n=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            fds.append(n);fd=n
        tmp='.sl-restore-'+uuid.uuid4().hex
        with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd),'wb') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
        check()
        a=os.fstat(fd);b=p.parent.stat()
        need((a.st_dev,a.st_ino)==(b.st_dev,b.st_ino),'Папка изменилась во время восстановления')
        need(not any(q.is_symlink() for q in (p,*p.parents)),'Небезопасный путь')
        try:os.link(tmp,p.name,src_dir_fd=fd,dst_dir_fd=fd)
        except FileExistsError:raise Stop('Локальное сохранение появилось; не перезаписываем') from None
    finally:
        if tmp is not None:
            try:os.unlink(tmp,dir_fd=fd)
            except FileNotFoundError:pass
        for f in reversed(fds):os.close(f)
    need(local_rev(p)==sig(data),'Локальная проверка не пройдена')
