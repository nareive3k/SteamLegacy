"""Cloud-only HTTPS routing via the current macOS CFNetwork system selection."""
import ipaddress
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
from cloud_slot import Stop, allowed_url
from cloud_netdiag import failure_reason

HELPER=Path(__file__).with_name('sl-cloud-proxy')
LABELS={'direct':'прямое соединение (системный маршрут)',
        'connect':'системный HTTPS CONNECT прокси',
        'unsupported-auth':'системный прокси требует отдельной авторизации',
        'unsupported-socks':'системный SOCKS-прокси не поддерживается этой сборкой',
        'unsupported-pac':'системный PAC/автонастройка прокси не поддерживается этой сборкой',
        'unsupported':'системный тип прокси не поддерживается'}

def proxy_endpoint(host,port):
    if not isinstance(host,str) or not 1<=len(host)<=253 or type(port) is not int or not 1<=port<=65535:
        raise Stop('Cloud: некорректный системный прокси. Запрос не выполнен.')
    try:addr=ipaddress.ip_address(host)
    except ValueError:
        if not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?',x) for x in host.rstrip('.').split('.')):
            raise Stop('Cloud: некорректный системный прокси. Запрос не выполнен.') from None
        address=host
    else:
        address='['+str(addr)+']' if addr.version==6 else str(addr)
    return 'http://'+address+':'+str(port)

def route(url):
    host=urlsplit(allowed_url(url)).hostname
    try:
        # Only the public original hostname is passed to CFNetwork.
        result=subprocess.run([str(HELPER),host],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5,check=True)
        if len(result.stdout)>4096:raise ValueError('invalid route')
        row=json.loads(result.stdout)
        if not isinstance(row,dict):raise ValueError('invalid route')
    except (OSError,ValueError,subprocess.SubprocessError):
        raise Stop('Cloud: не удалось определить системный прокси. Запрос не выполнен.') from None
    mode=row.get('mode')
    if mode=='direct' and set(row)=={'mode'}:return mode,{}
    if mode=='connect' and set(row)=={'mode','host','port'}:
        return mode,{'https':proxy_endpoint(row['host'],row['port'])}
    raise Stop('Cloud: '+LABELS.get(mode,'неизвестный системный маршрут')+'. Запрос не выполнен; прямого обхода нет.')

class CloudHTTPS:
    def __init__(self,session,notify=lambda _:None):
        self.session=session
        session.trust_env=False
        self.notify=notify
        self.last=None
    def _request(self,method,url,**kwargs):
        mode,proxies=route(url)
        if mode!=self.last:
            self.notify('Cloud: '+LABELS[mode]+'.')
            self.last=mode
        # The target, TLS verification and no-redirect requirement cannot be
        # replaced by system proxy settings or environment variables.
        kwargs.update(proxies=proxies,verify=True,allow_redirects=False)
        return getattr(self.session,method)(url,**kwargs)
    def get(self,url,**kwargs):return self._request('get',url,**kwargs)
    def put(self,url,**kwargs):return self._request('put',url,**kwargs)
    def head(self,url,**kwargs):return self._request('head',url,**kwargs)

def diagnostic():
    import requests
    print('SteamLegacy 6086: проверка HTTPS через текущий системный маршрут.')
    print('Проверяются только публичные корни; данные Steam не читаются.')
    for host in ('cdn.steamusercontent.com','steamcloudsweden.blob.core.windows.net'):
        print('\n'+host,flush=True)
        try:
            with requests.Session() as session:
                http=CloudHTTPS(session,print)
                with http.head('https://'+host+'/',timeout=(8,12),stream=True) as response:
                    print('HTTPS HEAD: HTTP '+str(int(response.status_code)))
        except Stop as e:print(str(e))
        except requests.RequestException as e:print('HTTPS HEAD: '+failure_reason(e)+'. HTTP-ответ не получен.')
        except Exception:print('HTTPS HEAD: проверка не завершена.')
    print('\nНастройки системы не изменены; результат не означает доступ к аккаунту или сохранениям.')
if __name__=='__main__':diagnostic()
