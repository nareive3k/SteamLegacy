"""Bounded, read-only dependency preflight for direct managed Mach-O launches.

Only an explicitly missing local dylib can trigger the conventional root/bin
search path. Never obtain a library from another game, system, or network.
This is not a full dyld emulator: rpaths, dlopen and ABI are not guaranteed.
"""
from pathlib import Path
import os
import re
import stat
from local import macho, entry_path, link_destination, sha1
from compat import assess

MAX_LIBS = 256
MAX_BYTES = 512 * 1024 * 1024
LEAF = re.compile(r'[A-Za-z0-9_+.-]+\.dylib\Z')


def local_dependency(dep, image, executable):
    for prefix, parent in (('@loader_path/',image.parent),('@executable_path/',executable.parent)):
        if dep.startswith(prefix):
            return parent / dep[len(prefix):]
    return None


def missing_local(binary, info, root):
    """Direct strong references only; unknown/weak/rpath references are not failures."""
    result=[]
    for dep in info.get('required_deps',[]):
        p=local_dependency(dep,binary,binary)
        if p is not None and not p.is_file():
            result.append(dep)
    return list(dict.fromkeys(result))


def verified_file(root, p, entries, checked):
    name=p.relative_to(root).as_posix()
    e=entries.get(name)
    if not e or entry_path(root,name)!=p:
        raise ValueError('нет записи в манифесте: '+name)
    if len(e)==5:
        if not p.is_symlink() or os.readlink(p)!=e[4]:raise ValueError('неверная ссылка: '+name)
        p=entry_path(root,link_destination(name,e[4]));name=p.relative_to(root).as_posix();e=entries.get(name)
    if not e or len(e)!=4 or p.is_symlink():raise ValueError('неверный файл: '+name)
    st=p.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size!=e[1] or st.st_size<=0:
        raise ValueError('размер или тип не совпадает: '+name)
    if name not in checked:
        if sum(checked.values())+st.st_size>MAX_BYTES:raise ValueError('лимит проверки библиотек')
        if sha1(p)!=e[2]:raise ValueError('SHA-1 не совпадает: '+name)
        checked[name]=st.st_size
    return p


def plan(root,binary,info,host,cpu,load_manifest=None):
    root=Path(root);binary=Path(binary)
    missing=missing_local(binary,info,root)
    if not missing:return dict(state='not_needed',missing=[],library_path='',detail='')
    result=dict(state='unresolved',missing=missing[:12],library_path='',detail='Не разрешены прямые зависимости: '+', '.join(missing[:4]))
    if load_manifest is None or binary.parent!=root or ':' in str(root) or root!=root.resolve():return result
    # Do not broaden search for nested bundles, arbitrary relative paths, or
    # external imports. Conventional Source-like layout only, by evidence, not AppID.
    leaves=[]
    for dep in missing:
        leaf=dep.split('/',1)[1]
        if not LEAF.fullmatch(leaf):return result
        leaves.append(leaf)
    folder=root/'bin'
    try:
        if folder.is_symlink() or not folder.is_dir() or folder.resolve()!=folder:return result
        if not all((folder/n).is_file() for n in leaves):return result
        entries={e[0]:e for e in load_manifest()}
        if any(n in entries for n in leaves):raise ValueError('отсутствует файл по исходному пути манифеста; требуется восстановление')
        checked={};providers={};infos={}
        # DYLD_LIBRARY_PATH is an override, not a pure fallback. Audit every
        # direct dylib (and reject non-dylib Mach-O providers or directory aliases).
        for p in sorted(folder.iterdir()):
            if p.is_symlink() and (p.is_dir() or not p.name.endswith('.dylib')):raise ValueError('неподдерживаемая ссылка в bin: '+p.name)
            if p.is_dir():continue
            if not p.is_file():raise ValueError('необычный объект в bin: '+p.name)
            if not p.name.endswith('.dylib'):
                h=macho(p,bits=info['bits'])
                if h and h.get('kind') in (6,8):raise ValueError('библиотека без расширения dylib: '+p.name)
                continue
            if not LEAF.fullmatch(p.name) or p.name.casefold() in providers or len(providers)>=MAX_LIBS:raise ValueError('неоднозначные библиотеки в bin')
            actual=verified_file(root,p,entries,checked)
            providers[p.name.casefold()]=actual
            h=macho(actual,bits=info['bits'])
            if h and h.get('kind')==6 and assess(h,host,cpu)[0]!='bad':infos[p.name.casefold()]=h
        for name in leaves:
            if name.casefold() not in infos:raise ValueError('несовместимая архитектура/ОС: '+name)
        # Avoid shadowing a different root-level library or any referenced system
        # library. This cannot prove safety of arbitrary runtime dlopen calls.
        for p in root.iterdir():
            if p.name.casefold() in providers and p.is_file() and p.resolve()!=providers[p.name.casefold()]:
                raise ValueError('конфликт библиотек: '+p.name)
        for h in [info,*infos.values()]:
            for dep in h.get('deps',[]):
                if dep.startswith(('/usr/lib/','/System/Library/')) and Path(dep).name.casefold() in providers:
                    raise ValueError('перекрытие системной библиотеки: '+dep)
        return dict(state='prepared',missing=missing[:12],library_path=str(folder),detail='Проверен bin: '+', '.join(leaves[:4]),verified_files=len(checked),verified_bytes=sum(checked.values()))
    except (OSError,ValueError,TypeError,KeyError,AttributeError) as e:
        return dict(result,detail=result['detail']+'; '+str(e)[:250])
