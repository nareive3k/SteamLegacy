"""Steam AppInfo launch selection. No shell eval; paths stay within installation."""
import os, re, shlex
from pathlib import Path
from local import macho, safe_path
from compat import assess


class LaunchError(ValueError):
    pass


def launch_options(config):
    launch=(config or {}).get('launch', {}) if isinstance(config,dict) else {}
    if not isinstance(launch,dict):return []
    rows=[]
    for key,row in sorted(launch.items(), key=lambda kv:(0,int(kv[0])) if str(kv[0]).isdigit() else (1,str(kv[0]))):
        if not isinstance(row,dict) or not isinstance(row.get('executable'),str) or not row['executable']:continue
        cfg=row.get('config') or {}
        if not isinstance(cfg,dict):continue
        # Keep the original data, including constraints not yet understood.
        rows.append(dict(id=str(key), executable=row['executable'], arguments=row.get('arguments',''),
                         workingdir=row.get('workingdir',''), type=row.get('type',''), config=cfg))
    return rows


def relpath(root,value,default=None):
    if value in ('','.') and default is not None:return default
    if not isinstance(value,str) or not value or any(ord(c)<32 for c in value) or ':' in value:
        raise LaunchError('Некорректный путь AppInfo')
    try:p=safe_path(root,value)
    except (ValueError,OSError) as exc:raise LaunchError('Путь AppInfo выходит за пределы игры') from exc
    if p.is_symlink() or any(q.is_symlink() for q in p.parents if q!=root and q.is_relative_to(root)):
        raise LaunchError('Символическая ссылка в пути запуска')
    return p


def tokens(value):
    return set(re.split(r'[,;\s]+',str(value).lower().strip()))-{''}


def arguments(value):
    if not isinstance(value,str) or len(value)>16384 or any(ord(c)<32 and c!='\t' for c in value):raise LaunchError('Некорректные аргументы AppInfo')
    try:return shlex.split(value,posix=True)
    except ValueError as exc:raise LaunchError('Не удалось разобрать аргументы AppInfo') from exc


def script_interpreter(path):
    # Only conventional, explicit system shell shebangs. Do not execute arbitrary
    # interpreter directives or evaluate arguments as shell source.
    with path.open('rb') as f:line=f.readline(256).rstrip(b'\r\n')
    return {b'#!/bin/bash':'/bin/bash',b'#!/bin/sh':'/bin/sh',b'#! /bin/bash':'/bin/bash',b'#! /bin/sh':'/bin/sh',b'#!/usr/bin/env bash':'/bin/bash',b'#!/usr/bin/env sh':'/bin/sh'}.get(line)


def compatibility_profile(app, branch, host, managed, manual=False):
    # Launch arguments must come from Valve AppInfo, not a game-specific profile.
    return []


def select(root,rows,host,cpu,branch='public',manual=None):
    root=Path(root).resolve()
    choices=[];errors=[]
    for row in rows:
        cfg=row.get('config') or {}; oslist=tokens(cfg.get('oslist',''))
        if oslist and not oslist & {'macos','mac','osx','macosx'}:continue
        typ=str(row.get('type','')).lower()
        if typ in ('dedicatedserver','server','tool','editor','config','configuration','benchmark'):continue
        # Steam launch entries may be restricted to a branch or architecture.
        branches=tokens(cfg.get('betakey',''))
        if branches and str(branch).lower() not in branches:continue
        arch=tokens(cfg.get('osarch',''))
        if arch and not arch & {'32','64','x86','i386','x86_64','amd64','x64'}:continue
        if arch and arch <= {'32','x86','i386'} and host>=0x0a0f00:continue
        try:
            candidate=relpath(root,row['executable'])
            if not candidate.exists():continue
            if manual and Path(manual).resolve()!=candidate.resolve():continue
            cwd=relpath(root,row.get('workingdir',''),root)
            if not cwd.is_dir():raise LaunchError('Рабочая папка AppInfo отсутствует')
            argv=arguments(row.get('arguments',''))
            binary=candidate
            if candidate.suffix.lower()=='.app':
                import plistlib
                info=relpath(root,(candidate/'Contents/Info.plist').relative_to(root).as_posix())
                with info.open('rb') as f:meta=plistlib.load(f)
                binary=relpath(root,(candidate/'Contents/MacOS').relative_to(root).as_posix()+'/'+meta['CFBundleExecutable'])
            if not binary.is_file():continue
            bits=32 if arch and arch <= {'32','x86','i386'} else 64 if arch and arch <= {'64','x86_64','amd64','x64'} else None
            m=macho(binary,bits=bits)
            interp=None
            if m and m.get('intel') and m.get('kind')==2:
                if assess(m,host,cpu)[0]=='bad':continue
            elif candidate==binary and candidate.suffix.lower()=='.sh':
                interp=script_interpreter(candidate)
                if not interp:raise LaunchError('Неподдерживаемый интерпретатор скрипта AppInfo')
            else:continue
            # Default entry precedes alternative launch modes, numeric AppInfo order preserved.
            priority=(0 if typ=='default' else 1 if not typ else 2,0 if oslist else 1)
            choices.append((priority,dict(candidate=candidate,binary=binary,cwd=cwd,argv=argv,interpreter=interp,entry=row['id'],m=m)))
        except (OSError,ValueError,KeyError,TypeError) as exc:
            errors.append(str(exc) if isinstance(exc,LaunchError) else 'Не удалось прочитать конфигурацию запуска')
    if not choices:raise LaunchError(errors[0] if errors else 'Нет подходящей локальной конфигурации запуска AppInfo')
    return min(choices,key=lambda item:item[0])[1]
