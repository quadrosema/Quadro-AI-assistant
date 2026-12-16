import base64
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from core import spotify_auth as auth

CLIENT_ID = 'a' * 32


def payload(**changes):
    return {'access_token': 'private-access', 'refresh_token': 'private-refresh',
            'scope': ' '.join(auth.SCOPES), 'token_type': 'Bearer', 'expires_in': 3600, **changes}


def test_pkce_uses_s256_fresh_state_no_client_secret():
    verifier, state, url = auth.pkce_request(CLIENT_ID)
    query = parse_qs(urlsplit(url).query)
    assert 43 <= len(verifier) <= 128
    assert query['code_challenge'] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()]
    assert query['redirect_uri'] == [auth.REDIRECT_URI]
    assert query['state'] == [state]
    assert query['code_challenge_method'] == ['S256']
    assert query['response_type'] == ['code']
    assert not {'client_secret', 'code_verifier'} & query.keys()
    assert auth.pkce_request(CLIENT_ID)[:2] != (verifier, state)


@pytest.mark.parametrize('target', [
    '/callback?state=wrong&code=private', '/callback?state=good&state=good&code=private',
    '/callback?state=good&code=a&code=b', '/callback?state=good&code=',
    '/favicon.ico', 'https://attacker.invalid/callback?state=good&code=private',
    '/callback?state=good&code=' + 'x' * 5000,
])
def test_callback_rejects_forged_or_ambiguous_requests(target):
    with pytest.raises(ValueError):
        auth.callback_result(target, 'good')


def test_callback_denial_has_no_reflected_error_message():
    result = auth.callback_result('/callback?state=good&error=private-token', 'good')
    assert 'private-token' not in result['error']
    assert auth.callback_result('/callback?state=good&code=one-time', 'good') == {'code': 'one-time'}


def test_callback_http_validation_and_no_code_logging(capsys):
    # Real loopback HTTP with a random test port; production remains fixed 8767.
    with auth.LoopbackServer(('127.0.0.1', 0), auth.CallbackHandler) as server:
        server.expected_state, server.result = 'expected', None
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for host, state, status in [('attacker.invalid', 'expected', 400),
                                         ('127.0.0.1:8767', 'forged', 400),
                                         ('127.0.0.1:8767', 'expected', 200)]:
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as conn:
                    conn.request('GET', '/callback?' + urlencode({'state': state, 'code': 'private-code'}), headers={'Host': host})
                    response = conn.getresponse()
                    assert response.status == status
                    assert response.getheader('Cache-Control') == 'no-store'
                    assert b'private-code' not in response.read()
            assert server.result == {'code': 'private-code'}
        finally:
            server.shutdown()
            worker.join(3)
    assert 'private-code' not in repr(capsys.readouterr())


def test_exchange_posts_pkce_not_secret():
    def handle(request):
        assert str(request.url) == auth.TOKEN_URL
        body = parse_qs(request.content.decode())
        assert body['code_verifier'] == ['verifier']
        assert body['redirect_uri'] == [auth.REDIRECT_URI]
        assert body['code'] == ['private-code']
        assert 'client_secret' not in body
        assert 'Authorization' not in request.headers
        return httpx.Response(200, json=payload())
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        record = auth.exchange_code(client, CLIENT_ID, 'private-code', 'verifier')
    assert record['refresh_token'] == 'private-refresh'
    assert record['expires_at'] > time.time()


@pytest.mark.parametrize('changes', [{'scope': ''}, {'refresh_token': ''}, {'expires_in': -1},
                                     {'expires_in': True}, {'token_type': 'Basic'}, {'access_token': None}])
def test_invalid_tokens_never_become_saved_credentials(changes):
    with pytest.raises(auth.SpotifyAuthError) as exc:
        auth.token_record(payload(**changes), CLIENT_ID)
    assert 'private-' not in str(exc.value)


@pytest.mark.skipif(os.name != 'nt', reason='Windows DPAPI')
def test_actual_dpapi_roundtrip_has_no_plaintext_file(tmp_path):
    store = auth.TokenStore(tmp_path / 'credential.dpapi')
    record = auth.token_record(payload(), CLIENT_ID)
    store.save(record)
    raw = store.path.read_bytes()
    assert b'private-access' not in raw and b'private-refresh' not in raw
    assert store.load() == record
    assert list(tmp_path.iterdir()) == [store.path]


def test_failed_encryption_preserves_old_credentials(tmp_path, monkeypatch):
    store = auth.TokenStore(tmp_path / 'credentials')
    store.path.write_bytes(b'old-encrypted-record')
    def fail(data):
        raise OSError('Encryption unavailable')
    monkeypatch.setattr(auth, 'protect', fail)
    with pytest.raises(OSError):
        store.save({'access_token': 'never-on-disk'})
    assert store.path.read_bytes() == b'old-encrypted-record'
    assert len(list(tmp_path.iterdir())) == 1


def test_unreadable_credentials_fail_without_leaking_content(tmp_path):
    store = auth.TokenStore(tmp_path / 'credentials')
    with pytest.raises(auth.SpotifyAuthError, match='not linked'):
        store.load()
    store.path.write_bytes(b'private-access private-refresh')
    with pytest.raises(auth.SpotifyAuthError) as exc:
        store.load()
    assert 'private-' not in str(exc.value)


class MemoryStore:
    def __init__(self, record):
        self.record, self.saved = record, []
    def load(self): return self.record
    def save(self, value): self.saved.append(value)


@pytest.mark.parametrize('rotate', [True, False])
def test_refresh_retains_or_rotates_token_before_api_use(rotate):
    record = auth.token_record(payload(), CLIENT_ID)
    record['expires_at'] = 0
    store = MemoryStore(record)
    def handle(request):
        body = parse_qs(request.content.decode())
        assert body == {'grant_type': ['refresh_token'], 'client_id': [CLIENT_ID], 'refresh_token': ['private-refresh']}
        refreshed = payload(access_token='new-access', refresh_token='new-refresh')
        if not rotate:
            del refreshed['refresh_token']
            del refreshed['scope']
        return httpx.Response(200, json=refreshed)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        updated = auth.valid_record(client, store)
    assert updated['refresh_token'] == ('new-refresh' if rotate else 'private-refresh')
    assert store.saved == [updated]


def test_unexpired_token_needs_no_request():
    record = auth.token_record(payload(), CLIENT_ID)
    store = MemoryStore(record)
    def fail(request): raise AssertionError('Unexpected network request')
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        assert auth.valid_record(client, store) is record
    assert not store.saved


@pytest.mark.parametrize('status', [400, 401, 403, 429, 500, 302])
def test_errors_never_print_response_tokens(status):
    with pytest.raises(auth.SpotifyAuthError) as exc:
        auth.checked_response(httpx.Response(status, json={'error': 'private-access'}), 'Sign-in')
    assert 'private-access' not in str(exc.value)


def test_readiness_makes_only_read_requests_and_does_not_expose_metadata():
    paths = []
    def handle(request):
        assert request.method == 'GET'
        assert request.url.host == 'api.spotify.com'
        assert request.headers['Authorization'] == 'Bearer private-access'
        paths.append(request.url.path)
        if request.url.path.endswith('devices'):
            data = {'devices': [{'name': 'private-device', 'type': 'Computer'}]}
        elif request.url.path.endswith('search'):
            data = {'tracks': {'items': [{'name': 'private-song'}]}}
        else:
            data = {'items': [{'name': 'private-playlist'}], 'total': 8}
        return httpx.Response(200, json=data)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        report = auth.readiness(client, auth.token_record(payload(), CLIENT_ID))
    assert len(paths) == 3
    assert report == {'devices': {'ok': True, 'available': 1, 'computers': 1},
                      'search': {'ok': True, 'matches': 1}, 'playlists': {'ok': True, 'total': 8}}
    assert 'private-' not in json.dumps(report)


def test_quota_failure_stops_further_checks_without_retries():
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(429, json={'error': 'private-access'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        report = auth.readiness(client, auth.token_record(payload(), CLIENT_ID))
    assert len(calls) == 1
    assert report['devices']['ok'] is False
    assert 'private-' not in json.dumps(report)
