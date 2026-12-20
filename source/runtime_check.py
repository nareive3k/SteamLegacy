"""Import and protocol surface check before building or starting SteamLegacy."""
from importlib.metadata import version
import platform,sys
from pydepotdownloader.download_config import DownloadConfig
from pydepotdownloader.content_downloader import ContentDownloader, INVALID_MANIFEST_ID, manifest_files
from pydepotdownloader import ansi, util, steam3_session
from pydepotdownloader.cdn_client import Client
import requests, gevent, yaml
import cloud_slot
assert sys.version_info[:2]==(3,11), 'Python 3.11 required'
assert platform.machine()=='x86_64', 'Intel Python required'
assert version('pydepotdownloader')=='0.0.3', 'Unexpected PyDepotDownloader'
DownloadConfig(use_qr_code=True,remember_password=True,max_downloads=8,use_websocket=True)
assert callable(manifest_files) and callable(ansi.progress) and callable(util.load_manifest_from_file)
assert callable(ContentDownloader.download_steam3) and callable(ContentDownloader.download_from_cdn) and callable(ContentDownloader.get_depot_info)
assert hasattr(DownloadConfig(),'verify_all')
assert callable(Client.download_manifest) and callable(Client.download_depot_chunk) and callable(steam3_session.display_qr_code)
# Existing Cloud implementations require these protocol methods; fail before login if absent.
cloud_slot.methods()
print('Python',sys.version.split()[0], 'PyDepotDownloader', version('pydepotdownloader'), 'Cloud protocol schema OK')
