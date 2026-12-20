from __future__ import print_function
import os, sys, re, hashlib, tempfile, shutil, stat
REG=[('Registry/HKCU/Software/Valve/Steam/GPUAccelWebViewsV3','1'),('Registry/HKCU/Software/Valve/Steam/SmoothScrollWebViews','0')]
USER=[('UserLocalConfigStore/LibraryDisableCommunityContent','1'),('UserLocalConfigStore/LibraryDisplaySize','1'),('UserLocalConfigStore/LibraryLowBandwidthMode','1'),('UserLocalConfigStore/LibraryLowPerfMode','1'),('UserLocalConfigStore/Software/Valve/Steam/SmallMode','1'),('UserLocalConfigStore/news/NotifyAvailableGames','0'),('UserLocalConfigStore/streaming_v2/EnableStreaming','0'),('UserLocalConfigStore/system/EnableGameOverlay','0')]
TOKEN=re.compile(r'\s+|//[^\r\n]*|"(?:\\[\s\S]|[^"\\])*"|[{}]|[^\s{}"]+')
LIMIT=32*1024*1024
class Stop(Exception): pass

def digest(b): return hashlib.sha256(b).hexdigest()
def read(path):
    if not os.path.isfile(path): raise Stop('file missing')
    with open(path,'rb') as f: b=f.read(LIMIT+1)
    if len(b)>LIMIT: raise Stop('file too large')
    return b


# Tuple paths avoid conflating literal slashes inside unrelated VDF keys.
def scan(s):
    nodes={}; stack=[]; pending=None; pos=0
    while pos<len(s):
        m=TOKEN.match(s,pos)
        if m is None: raise Stop('invalid token')
        pos=m.end(); t=m.group(0)
        if t.isspace() or t.startswith('//'): continue
        if t=='{':
            if pending is None or len(stack)>=128: raise Stop('invalid block')
            path=tuple(x.lower() for x in stack+[pending]); pending=None
            if path in nodes: raise Stop('duplicate block/key')
            stack.append(path[-1]); nodes[path]=('block',None,None)
        elif t=='}':
            if pending is not None or not stack: raise Stop('invalid close')
            path=tuple(stack); nodes[path]=('block',m.start(),None); stack.pop()
        else:
            if t.startswith('[') or t.startswith('#'): raise Stop('conditional/directive unsupported')
            val=t[1:-1] if t.startswith('"') else t
            if pending is None: pending=val
            else:
                path=tuple(stack+[pending.lower()]); pending=None
                if path in nodes: raise Stop('duplicate block/key')
                a,b=m.span()
                if t.startswith('"'): a+=1; b-=1
                nodes[path]=('value',a,b)
    if stack or pending is not None: raise Stop('incomplete VDF')
    return nodes

def transform(raw,targets):
    bom=b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
    s=raw.decode('utf-8-sig','strict'); count=0; inserted=0
    if bom+s.encode('utf-8')!=raw: raise Stop('encoding mismatch')
    nl='\r\n' if '\r\n' in s else '\n'
    for key,want in targets:
        names=key.split('/'); path=tuple(x.lower() for x in names); nodes=scan(s)
        if nodes.get(path[:1],('missing',))[0]!='block': raise Stop('missing or invalid root')
        for i in range(1,len(path)):
            if path[:i] in nodes and nodes[path[:i]][0]!='block': raise Stop('scalar parent')
        if path in nodes:
            typ,a,b=nodes[path]
            if typ!='value': raise Stop('unexpected value')
            if key=='UserRoamingConfigStore/Software/Valve/Steam/SteamDefaultDialog' and want=='#app_games':
                if not re.match(r'^#(?:app_|steam_menu_)[A-Za-z0-9_]+$',s[a:b]): raise Stop('unexpected startup dialog')
            elif s[a:b] not in ('0','1','2','3','4'): raise Stop('unexpected value')
            if s[a:b]!=want: s=s[:a]+want+s[b:]; count+=1
        else:
            i=len(path)-1
            while path[:i] not in nodes: i-=1
            typ,a,_=nodes[path[:i]]
            if typ!='block': raise Stop('invalid parent')
            frag='"%s"\t"%s"'%(names[-1],want)
            for name in reversed(names[i:-1]): frag='"%s"%s{%s%s%s}'%(name,nl,nl,frag,nl)
            s=s[:a]+nl+frag+nl+s[a:]; inserted+=1
    nodes=scan(s)
    for key,want in targets:
        typ,a,b=nodes[tuple(x.lower() for x in key.split('/'))]
        if typ!='value' or s[a:b]!=want: raise Stop('verification failed')
    return bom+s.encode('utf-8'),count,inserted


import platform, glob, json
BUILD='1726604483'
BINARY_HASH='68cd9fc94fa4ac301a723ac9cafe29da7689eb10d69635eecae7edcd7dc67d0b'
MANIFEST_HASH='6a8bc7d52f1c2aa5a1c26cd3cf841a9f1493a0ebeedb47d52465e482f88e40d2'

# The native updater can publish the pinned manifest under either official name.
MANIFEST_FILES=('steam_client_signed_osx.manifest','steam_client_osx.manifest')

def installed_manifest(inner):
    paths=[os.path.join(inner,'package',n) for n in MANIFEST_FILES]
    present=[p for p in paths if os.path.lexists(p)]
    if not present: return None
    if any(os.path.islink(p) or not os.path.isfile(p) for p in present): raise Stop('unsafe manifest')
    raw=read(present[0])
    if any(read(p)!=raw for p in present[1:]): raise Stop('conflicting installed manifests')
    return raw

def package_proof(binary_digest, raw, cache=None):
    """Return the verified plain Valve ZIP name containing these exact executable bytes.
    No trust in a locally recorded digest; the manifest is pinned in code.
    Compatible with the system Python 2.7 preflight as well as Python 3.
    """
    import zipfile
    if raw is None or digest(raw)!=MANIFEST_HASH: return None
    if cache is None: cache=os.path.expanduser('~/Library/Application Support/SteamLegacy/Runtime/SteamPackages-'+BUILD)
    try:
        text=raw.decode('utf-8-sig'); nodes=scan(text)
        def val(key):
            n=nodes.get(key)
            return text[n[1]:n[2]] if n and n[0]=='value' else None
        if val(('osx','version'))!=BUILD: return None
        if os.path.islink(cache) or not os.path.isdir(cache): return None
        for key in sorted(nodes):
            if len(key)!=3 or key[0]!='osx' or key[2]!='file': continue
            name=val(key)
            if not name or not re.match(r'^steam_osx[A-Za-z0-9_-]*\.zip\.[a-f0-9]{40}\Z',name): continue
            checksum=val(key[:-1]+('sha2',)); size=val(key[:-1]+('size',))
            if not checksum or not re.match(r'^[a-f0-9]{64}\Z',checksum) or not size or not size.isdigit() or not 0<int(size)<=128*1024*1024: continue
            path=os.path.join(cache,name)
            if os.path.islink(path) or not os.path.isfile(path): continue
            # Hash and parse the same immutable in-memory bytes; no TOCTOU between verification and ZIP access.
            with open(path,'rb') as f: package=f.read(int(size)+1)
            if len(package)!=int(size) or digest(package)!=checksum: continue
            import io
            with zipfile.ZipFile(io.BytesIO(package)) as z:
                members=[m for m in z.infolist() if m.filename in ('steam_osx','Steam.app/Contents/MacOS/steam_osx','Contents/MacOS/steam_osx')]
                if len(members)!=1: continue
                m=members[0]; kind=stat.S_IFMT(m.external_attr >> 16)
                if kind not in (0,stat.S_IFREG) or not 0<m.file_size<=LIMIT: continue
                if digest(z.read(m))==binary_digest: return name
    except (Stop,IOError,OSError,ValueError,UnicodeError,RuntimeError,zipfile.BadZipfile): pass
    return None

def binary_matches(binary, raw, cache=None):
    if os.path.islink(binary) or not os.path.isfile(binary): return False
    h=digest(read(binary))
    return h==BINARY_HASH or package_proof(h,raw,cache) is not None

def route(supported, apps, data, binary, version, manifest_ok, binary_ok, executable):
    if not supported: return 'PLATFORM_UNVERIFIED'
    if apps>1: return 'MULTIPLE_INSTALLATIONS_REVIEW'
    if apps==0 and not data: return 'CLEAN_CANDIDATE'
    if apps==0: return 'EXISTING_DATA_REVIEW'
    if not data or not binary or version is None: return 'INCOMPLETE_INSTALLATION_REVIEW'
    if version!=BUILD or not manifest_ok or not binary_ok: return 'UNRECOGNIZED_BUILD_REVIEW'
    if not executable: return 'PERMISSIONS_REVIEW'
    return 'EXISTING_REFERENCE_BUILD'

def cfg_status(raw):
    keys={'bootstrapperinhibitall':'enable','bootstrapperforceselfupdate':'disable'}
    found={}
    for line in raw.decode('utf-8-sig','strict').splitlines():
        line=line.strip()
        if not line or line.startswith(('#',';','//')): continue
        if '=' not in line: return 'REVIEW_UNRECOGNIZED_LINE'
        k,v=line.split('=',1); k=k.strip().lower(); v=v.strip().lower()
        if k not in keys: return 'REVIEW_EXTRA_DIRECTIVE'
        if k in found: return 'REVIEW_DUPLICATE_DIRECTIVE'
        found[k]=v
    return 'PRESENT_EXPECTED_VALUES' if found==keys else 'MISSING_OR_DIFFERENT_VALUES'

def config(path):
    if not os.path.lexists(path): return 'ABSENT'
    if os.path.islink(path) or not os.path.isfile(path): return 'REVIEW_UNSAFE_FILE'
    try: return cfg_status(read(path))
    except (Stop,IOError,OSError,UnicodeError): return 'REVIEW_UNREADABLE'

def profile_plan(path,targets):
    if not os.path.lexists(path): return ('WAIT_FOR_CONFIG',0,0)
    if os.path.islink(path) or not os.path.isfile(path): return ('REVIEW_UNSAFE_FILE',0,0)
    try:
        raw=read(path); result,changed,inserted=transform(raw,targets)
        if transform(result,targets)!=(result,0,0): raise Stop('non-idempotent')
        if read(path)!=raw: raise Stop('stale')
        return ('MATCH' if changed+inserted==0 else 'CHANGES_PLANNED',changed,inserted)
    except (Stop,IOError,OSError,UnicodeError): return ('REVIEW_CONFIG',0,0)

def self_test():
    cases=[
      ((True,0,False,False,None,False,False,False),'CLEAN_CANDIDATE'),
      ((True,0,True,False,None,False,False,False),'EXISTING_DATA_REVIEW'),
      ((True,1,False,False,None,False,False,False),'INCOMPLETE_INSTALLATION_REVIEW'),
      ((True,1,True,True,BUILD,True,True,True),'EXISTING_REFERENCE_BUILD'),
      ((True,1,True,True,'999',False,False,True),'UNRECOGNIZED_BUILD_REVIEW'),
      ((True,1,True,True,BUILD,True,False,True),'UNRECOGNIZED_BUILD_REVIEW'),
      ((True,1,True,True,BUILD,False,True,True),'UNRECOGNIZED_BUILD_REVIEW'),
      ((True,1,True,True,BUILD,True,True,False),'PERMISSIONS_REVIEW'),
      ((True,2,True,True,BUILD,True,True,True),'MULTIPLE_INSTALLATIONS_REVIEW'),
      ((False,1,True,True,BUILD,True,True,True),'PLATFORM_UNVERIFIED')]
    for args,want in cases:
        if route(*args)!=want: raise Stop('routing test failed')
    good=b'BootStrapperInhibitAll=enable\nBootStrapperForceSelfUpdate=disable\n'
    for raw,want in [(good,'PRESENT_EXPECTED_VALUES'),(good+good,'REVIEW_DUPLICATE_DIRECTIVE'),(b'','MISSING_OR_DIFFERENT_VALUES'),(good+b'other=1\n','REVIEW_EXTRA_DIRECTIVE')]:
        if cfg_status(raw)!=want: raise Stop('config test failed')
    d=tempfile.mkdtemp(prefix='steamlegacy-onboarding-test-')
    try:
        p=os.path.join(d,'localconfig.vdf')
        if profile_plan(p,USER)!=('WAIT_FOR_CONFIG',0,0): raise Stop('missing config test failed')
        raw=b'"UserLocalConfigStore" { "LibraryLowPerfMode" "0" }'
        with open(p,'wb') as f: f.write(raw)
        if profile_plan(p,USER)!=('CHANGES_PLANNED',1,7) or read(p)!=raw: raise Stop('plan test failed')
        with open(p,'wb') as f: f.write(transform(raw,USER)[0])
        if profile_plan(p,USER)!=('MATCH',0,0): raise Stop('match test failed')
        with open(p,'wb') as f: f.write(b'"UserLocalConfigStore" {')
        if profile_plan(p,USER)!=('REVIEW_CONFIG',0,0): raise Stop('malformed config test failed')
    finally: shutil.rmtree(d)
    app='/Applications/Steam.app'
    expected='PRESENT_EXPECTED_VALUES'
    reference='EXISTING_REFERENCE_BUILD'
    for args,want in [
        ((reference,[app],app,expected),'ALLOW_REFERENCE_LAUNCH'),
        ((reference,[app],'/tmp/Steam.app',expected),'APP_PATH_REVIEW'),
        ((reference,[app],app,'ABSENT'),'UPDATE_CONFIG_REVIEW'),
        ((reference,[app],app,'MISSING_OR_DIFFERENT_VALUES'),'UPDATE_CONFIG_REVIEW'),
        (('CLEAN_CANDIDATE',[],app,'ABSENT'),'CLEAN_CANDIDATE'),
        (('UNRECOGNIZED_BUILD_REVIEW',[app],app,expected),'UNRECOGNIZED_BUILD_REVIEW'),
        ((reference,[app,'/tmp/Steam.app'],app,expected),'APP_PATH_REVIEW')]:
        if launch_decision(*args)!=want: raise Stop('launch gate test failed')
    print('PASS 25 internal cases: routing=10 protection=4 profile=4 launch=7')

def observe():
    ver=platform.mac_ver()[0]; arch=platform.machine()
    supported=(ver=='10.14.6' and arch=='x86_64')
    root=os.path.expanduser('~/Library/Application Support/Steam')
    apps=[p for p in ['/Applications/Steam.app',os.path.expanduser('~/Applications/Steam.app')] if os.path.lexists(p)]
    data=os.path.lexists(root)
    inner=os.path.join(root,'Steam.AppBundle/Steam/Contents/MacOS')
    binpath=os.path.join(inner,'steam_osx')
    binary=os.path.isfile(binpath); version=None; man_ok=False; bin_ok=False
    raw=installed_manifest(inner)
    if raw is not None:
        m=re.match(br'\s*"osx"\s*\{\s*"version"\s*"([0-9]{1,20})"',raw)
        if m: version=m.group(1).decode('ascii')
        man_ok=digest(raw)==MANIFEST_HASH
    if binary: bin_ok=binary_matches(binpath,raw)
    executable=binary and os.access(binpath,os.X_OK)
    state=route(supported,len(apps),data,binary,version,man_ok,bin_ok,executable)
    if state=='EXISTING_REFERENCE_BUILD' and not os.access(os.path.join(apps[0],'Contents/MacOS/steam_osx'),os.X_OK): state='OUTER_BOOTSTRAPPER_REVIEW'
    return ver,arch,supported,root,apps,data,inner,version,man_ok,bin_ok,executable,state

def launch_decision(state, apps, candidate, protection):
    if state!='EXISTING_REFERENCE_BUILD': return state
    if len(apps)!=1 or candidate!=apps[0]: return 'APP_PATH_REVIEW'
    if protection!='PRESENT_EXPECTED_VALUES': return 'UPDATE_CONFIG_REVIEW'
    return 'ALLOW_REFERENCE_LAUNCH'

def launch_check(candidate):
    _,_,_,_,apps,_,_,_,_,_,_,state=observe()
    protection=config(os.path.join(apps[0],'Contents/MacOS/steam.cfg')) if len(apps)==1 else 'UNKNOWN'
    result=launch_decision(state,apps,candidate,protection)
    print(result)
    return 0 if result=='ALLOW_REFERENCE_LAUNCH' else 2

def setup_state():
    ver,arch,supported,root,apps,data,inner,version,man_ok,bin_ok,executable,state=observe()
    result={'route':state,'build':version or 'UNKNOWN','protection':'UNKNOWN',
            'global_profile':'UNKNOWN','user_profile':'UNKNOWN','ready':False}
    if state=='EXISTING_REFERENCE_BUILD':
        protection=config(os.path.join(apps[0],'Contents/MacOS/steam.cfg'))
        result['protection']=protection
        result['ready']=launch_decision(state,apps,apps[0],protection)=='ALLOW_REFERENCE_LAUNCH'
        result['global_profile']=profile_plan(os.path.join(root,'registry.vdf'),REG)[0]
        users=[p for p in glob.glob(os.path.join(root,'userdata','*')) if os.path.isdir(p) and os.path.basename(p).isdigit()]
        result['user_profile']=profile_plan(os.path.join(users[0],'config/localconfig.vdf'),USER)[0] if len(users)==1 else 'WAIT_FOR_ACCOUNT_SELECTION'
    return result

def main():
    if sys.argv[1:]==['--setup-state']:
        print(json.dumps(setup_state(),sort_keys=True)); return 0
    if len(sys.argv)==3 and sys.argv[1]=='--launch-check': return launch_check(sys.argv[2])
    print('=== SteamLegacy Onboarding Integration Preview 2 | READ ONLY ===')
    print('No Steam launch, installation, config writes or network.')
    self_test()
    if sys.argv[1:]==['--self-test']: return
    if sys.argv[1:]: raise Stop('unknown argument')
    ver,arch,supported,root,apps,data,inner,version,man_ok,bin_ok,executable,state=observe()
    print('Platform: %s %s | reference target=%s'%(ver,arch,supported))
    print('Known app paths present: %d | Steam data present: %s'%(len(apps),data))
    print('Manifest build: %s | exact manifest=%s | exact inner binary=%s | executable=%s'%(version or 'UNKNOWN',man_ok,bin_ok,executable))
    print('ROUTE: '+state)
    if state=='EXISTING_REFERENCE_BUILD':
        print('Outer steam.cfg: '+config(os.path.join(apps[0],'Contents/MacOS/steam.cfg')))
        print('Inner steam.cfg: '+config(os.path.join(inner,'steam.cfg')))
        print('Update blocking efficacy: NOT TESTED BY THIS PROBE')
        a=profile_plan(os.path.join(root,'registry.vdf'),REG)
        print('Global profile: %s changed=%d missing_keys=%d'%a)
        users=[p for p in glob.glob(os.path.join(root,'userdata','*')) if os.path.isdir(p) and os.path.basename(p).isdigit()]
        print('User configuration directories: %d'%len(users))
        if len(users)==1:
            b=profile_plan(os.path.join(users[0],'config/localconfig.vdf'),USER)
            print('User profile: %s changed=%d missing_keys=%d'%b)
        else: print('User profile: WAIT_FOR_EXPLICIT_ACCOUNT_SELECTION')
        print('NEXT: REUSE_EXISTING_CLIENT; AUTHORIZATION_STATUS_UNKNOWN; PROFILE_WRITE_DISABLED')
    elif state=='CLEAN_CANDIDATE':
        print('NEXT: EXPLAIN_STEAM_REQUIREMENT; CONFIRM_INSTALLATION; NATIVE_INSTALL_TEST_PENDING')
    else: print('NEXT: MANUAL_REVIEW; DO_NOT_OVERWRITE_OR_START')
    print('RESULT: ONBOARDING OBSERVATION COMPLETE; NO LIVE STEAM CHANGES')
if __name__=='__main__':
    try: sys.exit(main())
    except (Stop,IOError,OSError,UnicodeError,AssertionError):
        print('STOP: read or validation failure; no configuration changed'); sys.exit(1)
