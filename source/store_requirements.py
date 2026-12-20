"""Public Steam Store requirements and local hardware; never uses the Steam session."""
import json
import platform
import re
import signal
import socket
import ssl
import subprocess
import sys
import unicodedata
from decimal import Decimal
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE = 262144
MAX_PAGE = 1048576
STORE = "https://store.steampowered.com"
API_FIELDS = {'mac':'mac_requirements','windows':'pc_requirements','linux':'linux_requirements'}
TAB_TO_PLATFORM = {'mac':'mac','win':'windows','linux':'linux'}
LABELS = {
    'minimum':'Минимальные', 'recommended':'Рекомендуемые',
    'os':'ОС', 'processor':'Процессор', 'memory':'ОЗУ',
    'graphics':'Графика', 'storage':'Место на диске', 'hard drive':'Место на диске',
    'hard disk space':'Место на диске', 'network':'Сеть',
    'sound card':'Звук', 'additional notes':'Примечания',
}


def clean(text):
    return ' '.join(''.join(c if not unicodedata.category(c).startswith('C') else ' '
                            for c in text).split())


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in ('script','style') and not self.hidden:
            self.hidden = tag
        if not self.hidden and tag in ('li','br','p','div','ul','ol'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        if not self.hidden and tag in ('li','p','div','ul','ol'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r'\s+', ' ', data))


def requirement_lines(value):
    if not isinstance(value, str) or len(value) > 24576:
        return []
    parser = PlainText()
    parser.feed(value)
    parser.close()
    lines = []
    for line in ''.join(parser.parts).splitlines():
        line = clean(line)
        if not line or line.casefold().rstrip(':') in ('minimum','recommended'):
            continue
        key, colon, val = line.partition(':')
        label = LABELS.get(key.strip().lower().rstrip('*').strip())
        if label and colon:
            line = label + ': ' + val.strip()
        lines.append(line[:240])
        if len(lines) == 32:
            break
    return lines


def decode(raw, app):
    if len(raw) > MAX_RESPONSE:
        raise ValueError('oversize')
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError('invalid response')
    row = result.get(app)
    if not isinstance(row, dict) or row.get('success') is not True:
        return {'state':'unpublished'}
    data = row.get('data')
    if not isinstance(data, dict):
        raise ValueError('invalid data')
    supported = data.get('platforms')
    supported = supported if isinstance(supported,dict) else {}
    rows = {}
    for key, field in API_FIELDS.items():
        req = data.get(field)
        if isinstance(req, dict):
            levels = {k:requirement_lines(req.get(k)) for k in ('minimum','recommended')}
            if any(levels.values()):
                rows[key] = levels
    return dict(state='ok' if rows else 'unpublished', platforms=rows,
                missing=[key for key in API_FIELDS if supported.get(key) is True and key not in rows])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PlatformColumns(HTMLParser):
    """Keep each explicit Steam OS tab separate."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.tab = None
        self.column = None
        self.rows = {}
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in ('script','style') and not self.hidden:
            self.hidden = tag
        if self.hidden:
            return
        if tag == 'div':
            self.depth += 1
            attrs = dict(attrs)
            classes = set((attrs.get('class') or '').split())
            key = TAB_TO_PLATFORM.get(attrs.get('data-os'))
            if self.tab is None and key and {'game_area_sys_req','sysreq_content'} <= classes:
                self.tab = (self.depth,key)
            elif self.tab is not None and self.depth == self.tab[0]+1:
                for level, name in (('minimum','game_area_sys_req_leftCol'),
                                    ('recommended','game_area_sys_req_rightCol'),
                                    ('full','game_area_sys_req_full')):
                    if name in classes:
                        parts = self.rows.setdefault(self.tab[1],{}).setdefault(level,[])
                        self.column = (self.depth,parts)
        if self.column and tag in ('div','li','br','p','ul','ol'):
            self.column[1].append('\n')

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
            return
        if self.column and tag in ('div','li','p','ul','ol'):
            self.column[1].append('\n')
        if tag == 'div':
            if self.column and self.column[0] == self.depth:
                self.column = None
            if self.tab and self.tab[0] == self.depth:
                self.tab = None
            self.depth -= 1

    def handle_data(self, data):
        if self.column and not self.hidden:
            # Escape literal markup before feeding the isolated text to PlainText.
            from html import escape
            self.column[1].append(escape(re.sub(r'\s+', ' ', data)))

    def handle_entityref(self, name):
        if self.column and not self.hidden:
            self.column[1].append('&'+name+';')

    def handle_charref(self, name):
        self.handle_entityref('#'+name)


def decode_page(raw):
    if len(raw) > MAX_PAGE:
        raise ValueError('oversize page')
    parser = PlatformColumns()
    parser.feed(raw.decode('utf-8','replace'))
    parser.close()
    entries = {}
    for key, columns in parser.rows.items():
        levels = {level:requirement_lines(''.join(columns.get(level,[])).replace('\n','<br>'))
                  for level in ('minimum','recommended')}
        full = ''.join(columns.get('full',[]))
        # Steam also uses a full-width block for a single list (e.g. Portal 2).
        sections = {'minimum':[],'recommended':[]}
        current = 'minimum'
        for line in full.splitlines():
            heading = clean(line).casefold().rstrip(':')
            if heading in sections:
                current = heading
            else:
                sections[current].append(line)
        for level, lines in sections.items():
            if not levels[level]:
                levels[level]=requirement_lines('<br>'.join(lines))
        if any(levels.values()):
            entries[key] = levels
    return dict(state='ok' if entries else 'unpublished', platforms=entries)


def fetch_store(url, limit, content_type):
    # Use the runtime CA bundle when available, with normal hostname and TLS checks.
    try:
        import certifi
    except ImportError:
        context = ssl.create_default_context()
    else:
        context = ssl.create_default_context(cafile=certifi.where())
    opener = build_opener(NoRedirect(),HTTPSHandler(context=context))
    with opener.open(Request(url,headers={'User-Agent':'SteamLegacy/4.12',
                  'Accept':content_type,'Accept-Language':'en'}), timeout=5) as response:
        return response.read(limit+1)


def reason(error):
    e = error.reason if isinstance(error, URLError) and not isinstance(error,HTTPError) else error
    if isinstance(e, HTTPError): return 'HTTP '+str(e.code)
    if isinstance(e, ssl.SSLError): return 'TLS'
    if isinstance(e, TimeoutError): return 'тайм-аут'
    if isinstance(e, socket.gaierror): return 'DNS'
    if isinstance(e, (ValueError, RecursionError)): return 'формат ответа'
    return 'соединение'


def public_store(app, fetch=fetch_store):
    api = {}
    api_error = None
    try:
        api = decode(fetch(STORE+'/api/appdetails?appids='+app+'&l=english',MAX_RESPONSE,'application/json'),app)
        if api['state']=='ok' and not api.get('missing'):
            return dict(api,source='api')
    except (OSError,ValueError,RecursionError) as e:
        api_error=reason(e)
    try:
        page = decode_page(fetch(STORE+'/app/'+app+'/?l=english',MAX_PAGE,'text/html'))
        combined = dict(page.get('platforms',{}), **api.get('platforms',{}))
        if combined:
            return dict(state='ok',platforms=combined,source='mixed' if api.get('platforms') else 'page')
        if api:
            return api
        return dict(state='error',detail=api_error or 'нет данных')
    except (OSError,ValueError,RecursionError) as e:
        if api:
            return api
        return dict(state='error',detail='API: '+(api_error or 'нет данных')+'; страница: '+reason(e))


def system_output(*args, timeout=2):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              timeout=timeout, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return b''


def local_hardware():
    if sys.platform != 'darwin':
        return {}
    ram = system_output('/usr/sbin/sysctl','-n','hw.memsize').strip()
    cpu = system_output('/usr/sbin/sysctl','-n','machdep.cpu.brand_string').decode('utf-8','replace')
    gpu = []
    raw = system_output('/usr/sbin/system_profiler','-xml','SPDisplaysDataType','-detailLevel','mini',timeout=4)
    if raw:
        import plistlib
        try:
            for group in plistlib.loads(raw):
                for item in group.get('_items',[]):
                    name = item.get('sppci_model') or item.get('_name')
                    if isinstance(name,str) and clean(name):
                        gpu.append(clean(name)[:100])
        except (ValueError, AttributeError, TypeError, plistlib.InvalidFileException):
            pass
    return dict(os=platform.mac_ver()[0], cpu=clean(cpu)[:160],
                gpu=', '.join(dict.fromkeys(gpu))[:240], ram=int(ram) if ram.isdigit() and len(ram)<18 else 0)


def ram_check(lines, available):
    """Only compare an unambiguous numerical RAM requirement; never guess CPU/GPU parity."""
    ram = [line for line in lines if line.startswith('ОЗУ:')]
    if len(ram) != 1 or type(available) is not int or available <= 0:
        return ''
    match = re.fullmatch(r'ОЗУ:\s*(\d{1,5}(?:[.,]\d{1,2})?)\s*(GB|MB|GiB|MiB|ГБ|МБ)(?:\s+(?:RAM|ОЗУ))?',
                         ram[0], re.IGNORECASE)
    if not match:
        return ''
    units = match[2].casefold()
    need = Decimal(match[1].replace(',','.')) * (1024**3 if units in ('gb','gib','гб') else 1024**2)
    return ('ОЗУ: по объёму хватает.' if available >= need else 'ОЗУ: ниже опубликованного объёма.')


def report(app, fetch=public_store, hardware=local_hardware):
    if not re.fullmatch(r'[1-9][0-9]{0,9}', app) or int(app)>4294967295:
        raise ValueError('invalid appid')
    local = hardware()
    try:
        row = fetch(app)
    except (OSError, ValueError, RecursionError):
        row = {'state':'error'}
    mac = row.get('platforms',{}).get('mac',{})
    min_ram = ram_check(mac.get('minimum',[]), local.get('ram'))
    rec_ram = ram_check(mac.get('recommended',[]), local.get('ram'))
    return dict(row, app=app, local=local, min_ram=min_ram, rec_ram=rec_ram)


if __name__ == '__main__':
    signal.alarm(22)
    print(json.dumps(report(sys.argv[1]), ensure_ascii=False))
