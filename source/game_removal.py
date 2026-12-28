"""One-game removal coordination. Steam owns ACF/uninstall; leftovers go to Trash.
Never touch userdata, save journals, Steam binaries or a second registration."""
import json, os, re, secrets, tempfile, time
from pathlib import Path
import native_bridge as b
from cloud_slot import atomic_bytes, read, safe
import process_session

TTL=600

def identity(p):
    if not os.path.lexists(p):return None
    b.need(p.is_dir() and not p.is_symlink(),'Папка игры небезопасна.')
    st=p.stat()
    return [st.st_dev,st.st_ino]

def valid_app(app):
    app=str(app)
    b.need(bool(re.fullmatch(r'[1-9][0-9]{0,9}',app)) and int(app)<2**32,'Неверный AppID.')
    return app

def request_path(root,app):
    return safe(root/('RemoveGame-'+valid_app(app)+'.json'),root)

def safe_folder(root,home,folder,reader):
    p=Path(folder)
    b.need(p.is_absolute() and p==p.resolve() and not any(q.is_symlink() for q in (p,*p.parents)),
           'Небезопасный путь игры.')
    permitted={root/'Games'}|{x/'steamapps/common' for x in b.roots(home,reader)}
    b.need(p.parent in permitted,'Эта папка находится вне библиотеки игр.')
    b.safe_component(p.name)
    return p

def registered_folder(acf,app,reader):
    state=b.field(reader(acf),'AppState',{})
    b.need(str(b.field(state,'appid'))==str(app),'Регистрация другого AppID.')
    return acf.parent/'common'/b.safe_component(b.field(state,'installdir')),state

def no_other_owner(home,app,p,reader):
    for base in b.roots(home,reader):
        for acf in (base/'steamapps').glob('appmanifest_*.acf'):
            m=re.fullmatch(r'appmanifest_([1-9][0-9]{0,9})\.acf',acf.name)
            if not m or m[1]==app:continue
            other,_=registered_folder(acf,m[1],reader)
            other=other.resolve()
            same=str(other).casefold()==str(p).casefold()
            if other.exists() and p.exists():same=same or os.path.samefile(other,p)
            b.need(not same,'Эта папка используется другой игрой Steam.')

def idle(root,home,app,p,reader,processes):
    b.no_pending(root)
    if os.path.lexists(p):
        b.need(not processes(p),'Закрой игру перед удалением.')

def no_transfer(home,app,reader):
    for base in b.roots(home,reader):
        for area in ('downloading','temp'):
            b.need(not os.path.lexists(base/'steamapps'/area/app),'Steam ещё выполняет операцию с этой игрой.')

def prepare(root,home,app,account,selected,reader=b.load_vdf,processes=process_session.snapshot):
    app=valid_app(app);account=str(account)
    b.official_account(home,account,reader);b.no_pending(root)
    matches=b.acfs(home,app,reader)
    b.need(len(matches)<=1,'Найдены дубликаты регистрации Steam. Ничего не удалено.')
    marker=b.marker(root,app)
    if marker:b.need(str(marker['steamid'])==account,'Другой аккаунт SteamLegacy.')
    if matches:
        folder,state=registered_folder(matches[0],app,reader)
        p=safe_folder(root,home,folder,reader)
        b.need(not selected or Path(selected)==p,'Выбери установленную копию Steam; другую копию не удаляем.')
        owner=b.field(state,'LastOwner')
        b.need(owner in (None,'0',account) or str(owner)==account,'Установка принадлежит другому аккаунту.')
        mode='steam'
    else:
        p=safe_folder(root,home,selected or (marker or {}).get('folder',''),reader)
        if os.path.lexists(p):
            job_path=p/'.steamlegacy-job.json'
            job=b.read_json(job_path) if job_path.is_file() and not job_path.is_symlink() else None
            b.need((job and str(job.get('app'))==app and str(job.get('steamid'))==account) or
                   (marker and Path(marker['folder'])==p),
                   'Не удалось однозначно подтвердить принадлежность локальной копии.')
        else:
            b.need(marker and Path(marker['folder'])==p,'Игра не найдена.')
        no_transfer(home,app,reader)
        mode='local'
    no_other_owner(home,app,p,reader);idle(root,home,app,p,reader,processes)
    record=dict(app=app,account=account,folder=str(p),inode=identity(p),mode=mode,
                token=secrets.token_hex(32),created=time.time())
    atomic_bytes(request_path(root,app),root,json.dumps(record).encode())
    return record

def load_request(root,app,token):
    p=request_path(root,app)
    row=json.loads(read(p,root))
    b.need(row.get('app')==str(app) and row.get('token')==token and
           0<=time.time()-row.get('created',0)<=TTL,'Подтверждение удаления устарело.')
    return row

def ready(root,home,app,token,reader=b.load_vdf):
    row=load_request(root,app,token)
    b.official_account(home,row['account'],reader)
    if b.acfs(home,app,reader):return False
    try:no_transfer(home,app,reader)
    except b.Stop:return False
    return True

def finish(root,home,app,account,token,reader=b.load_vdf,processes=process_session.snapshot):
    app=valid_app(app);row=load_request(root,app,token)
    b.need(row['account']==str(account),'Аккаунт изменился.')
    b.need(ready(root,home,app,token,reader),'Steam ещё не завершил удаление.')
    p=safe_folder(root,home,row['folder'],reader)
    no_other_owner(home,app,p,reader);idle(root,home,app,p,reader,processes)
    current=identity(p)
    if current is not None:
        b.need(current==row['inode'],'Папка игры изменилась. Ничего не перемещено.')
        trash=home/'.Trash'
        b.need(trash.is_dir() and not trash.is_symlink() and trash.resolve()==trash and
               trash.stat().st_dev==p.stat().st_dev,'Корзина недоступна на этом диске; остатки игры сохранены.')
        bucket=Path(tempfile.mkdtemp(prefix='SteamLegacy-'+app+'-',dir=trash))
        try:
            b.need(ready(root,home,app,token,reader) and identity(p)==current,'Установка изменилась; удаление остановлено.')
            no_other_owner(home,app,p,reader);idle(root,home,app,p,reader,processes)
            os.rename(p,bucket/p.name)
        except BaseException:
            try:bucket.rmdir()
            except OSError:pass
            raise
    # Forget only this game's stale preparation after the real registration and
    # exact directory have gone. Preserve every Cloud journal and other game.
    b.need(not b.acfs(home,app,reader) and not os.path.lexists(p),'Steam снова зарегистрировал игру.')
    games=b.records(root);marker=games.get(app)
    if marker and Path(marker['folder'])==p:
        b.need(str(marker['steamid'])==str(account),'Аккаунт изменился.')
        del games[app]
        if games:b.publish(root,games)
        else:(root/b.MARK).unlink()
    request_path(root,app).unlink()
    return 'Игра удалена. Остатки папки, если были, помещены в Корзину. Лицензия Steam сохранена.'

if __name__=='__main__':
    import sys
    try:
        if len(sys.argv)!=4 or sys.argv[1]!='--ready':raise ValueError()
        home=Path.home();root=home/'Library/Application Support/SteamLegacy'
        print('READY' if ready(root,home,sys.argv[2],sys.argv[3]) else 'WAIT')
    except Exception:print('WAIT')
