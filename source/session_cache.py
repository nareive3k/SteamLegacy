"""One in-memory CM session, never persisted to disk."""
from contextlib import contextmanager
import hashlib
import os
import ssl
from importlib.metadata import version
from pathlib import Path

_SESSION_SHA256 = 'e4a25e52acde0c6b939c92182da01dce686cc13c8084e55a3d72dc99e1a975d2'


def prepare_wss_ca():
    """Fallback only when Python has neither default CA path. Never bypass TLS."""
    paths = ssl.get_default_verify_paths()
    if (paths.cafile or paths.capath or
            paths.openssl_cafile_env in os.environ or
            paths.openssl_capath_env in os.environ):
        return
    try:
        # Requests already uses this installed trust bundle. Set only in the
        # SteamLegacy worker environment so gevent's standard context can use it.
        import certifi
        cafile = Path(certifi.where())
        if cafile.is_file() and cafile.stat().st_size:
            os.environ.setdefault(paths.openssl_cafile_env, str(cafile))
    except (ImportError, OSError):
        pass  # The upstream TLS handshake still validates by default.


def pinned_session_module(module):
    try:
        path = Path(module.__file__)
        return (module.__name__ == 'pydepotdownloader.steam3_session'
                and version('pydepotdownloader') == '0.0.3'
                and path.name == 'steam3_session.py'
                and path.stat().st_size <= 100_000
                and hashlib.sha256(path.read_bytes()).hexdigest() == _SESSION_SHA256
                and callable(module.Steam3Session._log_on_with_access_token))
    except Exception:
        return False


@contextmanager
def observe_logon(module, store, enabled):
    """Observe only our operation. Never read or retain a token or raw exception."""
    outcome = {}
    if not enabled or not pinned_session_module(module):
        yield outcome
        return
    cls = module.Steam3Session
    original = cls._log_on_with_access_token

    def observed(session):
        if getattr(session, 'account_settings', None) is not store:
            return original(session)
        outcome.update(stage='logon_pending', code=None)
        try:
            result = original(session)
        except BaseException:
            outcome['stage'] = 'logon_exception'
            raise
        try:
            if result is None:
                outcome['stage'] = 'no_logon_response'
            elif isinstance(result, int) and not isinstance(result, bool) and 0 <= int(result) <= 2147483647:
                outcome.update(stage='logon_response', code=int(result))
            else:
                outcome['stage'] = 'unknown_logon_response'
        except Exception:
            pass  # Diagnostics must not change the result of the original method.
        return result

    cls._log_on_with_access_token = observed
    try:
        yield outcome
    finally:
        cls._log_on_with_access_token = original


def logon_hint(outcome):
    stage,code = outcome.get('stage'),outcome.get('code')
    if stage == 'logon_response' and isinstance(code,int):
        return f' Ответ Valve: EResult {code}.'
    return {
        'logon_pending':' Запрос Steam LogOn не завершился.',
        'no_logon_response':' Ответа Valve на Steam LogOn не было.',
        'logon_exception':' Steam LogOn прервался до получения кода Valve.',
        'unknown_logon_response':' Код ответа Valve недоступен.',
    }.get(stage,'')


class AuthenticationFailure(RuntimeError):
    """Fixed diagnostic codes only; never include upstream exception text."""
    MESSAGES = {
        'not_logged_on': 'Valve не завершил вход.',
        'no_license_list': 'Valve подтвердил вход, но не прислал список лицензий.',
        'timeout': 'Истекло время ожидания ответа Valve.',
        'provider_error': 'Сетевое ядро не завершило вход.',
    }

    def __init__(self, reason):
        super().__init__(self.MESSAGES[reason])
        self.reason = reason
        self.qr_stage = None
        self.logon = {}


def initialize_authenticated(downloader, username, timeout):
    try:
        with timeout(180):
            if not downloader.initialize_steam3(username, None):
                raise AuthenticationFailure('not_logged_on')
    except BaseException as exc:
        # gevent.Timeout inherits BaseException, not Exception. Tests can pass
        # a plain context-manager factory instead of an exception class.
        if isinstance(timeout, type) and isinstance(exc, timeout):
            raise AuthenticationFailure('timeout') from None
        if isinstance(exc, RuntimeError) and not isinstance(exc, AuthenticationFailure):
            raise AuthenticationFailure('provider_error') from None
        raise
    if downloader.steam3.licenses is None:
        raise AuthenticationFailure('no_license_list')


class SessionCache:
    def __init__(self):
        self.session = None
        self.identity = None

    def clear(self):
        session, self.session = self.session, None
        self.identity = None
        if session is not None:
            session.disconnect()

    def acquire(self, downloader, username, identity, timeout, sleep):
        s = self.session
        if s is not None and identity == self.identity and username is not None:
            # Give the library's existing reconnect greenlet a bounded chance.
            for _ in range(20):
                if s.b_aborted or (s.is_logged_on and s.steam_client.logged_on):
                    break
                sleep(0.5)
            if not s.b_aborted and s.is_logged_on and s.steam_client.logged_on and s.licenses is not None:
                downloader.steam3 = s
                return True
        self.clear()
        initialize_authenticated(downloader, username, timeout)
        self.session = downloader.steam3
        self.identity = identity
        return False
