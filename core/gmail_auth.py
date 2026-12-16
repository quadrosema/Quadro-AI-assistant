"""Manual Google OAuth with identity-only or explicitly granted read-only access."""
import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import tempfile
import time
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
USERINFO_URL = 'https://openidconnect.googleapis.com/v1/userinfo'
SCOPES = frozenset({'openid', 'https://www.googleapis.com/auth/userinfo.email'})
READ_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
READ_SCOPES = SCOPES | {READ_SCOPE}
SEND_SCOPE = 'https://www.googleapis.com/auth/gmail.send'
SEND_SCOPES = READ_SCOPES | {SEND_SCOPE}
TOKEN_PATH = Path(__file__).resolve().parents[1] / 'data' / 'gmail_account.dpapi'


class GmailAuthError(Exception):
    """Static codes/messages only; never provider payloads or credentials."""
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def checked_client(config):
    try:
        if (not isinstance(config, dict) or not isinstance(config.get('client_id'), str)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{5,250}\.apps\.googleusercontent\.com', config['client_id'])
                or not isinstance(config.get('client_secret'), str) or not 1 <= len(config['client_secret']) <= 512
                or any(ord(c) < 33 or ord(c) > 126 for c in config['client_secret'])):
            raise ValueError('invalid_client')
        return {k: config[k] for k in ('client_id', 'client_secret')}
    except (KeyError, TypeError, ValueError):
        raise GmailAuthError('invalid_client', 'Choose the downloaded Desktop app OAuth JSON, not an API key or service-account key.') from None


def load_client_file(value):
    try:
        path = Path(value.strip().strip('"'))
        if not path.is_absolute() or not path.is_file(): raise ValueError('path')
        with path.open('rb') as stream: raw = stream.read(32769)
        if len(raw) > 32768: raise ValueError('size')
        data = json.loads(raw)
        if set(data) != {'installed'}: raise ValueError('desktop_only')
        config = data['installed']
        # Never trust downloaded JSON to choose an endpoint receiving secrets.
        if (config.get('auth_uri') != AUTH_URL.replace('/o/oauth2/v2/auth', '/o/oauth2/auth')
                and config.get('auth_uri') != AUTH_URL): raise ValueError('auth_uri')
        if config.get('token_uri') != TOKEN_URL: raise ValueError('token_uri')
        return checked_client(config)
    except (OSError, ValueError, TypeError, AttributeError):
        raise GmailAuthError('invalid_client', 'Could not load a Desktop OAuth client JSON. Copy its absolute path into this helper; do not paste its contents into chat.') from None


def normalized_scopes(value):
    if not isinstance(value, str): return frozenset()
    return frozenset('https://www.googleapis.com/auth/userinfo.email' if s == 'email' else s for s in value.split())


def validate_record(record):
    checked_client(record)
    for key in ('access_token', 'refresh_token'):
        if (not isinstance(record.get(key), str) or not 1 <= len(record[key]) <= 8192
                or any(not 33 <= ord(c) <= 126 for c in record[key])):
            raise ValueError('token')
    if (type(record.get('expires_at')) not in (int, float) or not math.isfinite(record['expires_at'])
            or normalized_scopes(record.get('scope')) not in (SCOPES, READ_SCOPES, SEND_SCOPES)): raise ValueError('scope_or_expiry')
    if 'account' in record: checked_account(record['account'])
    return record


def protect(data):
    import win32crypt
    return win32crypt.CryptProtectData(data, 'Jarvis Gmail identity link', None, None, None, 1)


def unprotect(data):
    import win32crypt
    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


class CredentialStore:
    def __init__(self, path=TOKEN_PATH): self.path = Path(path)

    @contextmanager
    def locked(self):
        # Cross-process: a manual link cannot be overwritten by a stale runtime
        # refresh. No credential lock is held during the interactive sign-in.
        import win32api, win32event
        name = 'Local\\JarvisGmail-' + hashlib.sha256(str(self.path.resolve()).casefold().encode()).hexdigest()[:24]
        handle = win32event.CreateMutex(None, False, name)
        held = False
        try:
            held = win32event.WaitForSingleObject(handle, 0) in (0, 0x80)
            if not held: raise GmailAuthError('busy', 'Another Gmail link/check is running. Try again after it finishes.')
            yield
        finally:
            if held: win32event.ReleaseMutex(handle)
            win32api.CloseHandle(handle)

    def save(self, record):
        validate_record(record)
        checked_account(record.get('account'))
        encrypted = protect(json.dumps(record).encode('utf-8'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.gmail-', delete=False) as stream:
                temporary = Path(stream.name); stream.write(encrypted); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)

    def load(self):
        try:
            with self.path.open('rb') as stream: encrypted = stream.read(65537)
            if len(encrypted) > 65536: raise ValueError('size')
            record = validate_record(json.loads(unprotect(encrypted)))
            if 'account' not in record: raise ValueError('missing_account')
            return record
        except FileNotFoundError:
            raise GmailAuthError('not_linked', 'Google account is not linked for Gmail setup. Run tools/link_gmail.py manually.') from None
        except Exception:
            raise GmailAuthError('credentials_unavailable', 'The saved Gmail link cannot be read by this Windows user. Run the manual link helper again.') from None

    def forget(self):
        self.path.unlink(missing_ok=True)


def checked_json(response, operation):
    if response.status_code in (400, 401, 403):
        raise GmailAuthError('reauthorization_required', operation + ': Google refused this authorization. Use the manual link helper again.')
    if response.status_code == 429:
        raise GmailAuthError('rate_limited', operation + ': Google rate limit reached. Try again later; no automatic retry was made.')
    if not 200 <= response.status_code < 300 or len(response.content) > 65536:
        raise GmailAuthError('connection_unavailable', operation + ': Google could not be reached successfully. No response body was logged.')
    try:
        result = response.json()
        if not isinstance(result, dict): raise ValueError('shape')
        return result
    except (ValueError, TypeError):
        raise GmailAuthError('invalid_response', operation + ': Google returned an unreadable response.') from None


def token_record(payload, config, previous=None, *, scopes=SCOPES):
    try:
        client = checked_client(config)
        expires = payload['expires_in']
        if payload.get('token_type', '').casefold() != 'bearer' or type(expires) is not int or not 0 < expires <= 86400:
            raise ValueError('token_type_or_expiry')
        record = {**client, 'access_token': payload['access_token'],
            'refresh_token': payload.get('refresh_token') or (previous or {}).get('refresh_token'),
            'scope': ' '.join(sorted(normalized_scopes(payload.get('scope', (previous or {}).get('scope'))))),
            'expires_at': time.time() + expires}
        if previous and 'account' in previous: record['account'] = dict(previous['account'])
        if scopes not in (SCOPES, READ_SCOPES, SEND_SCOPES):
            raise ValueError('unsupported_scope_request')
        granted = normalized_scopes(record['scope'])
        if not granted:
            raise GmailAuthError('permissions_unconfirmed', 'Google did not confirm which permissions were granted. Run the link helper again and review the consent screen.')
        if granted - scopes:
            raise GmailAuthError('unexpected_permissions', 'Google returned permissions beyond those requested by Jarvis. The helper requires the exact requested permissions.')
        if scopes - granted:
            labels = [(READ_SCOPE, 'read Gmail'), (SEND_SCOPE, 'send email'), ('openid', 'identify your Google account'),
                      ('https://www.googleapis.com/auth/userinfo.email', 'verify your email address')]
            missing = ', '.join(label for scope, label in labels if scope in scopes - granted)
            raise GmailAuthError('missing_permissions', 'Google did not grant permission to ' + missing +
                                 '. Run the helper again and select the requested permissions on the consent screen.')
        if not record['refresh_token']:
            raise GmailAuthError('offline_access_missing', 'Google did not return offline access for this account. Reconnect with the manual helper to enable background access.')
        return validate_record(record)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise GmailAuthError('invalid_grant', 'Google did not return the exact requested offline permissions. Nothing was saved. Approve the requested permissions using the manual helper.') from None


def checked_account(data):
    if (not isinstance(data, dict) or not isinstance(data.get('sub'), str) or not 1 <= len(data['sub']) <= 255
            or data.get('email_verified') is not True or not isinstance(data.get('email'), str)
            or len(data['email']) > 254 or not re.fullmatch(r'[^\s<>\x00-\x1f@]+@[^\s<>\x00-\x1f@]+', data['email'])):
        raise GmailAuthError('identity_unverified', 'Google did not confirm a verified email identity. The old link was kept.')
    if any(unicodedata.category(c) in {'Cc', 'Cf'} for c in data['sub'] + data['email']):
        raise GmailAuthError('identity_unverified', 'Google did not confirm a valid email identity. The old link was kept.')
    return {k: data[k] for k in ('sub', 'email', 'email_verified')}


def identity(client, record):
    return checked_account(checked_json(client.get(USERINFO_URL,
        headers={'Authorization': 'Bearer ' + record['access_token']}), 'Account check'))


def exchange_code(client, config, code, verifier, redirect_uri, *, scopes=SCOPES):
    payload = checked_json(client.post(TOKEN_URL, data={'grant_type': 'authorization_code',
        **checked_client(config), 'code': code, 'code_verifier': verifier, 'redirect_uri': redirect_uri}), 'Google sign-in')
    record = token_record(payload, config, scopes=scopes)
    record['account'] = identity(client, record)
    return record


def valid_record(client, store):
    record = store.load()
    refreshed = record['expires_at'] <= time.time() + 60
    if refreshed:
        payload = checked_json(client.post(TOKEN_URL, data={'grant_type': 'refresh_token',
            **checked_client(record), 'refresh_token': record['refresh_token']}), 'Token refresh')
        record = token_record(payload, record, previous=record, scopes=normalized_scopes(record['scope']))
    account = identity(client, record)
    if account['sub'] != record['account']['sub']:
        raise GmailAuthError('account_changed', 'The linked Google account identity changed. Run the manual link helper again.')
    record['account'] = account
    if refreshed:
        store.save(record)
    return record


def pkce_request(config, redirect_uri, *, scopes=SCOPES):
    if scopes not in (SCOPES, READ_SCOPES, SEND_SCOPES): raise ValueError('unsupported_scopes')
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    url = AUTH_URL + '?' + urlencode({'client_id': checked_client(config)['client_id'], 'response_type': 'code',
        'redirect_uri': redirect_uri, 'scope': 'openid email' + (' ' + READ_SCOPE if READ_SCOPE in scopes else '') + (' ' + SEND_SCOPE if SEND_SCOPE in scopes else ''), 'state': state,
        'code_challenge': challenge, 'code_challenge_method': 'S256', 'access_type': 'offline',
        'prompt': 'consent select_account', 'include_granted_scopes': 'false'})
    return verifier, state, url


def callback_result(target, state):
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.path != '/' or len(target) > 8192: raise ValueError('callback')
    values = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=16)
    states = values.get('state', [])
    if len(states) != 1 or not secrets.compare_digest(states[0], state): raise ValueError('state')
    if 'error' in values:
        return {'error': True}
    codes = values.get('code', [])
    if len(codes) != 1 or not 1 <= len(codes[0]) <= 4096: raise ValueError('code')
    return {'code': codes[0]}


class LoopbackServer(HTTPServer):
    allow_reuse_address = False
    def server_bind(self):
        if os.name == 'nt': self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
    def get_request(self):
        connection, address = super().get_request(); connection.settimeout(2); return connection, address
    def handle_error(self, *args): pass  # No callback/code tracebacks.


class CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        status, result = 400, None
        if self.headers.get_all('Host') == [f'127.0.0.1:{self.server.server_port}'] and self.server.result is None:
            try: result = callback_result(self.path, self.server.expected_state); status = 200
            except (ValueError, TypeError): pass
        if result is not None: self.server.result = result
        body = (b'Sign-in response received. Return to PowerShell to check whether linking succeeded.'
            if status == 200 else b'Invalid callback. Continue the original Google sign-in or return to PowerShell.')
        self.send_response(status)
        for name, value in {'Content-Type': 'text/plain; charset=utf-8', 'Content-Length': str(len(body)),
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'"}.items(): self.send_header(name, value)
        self.end_headers(); self.wfile.write(body)


def authorize(config, opener, *, timeout=180, scopes=SCOPES):
    try: server = LoopbackServer(('127.0.0.1', 0), CallbackHandler)
    except OSError:
        raise GmailAuthError('loopback_unavailable', 'Could not open the local sign-in callback listener. Try again.') from None
    with server:
        redirect = f'http://127.0.0.1:{server.server_port}/'
        verifier, state, url = pkce_request(config, redirect, scopes=scopes)
        server.expected_state, server.result, server.timeout = state, None, 0.5
        if not opener(url): raise GmailAuthError('browser_unavailable', 'Could not open Google sign-in in the default browser.')
        deadline = time.monotonic() + timeout
        while server.result is None and time.monotonic() < deadline: server.handle_request()
        if server.result is None: raise GmailAuthError('sign_in_timeout', 'Sign-in timed out. Run the helper again when ready.')
        if server.result.get('error'): raise GmailAuthError('sign_in_cancelled', 'Google sign-in was denied or cancelled. The old link was kept.')
        return server.result['code'], verifier, redirect


def http_client():
    return httpx.Client(timeout=httpx.Timeout(8, connect=2), follow_redirects=False, trust_env=False)
