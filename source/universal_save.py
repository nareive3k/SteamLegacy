"""Bounded Ludusavi manifest adapter; no game-specific profiles or blind writes.
Explicit save rules with a unique macOS Steam directory.
The catalogue suggests a location; the existing reviewed plan authorizes writes.
"""
import fnmatch,json,re,time
from pathlib import Path
from cloud_slot import Stop,need,safe,atomic_bytes
from cloud_discovery import parts

URL='https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml'
MAX_CATALOG=48*1024*1024
MAX_INDEX=12*1024*1024
TTL=7*86400
MAX_RULES=128

def parse(raw):
    import yaml
    need(len(raw)<=MAX_CATALOG,'База путей слишком велика')
    # Reject aliases and anchors, which can create cyclic or expanded structures.
    loader=getattr(yaml,'CSafeLoader',yaml.SafeLoader)
    for token in yaml.scan(raw,Loader=loader):
        need(not isinstance(token,(yaml.tokens.AliasToken,yaml.tokens.AnchorToken)), 'Неподдерживаемые ссылки YAML')
    d=yaml.load(raw,Loader=loader)
    need(isinstance(d,dict),'Неверный формат базы путей')
    return d

def matches(rule):
    if not isinstance(rule,dict) or not isinstance(rule.get('tags'),list) or 'save' not in rule['tags']:return False
    when=rule.get('when',[])
    if not isinstance(when,list):return False
    return not when or any(isinstance(w,dict) and set(w)<={'os','store'} and w.get('os','mac')=='mac' and w.get('store','steam')=='steam' for w in when)

def index(d):
    out={};ambiguous=set()
    for name,row in d.items():
        if not isinstance(row,dict):continue
        steam=row.get('steam')
        if not isinstance(steam,dict) or type(steam.get('id')) is not int or steam['id']<=0:continue
        key=str(steam['id']);files=row.get('files',{})
        if not isinstance(files,dict):continue
        paths=sorted(p for p,r in files.items() if isinstance(p,str) and len(p)<=1024 and matches(r))
        if key in out:ambiguous.add(key)
        out[key]=paths if len(paths)<=MAX_RULES else []
    for k in ambiguous:out[k]=[]
    return out

def manifest_index(raw,chunk_size=256*1024):
    """Bound peak memory when indexing the multi-megabyte Ludusavi catalogue.

    Slice only at parser-confirmed game keys in the block-style manifest.
    No aliases or anchors may carry state between chunks. Keep duplicate
    AppIDs ambiguous even if different chunks contain their declarations.
    """
    import yaml
    need(len(raw)<=MAX_CATALOG,'База путей слишком велика')
    if len(raw)<=chunk_size:return index(parse(bytes(raw)))
    loader=getattr(yaml,'CSafeLoader',yaml.SafeLoader)
    text=raw.decode('utf-8-sig')
    start=depth=documents=0
    expect_key=True
    result={}

    def consume(end):
        nonlocal start
        need(end-start<=4*1024*1024,'Слишком большая запись в базе путей')
        data=yaml.load(text[start:end],Loader=loader)
        need(isinstance(data,dict),'Неверный формат базы путей')
        for app,paths in index(data).items():
            result[app]=[] if app in result else paths
        start=end

    for event in yaml.parse(text,Loader=loader):
        need(not getattr(event,'anchor',None),'Неподдерживаемые ссылки YAML')
        if isinstance(event,yaml.events.DocumentStartEvent):
            documents+=1
            need(documents==1,'Неоднозначный формат базы путей')
        elif isinstance(event,yaml.events.CollectionStartEvent):
            if depth==0:
                need(isinstance(event,yaml.events.MappingStartEvent) and not event.flow_style,'Неверный формат базы путей')
            elif depth==1:
                need(not expect_key,'Неподдерживаемое имя игры')
                expect_key=True
            depth+=1
            need(depth<=64,'Слишком глубокая вложенность YAML')
        elif isinstance(event,yaml.events.CollectionEndEvent):
            depth-=1
        elif isinstance(event,yaml.events.ScalarEvent) and depth==1:
            if expect_key:
                mark=event.start_mark
                need(mark.column==0,'Неверное имя игры в базе путей')
                if mark.index-start>=chunk_size:consume(mark.index)
            expect_key=not expect_key
    consume(len(text))
    return result

def load(root,now=None):
    """Fetch independently of the Steam HTTP session; no account or AppID sent."""
    import requests
    now=time.time() if now is None else now
    cache=safe(root/'SavePathCatalog.json',root);old=None
    if cache.is_file() and cache.stat().st_size<=MAX_INDEX:
        try:
            x=json.loads(cache.read_text())
            if x.get('schema')==1 and isinstance(x.get('index'),dict) and isinstance(x.get('updated'),(int,float)):old=x
        except (ValueError,OSError,AttributeError):pass
    if old and 0<=now-old['updated']<TTL:return old['index']
    headers={'Accept':'text/plain','User-Agent':'SteamLegacy/0.6'}
    if old and isinstance(old.get('etag'),str) and len(old['etag'])<512 and not re.search(r'[\r\n]',old['etag']):headers['If-None-Match']=old['etag']
    try:
        with requests.Session() as session:
            session.trust_env=False
            with session.get(URL,headers=headers,timeout=(8,30),allow_redirects=False,stream=True) as resp:
                if resp.status_code==304 and old:
                    result=dict(old,updated=now)
                else:
                    need(resp.status_code==200,'База путей недоступна')
                    raw=bytearray()
                    for chunk in resp.iter_content(65536):
                        raw.extend(chunk);need(len(raw)<=MAX_CATALOG,'База путей слишком велика')
                    result=dict(schema=1,updated=now,etag=resp.headers.get('ETag',''),index=manifest_index(raw))
                    need(bool(result['index']),'База путей пуста')
        data=json.dumps(result,ensure_ascii=False,separators=(',',':')).encode();need(len(data)<=MAX_INDEX,'Индекс слишком велик')
        atomic_bytes(cache,root,data);return result['index']
    except Exception as e:
        if old:return old['index']
        raise Stop('База путей недоступна или не прошла проверку: '+type(e).__name__) from None

def location(pattern,folder,home):
    # A fixed save directory, optionally with a recursive filename mask.
    # No wildcard parent directories, account guesses or arbitrary home roots.
    if pattern.startswith('<base>/'):base=folder;raw=pattern[7:]
    elif pattern.startswith('<home>/'):base=home;raw=pattern[7:]
    else:return None
    if not raw or '%' in raw or '{' in raw or '}' in raw or len(raw)>1024 or any(x in raw for x in ('<','>','\\',':','\x00','[' ,']')):return None
    rel=raw.rstrip('/').split('/')
    if any(not x or x in ('.','..') or x.startswith('.') or any(ord(c)<32 for c in x) for x in rel):return None
    recursive=(len(rel)>=3 and rel[-2]=='**')
    if recursive:
        if rel[-1] in ('*','**','*.*','?') or not Path(rel[-1]).suffix:return None
        rel=rel[:-2]+[rel[-1]]
    if any('*' in x or '?' in x for x in rel[:-1]) or '**' in rel[-1]:return None
    if base==home:
        # Only a dedicated application/documents subdirectory, not shared roots.
        prefix=('Library','Application Support') if rel[:2]==['Library','Application Support'] else ('Documents',) if rel[0]=='Documents' else ()
        if not prefix or len(rel)<len(prefix)+1:return None
        if len(rel)==len(prefix)+1 and ('*' in rel[-1] or '?' in rel[-1] or Path(rel[-1]).suffix):return None
    last=rel[-1]
    if '*' in last or '?' in last or Path(last).suffix:
        directory=base.joinpath(*rel[:-1]);mask=last
    else:directory=base.joinpath(*rel);mask='**'
    if recursive:mask='**/'+mask
    if directory in (folder,home,home/'Documents',home/'Library/Application Support'):return None
    # Never use SteamLegacy/Steam's own state as a game's save directory.
    if base==home and [x.casefold() for x in rel[:3]] in (['library','application support','steamlegacy'],['library','application support','steam']):return None
    safe(directory,home)
    if directory.exists() and not directory.is_dir():return None
    return directory,mask

def matches_mask(name,mask):
    """Match path segments, keeping ordinary filename globs in their own directory."""
    if mask=='**':return True
    if mask.endswith('/**'):return name.startswith(mask[:-2])
    if mask.startswith('**/') and '/' not in mask[3:]:
        return fnmatch.fnmatchcase(name.rsplit('/',1)[-1],mask[3:])
    path=name.split('/');pattern=mask.split('/')
    return len(path)==len(pattern) and all(fnmatch.fnmatchcase(x,m) for x,m in zip(path,pattern))


def locations(catalog,app,folder,home):
    """Supported primary directories and their save masks. Never guess a placeholder."""
    rules=catalog.get(str(app),[])
    if not isinstance(rules,list) or len(rules)>MAX_RULES:return {}
    result={}
    for pattern in rules:
        if not isinstance(pattern,str):return {}
        hit=location(pattern,folder,home)
        if hit is not None:
            directory,mask=hit
            result.setdefault(directory,set()).add(mask)
    return result


def resolve(catalog,app,folder,home,names,review=False):
    """Keep the two-name threshold for inferred candidates. In explicit review,
    a unique app-specific rule may also identify a single file or an empty store.
    """
    names=set(names)
    if not review and len(names)<2:return None
    dirs=locations(catalog,app,folder,home)
    matched={}
    for directory,masks in dirs.items():
        subset=frozenset(n for n in names if any(matches_mask(n,m) for m in masks))
        if subset or not names:matched[directory]=subset
    if len(matched)!=1:return None
    directory,subset=next(iter(matched.items()))
    if not review and len(subset)<2:return None
    return directory,subset


def candidate(catalog,app,folder,home,names):
    result=resolve(catalog,app,folder,home,names)
    return result[0] if result else None


def remote_masks(catalog,app):
    """App-scoped Remote Storage rules. Directory rules include descendants."""
    app=str(app)
    if not re.fullmatch(r'[1-9][0-9]{0,9}',app):return []
    rules=catalog.get(app,[])
    if not isinstance(rules,list) or len(rules)>MAX_RULES:return []
    prefix='<root>/userdata/<storeUserId>/'+app+'/remote'
    masks=set()
    for rule in rules:
        if not isinstance(rule,str):continue
        if rule.rstrip('/')==prefix:
            masks.add('**')
            continue
        if not rule.startswith(prefix+'/'):continue
        try:items=parts(rule[len(prefix)+1:].rstrip('/'))
        except ValueError:continue
        if any(not re.fullmatch(r'[\w .?()\-\*]{1,180}',x) or x.startswith('.') or '**' in x for x in items):continue
        if any('*' in x or '?' in x for x in items[:-1]):continue
        mask='/'.join(items)
        masks.add(mask)
        if not Path(mask).suffix and not any(x in mask for x in '*?'):
            # An extensionless terminal can denote a file or a directory.
            masks.add(mask+'/**')
    return sorted(masks)
