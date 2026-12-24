#!/bin/bash
# Read-only public endpoint connectivity check. Never performs a Cloud operation.
set -u
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
ROOT="$HOME/Applications/SteamLegacy.app/Contents/Resources"
PY="$HOME/SteamDownloader311/bin/python"
if [[ -f "$ROOT/runtime-python.txt" && ! -L "$ROOT/runtime-python.txt" ]]; then
    IFS= read -r candidate < "$ROOT/runtime-python.txt" || true
    if [[ "${candidate:-}" = /* && -x "$candidate" ]]; then PY="$candidate"; fi
fi
printf '\nSteamLegacy — проверка соединения Cloud\nТолько DNS/TCP/TLS/HTTPS HEAD. Сейвы, аккаунт, Steam и журнал отправки не меняются.\n\n'
if [[ ! -x "$PY" ]]; then
    printf 'Python SteamLegacy не найден; проверяем прежний публичный Azure-узел только через системный curl.\n'
    result=$(/usr/bin/curl -q -I -s -o /dev/null -w '%{http_code}' --connect-timeout 6 --max-time 12 --proto '=https' --tlsv1.2 --noproxy '*' 'https://steamcloudsweden.blob.core.windows.net/' 2>/dev/null)
    code=$?
    printf 'curl: HTTP %s, код выхода %s\n' "${result:-000}" "$code"
else
"$PY" -E -s -B - <<'PY'
import os, re, sys, stat, json, ssl, socket, errno, subprocess
from pathlib import Path
DEFAULT='steamcloudsweden.blob.core.windows.net'
# Match only public Steam-branded Azure storage account hostnames. No paths,
# signed URL query parameters, arbitrary third-party hosts or raw logs leave here.
HOST_RE=re.compile(rb'(?<![A-Za-z0-9.-])(steamcloud[a-z0-9-]{0,40}\.blob\.core\.windows\.net)(?![A-Za-z0-9.-])',re.I)
MARKER_RE=re.compile(rb'HTTPS (GET|PUT) \[host=([a-z0-9.-]{1,253})\]')
PUBLIC_SUFFIXES=('steamcloud.com','steamusercontent.com','steamcontent.com','steampowered.com','steamstatic.com','storage.googleapis.com','amazonaws.com','cloudfront.net','blob.core.windows.net')

def bounded_log(path):
    try:
        if path.is_symlink():return b''
        fd=os.open(str(path),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            s=os.fstat(fd)
            if not stat.S_ISREG(s.st_mode):return b''
            os.lseek(fd,max(0,s.st_size-256*1024),os.SEEK_SET)
            return os.read(fd,256*1024)
        finally:os.close(fd)
    except (OSError,ValueError,UnicodeError):return b''

def valid_public_host(host):
    if not any(host==suffix or host.endswith('.'+suffix) for suffix in PUBLIC_SUFFIXES):return False
    return all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) and len(label)<=40 and
               not (len(label)>=24 and re.fullmatch('[a-f0-9]+',label)) for label in host.split('.'))

def last_host(path):
    hits=HOST_RE.findall(bounded_log(path))
    return hits[-1].decode('ascii').lower() if hits else None

def last_marker(path):
    for stage,raw in reversed(MARKER_RE.findall(bounded_log(path))):
        host=raw.decode('ascii')
        if valid_public_host(host):return stage.decode('ascii'),host
    return None

def choose_host(home):
    runtime=home/'Library/Application Support/SteamLegacy/runtime.log'
    marker=last_marker(runtime)
    if marker:
        stage,host=marker
        return host,'последняя ошибка HTTPS '+stage+' из SteamLegacy (адрес новой отправки может отличаться)'
    for path in (runtime,home/'Library/Application Support/Steam/logs/cloud_log.txt'):
        host=last_host(path)
        if host:return host,'найден в локальном журнале (исторический, не доказано что текущий)'
    return DEFAULT,'узел из прошлой диагностики (текущий адрес отправки не известен)'

def reason(exc):
    pending=[exc];seen=set();nodes=[]
    while pending and len(seen)<24:
        node=pending.pop()
        if not isinstance(node,BaseException) or id(node) in seen:continue
        seen.add(id(node));nodes.append(node)
        pending.extend((node.__cause__,node.__context__,getattr(node,'reason',None),getattr(node,'original_error',None)))
        pending.extend(x for x in node.args[:12] if isinstance(x,BaseException))
    if any(isinstance(n,ssl.SSLCertVerificationError) for n in nodes):return 'проверка сертификата не пройдена'
    if any(isinstance(n,ssl.SSLError) or type(n).__name__=='SSLError' for n in nodes):return 'ошибка TLS'
    if any(isinstance(n,socket.gaierror) or type(n).__name__=='NameResolutionError' for n in nodes):return 'DNS'
    if any(isinstance(n,ConnectionResetError) or isinstance(n,OSError) and n.errno==errno.ECONNRESET for n in nodes):return 'соединение сброшено'
    if any(isinstance(n,ConnectionRefusedError) or isinstance(n,OSError) and n.errno==errno.ECONNREFUSED for n in nodes):return 'соединение отклонено'
    if any(isinstance(n,(TimeoutError,subprocess.TimeoutExpired)) or type(n).__name__ in ('ConnectTimeout','ReadTimeout','ReadTimeoutError') for n in nodes):return 'тайм-аут'
    return 'соединение не подтверждено'

def resolve(host):
    child='import socket,sys,json; print(json.dumps(socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)))'
    try:
        r=subprocess.run([sys.executable,'-E','-s','-B','-c',child,host],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,check=True)
        return json.loads(r.stdout)
    except (OSError,ValueError,subprocess.SubprocessError):return []

def tcp_tls(host,rows,context):
    byfamily={}
    for fam,kind,proto,_,addr in rows:
        if fam in (socket.AF_INET,socket.AF_INET6):byfamily.setdefault(fam,tuple(addr))
    for fam,label in ((socket.AF_INET,'IPv4'),(socket.AF_INET6,'IPv6')):
        if fam not in byfamily:
            print(label+': адрес не получен',flush=True);continue
        s=None
        try:
            s=socket.socket(fam,socket.SOCK_STREAM);s.settimeout(6)
            s.connect(byfamily[fam])
            print(label+' TCP 443: OK',flush=True)
        except OSError as e:
            if s:s.close()
            print(label+' TCP 443: '+reason(e),flush=True);continue
        if context is None:
            s.close();print(label+' TLS: среда проверки сертификата недоступна',flush=True);continue
        try:
            with context.wrap_socket(s,server_hostname=host) as t:
                print(label+' TLS: OK ('+str(t.version())+')',flush=True)
        except (OSError,ValueError) as e:
            s.close();print(label+' TLS: '+reason(e),flush=True)

def head_python(host):
    try:
        import requests
    except ImportError:
        print('Python HTTPS HEAD: requests недоступен');return
    try:
        with requests.Session() as session:
            session.trust_env=False
            with session.head('https://'+host+'/',timeout=(6,8),allow_redirects=False,verify=True,stream=True) as response:
                print('Python HTTPS HEAD: HTTP '+str(int(response.status_code)),flush=True)
    except (requests.RequestException,OSError,ValueError) as e:
        print('Python HTTPS HEAD: '+reason(e),flush=True)

def head_curl(host):
    try:
        cmd=['/usr/bin/curl','-q','-I','-s','-o','/dev/null','-w','%{http_code}','--connect-timeout','6','--max-time','12',
             '--proto','=https','--tlsv1.2','--noproxy','*','https://'+host+'/']
        result=subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=14)
        status=result.stdout.decode('ascii','ignore').strip()
        if not re.fullmatch(r'[0-9]{3}',status):status='000'
        labels={6:'DNS',7:'TCP',28:'тайм-аут',35:'TLS',56:'соединение при получении',60:'сертификат'}
        print('Системный curl HEAD: HTTP '+status+'; '+('OK' if result.returncode==0 else labels.get(result.returncode,'ошибка')+' (код '+str(result.returncode)+')'))
    except (OSError,subprocess.SubprocessError):
        print('Системный curl HEAD: не завершён')

def main():
    host,source=choose_host(Path.home())
    print('Публичный хост: '+host+'\nИсточник: '+source,flush=True)
    print('Python '+'.'.join(map(str,sys.version_info[:3]))+'; '+ssl.OPENSSL_VERSION,flush=True)
    rows=resolve(host)
    print('DNS: '+('OK' if rows else 'не подтверждено'),flush=True)
    context=None
    try:
        import requests
        context=ssl.create_default_context(cafile=requests.certs.where())
        context.minimum_version=ssl.TLSVersion.TLSv1_2
    except (ImportError,OSError,ValueError,AttributeError):pass
    if rows:tcp_tls(host,rows,context)
    head_python(host);head_curl(host)
    print('\nHTTP 400/403/404/405 на публичном корне допустим: сервер ответил. HEAD не проверяет разрешение на PUT и не доказывает успешную синхронизацию.')

if __name__=='__main__':main()
PY
fi
printf '\nПришли скрин только этого окна. Никаких логов, токенов или сейвов.\n'
printf 'Нажми Enter, чтобы закрыть диагностику. '
IFS= read -r _ || true
