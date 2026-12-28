"""Fixed transport diagnostics. Never include a URL, response or exception text."""
import errno, re, socket, ssl
from urllib.parse import urlsplit
from cloud_slot import allowed_url, ReadbackRetry

def failure_reason(error):
    seen=set();pending=[error];nodes=[]
    while pending and len(seen)<24:
        node=pending.pop()
        if not isinstance(node,BaseException) or id(node) in seen:continue
        seen.add(id(node));nodes.append(node)
        pending.extend((node.__cause__,node.__context__,getattr(node,'reason',None),getattr(node,'original_error',None)))
        pending.extend(x for x in node.args[:12] if isinstance(x,BaseException))
    def has(*types):return any(isinstance(x,types) for x in nodes)
    def named(*names):return any(type(x).__name__ in names for x in nodes)
    def is_errno(*values):return any(isinstance(x,OSError) and x.errno in values for x in nodes)
    if has(ssl.SSLCertVerificationError):return 'проверка сертификата не пройдена'
    if named('ProxyError'):return 'не удалось подключиться через системный прокси'
    if has(ssl.SSLError) or named('SSLError'):return 'ошибка TLS'
    if has(socket.gaierror) or named('NameResolutionError'):return 'не удалось разрешить имя сервера (DNS)'
    if named('ConnectTimeout'):return 'истекло время подключения'
    if named('ReadTimeout','ReadTimeoutError'):return 'истекло время ожидания ответа'
    if has(ConnectionRefusedError) or is_errno(errno.ECONNREFUSED):return 'соединение отклонено'
    if has(ConnectionResetError) or is_errno(errno.ECONNRESET):return 'соединение сброшено'
    if has(BrokenPipeError) or is_errno(errno.EPIPE):return 'соединение оборвалось при отправке'
    if named('ConnectTimeoutError','Timeout') or has(TimeoutError):return 'истекло время ожидания соединения'
    return 'причина сбоя соединения не определена'

def public_host(url):
    """Only DNS hostname from a fully validated HTTPS storage route."""
    try:host=urlsplit(allowed_url(url)).hostname or ''
    except Exception:return None
    if len(host)>253:return None
    labels=host.split('.')
    if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) for label in labels):return None
    # Do not expose unusual long or opaque token-like DNS labels. Normal
    # Steam regional storage and CDN names are public routing information.
    if any(len(label)>40 or (len(label)>=24 and re.fullmatch('[a-f0-9]+',label)) for label in labels):return None
    return host

def host_marker(url):
    host=public_host(url)
    return '[host='+host+']' if host else '[host=не отображается]'

class TransportReadbackRetry(ReadbackRetry):
    """A read-only status generated solely from safe fixed labels."""
    def __init__(self,url,error=None,status=None):
        self.status=status
        reason=('HTTP '+str(status)) if isinstance(status,int) and 100<=status<=599 else failure_reason(error)
        super().__init__('Cloud: HTTPS GET '+host_marker(url)+' — '+reason+'.')
