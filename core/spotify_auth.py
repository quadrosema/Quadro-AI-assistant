"""Explicit, local Spotify account linking. No LLM, playback or desktop control.

PKCE needs a public Client ID, never a Client Secret. Credentials are encrypted
for the current Windows user with DPAPI before any file is written.
"""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

REDIRECT_URI = 'http://127.0.0.1:8767/callback'
SCOPES = frozenset({'user-read-playback-state', 'user-modify-playback-state',
                    'playlist-read-private', 'playlist-read-collaborative'})
TOKEN_URL = 'https://accounts.spotify.com/api/token'
TOKEN_PATH = Path(__file__).resolve().parents[1] / 'data' / 'spotify_account.dpapi'


class SpotifyAuthError(Exception):
    """Messages are safe for the terminal: no tokens, codes or HTTP bodies."""


def client_id_checked(value):
    value = value.strip()
    if not re.fullmatch(r'[0-9a-fA-F]{32}', value):
        raise SpotifyAuthError('Copy the 32-character Client ID from Spotify app Settings, not the Client Secret.')
    return value


def pkce_request(client_id):
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    url = 'https://accounts.spotify.com/authorize?' + urlencode({
        'client_id': client_id_checked(client_id), 'response_type': 'code',
        'redirect_uri': REDIRECT_URI, 'scope': ' '.join(sorted(SCOPES)),
        'state': state, 'code_challenge_method': 'S256', 'code_challenge': challenge})
    return verifier, state, url


def callback_result(target, expected_state):
    """Invalid/unrelated callbacks do not consume the one-time sign-in."""
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.path != '/callback' or len(target) > 8192:
        raise ValueError('Unexpected callback path')
    params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12)
    states = params.get('state', [])
    if len(states) != 1 or not secrets.compare_digest(states[0], expected_state):
        raise ValueError('Invalid callback state')
    if 'error' in params:
        return {'error': 'Spotify sign-in was denied or cancelled. Run the link command again when ready.'}
    codes = params.get('code', [])
    if len(codes) != 1 or not codes[0] or len(codes[0]) > 4096:
        raise ValueError('Missing or duplicate code')
    return {'code': codes[0]}


class LoopbackServer(HTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address

    def handle_error(self, request, client_address):
        # Base HTTPServer's traceback may contain a credential-bearing request.
        pass


class CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log the callback URL (it contains an authorization code).

    def reply(self, status, text):
        body = text.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get_all('Host') != ['127.0.0.1:8767'] or self.server.result is not None:
            self.reply(400, 'Unexpected callback. Return to the PowerShell sign-in helper.')
            return
        try:
            result = callback_result(self.path, self.server.expected_state)
        except (ValueError, TypeError):
            self.reply(400, 'Invalid callback. Continue sign-in from the original Spotify authorization page.')
            return
        self.server.result = result
        self.reply(200, 'Spotify sign-in received. Return to PowerShell to check whether linking succeeded. You may close this tab.')


def receive_code(state, authorization_url, opener, timeout=180):
    try:
        server = LoopbackServer(('127.0.0.1', 8767), CallbackHandler)
    except OSError:
        raise SpotifyAuthError('Cannot listen on local port 8767. Close another Spotify link helper, then try again.') from None
    with server:
        server.expected_state, server.result, server.timeout = state, None, 0.5
        if not opener(authorization_url):
            raise SpotifyAuthError('Could not open the sign-in browser. Check your default browser, then run the helper again.')
        deadline = time.monotonic() + timeout
        while server.result is None and time.monotonic() < deadline:
            server.handle_request()
        if server.result is None:
            raise SpotifyAuthError('Sign-in timed out after three minutes. Run the link command again.')
        if 'error' in server.result:
            raise SpotifyAuthError(server.result['error'])
        return server.result['code']


def protect(data):
    if os.name != 'nt':
        raise SpotifyAuthError('This account-link helper requires Windows credential encryption.')
    import win32crypt
    return win32crypt.CryptProtectData(data, 'Jarvis Spotify account', None, None, None, 1)


def unprotect(data):
    if os.name != 'nt':
        raise SpotifyAuthError('This account-link helper requires Windows credential encryption.')
    import win32crypt
    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


class TokenStore:
    def __init__(self, path=TOKEN_PATH):
        self.path = Path(path)

    def save(self, record):
        # Encrypt in memory first; no plaintext temporary file or fallback.
        encrypted = protect(json.dumps(record).encode('utf-8'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.spotify-', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def load(self):
        try:
            with self.path.open('rb') as stream:
                encrypted = stream.read(65537)
            if len(encrypted) > 65536:
                raise ValueError('Invalid credential length')
            record = json.loads(unprotect(encrypted))
            client_id_checked(record['client_id'])
            if (not isinstance(record['access_token'], str) or not record['access_token']
                    or not isinstance(record['refresh_token'], str) or not record['refresh_token']
                    or type(record['expires_at']) not in (int, float)
                    or not SCOPES <= set(record['scope'].split())):
                raise ValueError('Invalid credential fields')
            return record
        except FileNotFoundError:
            raise SpotifyAuthError('Spotify account is not linked. Run this helper without --check first.') from None
        except Exception:
            raise SpotifyAuthError('Stored Spotify credentials cannot be read by this Windows user. Run the link helper again.') from None


def checked_response(response, operation):
    if response.status_code == 429:
        raise SpotifyAuthError(f'{operation}: Spotify rate/quota limit reached. Wait before trying again; no automatic retry was made.')
    if response.status_code in (401, 403):
        raise SpotifyAuthError(f'{operation}: Spotify refused access (HTTP {response.status_code}). Check app access, Premium and granted permissions; relink if necessary.')
    if not 200 <= response.status_code < 300:
        raise SpotifyAuthError(f'{operation}: Spotify returned HTTP {response.status_code}. No response body was logged.')
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError('Expected object')
        return result
    except (ValueError, TypeError):
        raise SpotifyAuthError(f'{operation}: Spotify returned an unreadable response.') from None


def token_record(payload, client_id, previous=None):
    try:
        access = payload['access_token']
        refresh = payload.get('refresh_token') or (previous or {}).get('refresh_token')
        scope = payload.get('scope', (previous or {}).get('scope', ''))
        expires = payload['expires_in']
        if (payload.get('token_type', '').lower() != 'bearer' or not isinstance(access, str) or not access
                or not isinstance(refresh, str) or not refresh or type(expires) is not int
                or not 0 < expires <= 86400 or not SCOPES <= set(scope.split())):
            raise ValueError('Invalid token response')
        record = {'client_id': client_id_checked(client_id), 'access_token': access,
                  'refresh_token': refresh, 'scope': scope, 'expires_at': time.time() + expires}
        if previous and 'target_device' in previous:
            record['target_device'] = previous['target_device']
        return record
    except (KeyError, ValueError, AttributeError, TypeError):
        raise SpotifyAuthError('Spotify did not return valid credentials with all requested permissions. Nothing was saved; authorize the requested permissions and try again.') from None


def exchange_code(client, client_id, code, verifier):
    response = client.post(TOKEN_URL, data={'grant_type': 'authorization_code',
        'client_id': client_id_checked(client_id), 'code': code, 'code_verifier': verifier,
        'redirect_uri': REDIRECT_URI})
    return token_record(checked_response(response, 'Spotify sign-in'), client_id)


def valid_record(client, store):
    record = store.load()
    if record['expires_at'] > time.time() + 60:
        return record
    response = client.post(TOKEN_URL, data={'grant_type': 'refresh_token',
        'client_id': record['client_id'], 'refresh_token': record['refresh_token']})
    updated = token_record(checked_response(response, 'Spotify token refresh'), record['client_id'], record)
    store.save(updated)  # Preserve rotated refresh tokens before another API call.
    return updated


def readiness(client, record):
    """Read-only access probes. Never transfer, start or change playback."""
    headers = {'Authorization': 'Bearer ' + record['access_token']}
    probes = [
        ('devices', '/me/player/devices', None),
        ('search', '/search', {'q': 'track:Imagine artist:John Lennon', 'type': 'track', 'limit': 1}),
        ('playlists', '/me/playlists', {'limit': 1}),
    ]
    report = {}
    for name, path, params in probes:
        try:
            result = checked_response(client.get('https://api.spotify.com/v1' + path,
                                      headers=headers, params=params), name)
            if name == 'devices':
                devices = result.get('devices')
                if not isinstance(devices, list):
                    raise SpotifyAuthError('devices: Spotify returned an unreadable device list.')
                report[name] = {'ok': True, 'available': len(devices),
                                'computers': sum(d.get('type') == 'Computer' for d in devices if isinstance(d, dict))}
            elif name == 'search':
                tracks = result.get('tracks', {}).get('items')
                if not isinstance(tracks, list):
                    raise SpotifyAuthError('search: Spotify returned an unreadable track list.')
                report[name] = {'ok': True, 'matches': len(tracks)}
            else:
                if not isinstance(result.get('items'), list):
                    raise SpotifyAuthError('playlists: Spotify returned an unreadable playlist list.')
                report[name] = {'ok': True, 'total': result.get('total')}
        except SpotifyAuthError as exc:
            report[name] = {'ok': False, 'reason': str(exc)}
            if 'rate/quota limit' in str(exc):
                break
    return report


def http_client():
    # Do not forward credentials through environment-configured proxies or HTTP redirects.
    return httpx.Client(timeout=10, follow_redirects=False, trust_env=False)
