import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from langchain_core.messages import AIMessage

from core import gmail_auth as auth
from core.gmail_connection import status, status_reply

CLIENT = {'client_id': '12345-synthetic.apps.googleusercontent.com', 'client_secret': 'synthetic-secret'}
ACCOUNT = {'sub': 'synthetic-subject', 'email': 'synthetic@example.com', 'email_verified': True}


def payload(**changes):
    return {'token_type': 'Bearer', 'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
        'scope': 'openid email', 'expires_in': 3600, **changes}


def record(**changes):
    return {**auth.token_record(payload(), CLIENT), 'account': dict(ACCOUNT), **changes}


class Store:
    def __init__(self, value=None): self.value, self.saved = value, []
    @contextmanager
    def locked(self): yield
    def load(self):
        if self.value is None: raise auth.GmailAuthError('not_linked', 'Google account not linked.')
        return self.value
    def save(self, value): self.value = value; self.saved.append(value)


def test_pkce_request_is_identity_only_offline_and_contains_no_secret():
    redirect = 'http://127.0.0.1:12345/'
    verifier, state, url = auth.pkce_request(CLIENT, redirect)
    query = parse_qs(urlsplit(url).query)
    assert query['scope'] == ['openid email']
    assert query['access_type'] == ['offline'] and query['include_granted_scopes'] == ['false']
    assert query['code_challenge'] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()]
    assert query['state'] == [state] and query['redirect_uri'] == [redirect]
    assert query['code_challenge_method'] == ['S256']
    assert 'synthetic-secret' not in url and verifier not in url
    assert auth.pkce_request(CLIENT, redirect)[:2] != (verifier, state)


@pytest.mark.parametrize('target', ['/other?state=good&code=x', '/?state=wrong&code=x',
    '/?state=good&state=good&code=x', '/?state=good&code=x&code=y', '/?state=good',
    'https://example.com/?state=good&code=x'])
def test_callback_rejects_forged_or_ambiguous_responses(target):
    with pytest.raises(ValueError): auth.callback_result(target, 'good')


def test_callback_error_is_static_and_not_provider_text():
    assert auth.callback_result('/?' + urlencode({'state': 'good', 'error': 'PRIVATE_PROVIDER_TEXT'}), 'good') == {'error': True}


def test_real_loopback_uses_dynamic_exact_host_state_and_no_callback_logging(capsys):
    with auth.LoopbackServer(('127.0.0.1', 0), auth.CallbackHandler) as server:
        server.result, server.expected_state = None, 'expected'
        thread = threading.Thread(target=lambda: [server.handle_request() for _ in range(3)], daemon=True)
        thread.start()
        def request(host, target):
            client = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            client.putrequest('GET', target, skip_host=True); client.putheader('Host', host); client.endheaders()
            response = client.getresponse(); body = response.read(); headers = dict(response.getheaders()); client.close()
            return response.status, body, headers
        assert request('example.com', '/?state=expected&code=PRIVATE_CODE')[0] == 400
        assert server.result is None
        assert request(f'127.0.0.1:{server.server_port}', '/?state=wrong&code=PRIVATE_CODE')[0] == 400
        code, body, headers = request(f'127.0.0.1:{server.server_port}', '/?state=expected&code=PRIVATE_CODE')
        thread.join(3)
        assert code == 200 and server.result == {'code': 'PRIVATE_CODE'}
        assert b'PRIVATE_CODE' not in body and headers['Cache-Control'] == 'no-store'
    captured = capsys.readouterr()
    assert 'PRIVATE_CODE' not in captured.out + captured.err


def test_client_json_is_desktop_only_and_cannot_redirect_tokens(tmp_path):
    path = tmp_path / 'client_secret_synthetic.json'
    config = {**CLIENT, 'auth_uri': 'https://accounts.google.com/o/oauth2/auth', 'token_uri': auth.TOKEN_URL}
    path.write_text(json.dumps({'installed': config}))
    assert auth.load_client_file(str(path)) == CLIENT
    for invalid in [{'web': config}, {'type': 'service_account', 'private_key': 'PRIVATE'},
        {'installed': {**config, 'token_uri': 'https://example.com/steal'}}]:
        path.write_text(json.dumps(invalid))
        with pytest.raises(auth.GmailAuthError) as caught: auth.load_client_file(str(path))
        assert 'PRIVATE' not in str(caught.value)


@pytest.mark.parametrize('changes', [{'scope': 'openid email https://www.googleapis.com/auth/gmail.readonly'},
    {'scope': ''}, {'refresh_token': ''}, {'access_token': 'bad\nheader'}, {'expires_in': True},
    {'expires_in': -1}, {'token_type': 'Basic'}])
def test_unexpected_mailbox_grants_or_invalid_tokens_are_not_saved(changes):
    with pytest.raises(auth.GmailAuthError): auth.token_record(payload(**changes), CLIENT)


@pytest.mark.parametrize('changes,code,reason', [
    ({'scope': 'openid email ' + auth.READ_SCOPE}, 'missing_permissions', 'send email'),
    ({'scope': 'openid email ' + auth.SEND_SCOPE}, 'missing_permissions', 'read Gmail'),
    ({'scope': ''}, 'permissions_unconfirmed', 'did not confirm'),
    ({'scope': 'openid email extra-private-scope'}, 'unexpected_permissions', 'beyond'),
    ({'refresh_token': None}, 'offline_access_missing', 'offline access'),
])
def test_reconnect_explains_which_consent_check_failed(changes, code, reason):
    data = payload(**{'scope': ' '.join(auth.SEND_SCOPES), **changes})
    with pytest.raises(auth.GmailAuthError) as caught:
        auth.token_record(data, CLIENT, scopes=auth.SEND_SCOPES)
    assert caught.value.code == code and reason in str(caught.value)
    assert 'synthetic-access' not in str(caught.value) and 'extra-private-scope' not in str(caught.value)


def test_exchange_checks_verified_email_using_only_token_and_userinfo_endpoints():
    calls = []
    def transport(request):
        calls.append(str(request.url))
        if str(request.url) == auth.TOKEN_URL:
            data = parse_qs(request.content.decode())
            assert data['client_secret'] == ['synthetic-secret'] and data['code_verifier'] == ['verifier']
            assert data['redirect_uri'] == ['http://127.0.0.1:12345/']
            return httpx.Response(200, json=payload())
        assert str(request.url) == auth.USERINFO_URL
        assert request.headers['Authorization'] == 'Bearer synthetic-access'
        return httpx.Response(200, json={**ACCOUNT, 'extra_private': 'NEVER_SAVE'})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = auth.exchange_code(client, CLIENT, 'code', 'verifier', 'http://127.0.0.1:12345/')
    assert result['account'] == ACCOUNT and 'NEVER_SAVE' not in json.dumps(result)
    assert calls == [auth.TOKEN_URL, auth.USERINFO_URL]


@pytest.mark.parametrize('account', [{**ACCOUNT, 'email_verified': False}, {**ACCOUNT, 'email': 'bad\nemail'},
    {**ACCOUNT, 'email': 'bad\u202e@example.com'}])
def test_unverified_or_control_bearing_identity_is_rejected(account):
    with pytest.raises(auth.GmailAuthError): auth.checked_account(account)


@pytest.mark.parametrize('rotate', [True, False])
def test_refresh_keeps_exact_identity_scopes_and_saves_only_after_identity_check(rotate):
    store = Store(record(expires_at=0))
    calls = []
    def transport(request):
        calls.append(str(request.url))
        if str(request.url) == auth.TOKEN_URL:
            data = parse_qs(request.content.decode())
            assert data['grant_type'] == ['refresh_token'] and data['refresh_token'] == ['synthetic-refresh']
            refreshed = payload(access_token='new-access')
            if rotate: refreshed['refresh_token'] = 'new-refresh'
            else: refreshed.pop('refresh_token'); refreshed.pop('scope')
            return httpx.Response(200, json=refreshed)
        assert not store.saved
        return httpx.Response(200, json=ACCOUNT)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = status(store=store, client=client)
    assert result['verified'] and not result['mailbox_access'] and not result['reading_enabled'] and not result['sending_enabled']
    assert store.saved[0]['refresh_token'] == ('new-refresh' if rotate else 'synthetic-refresh')
    assert 'new-access' not in json.dumps(result) and 'linked for Gmail setup' in status_reply(result)
    assert calls == [auth.TOKEN_URL, auth.USERINFO_URL]


def test_account_switch_or_invalid_refresh_does_not_overwrite_saved_identity():
    store = Store(record(expires_at=0))
    def transport(request):
        return httpx.Response(200, json=payload() if str(request.url) == auth.TOKEN_URL else {**ACCOUNT, 'sub': 'OTHER'})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = status(store=store, client=client)
    assert result['code'] == 'account_changed' and not store.saved


def test_unlinked_or_offline_check_never_opens_browser_or_claims_mailbox_access():
    client = MagicMock()
    assert status(store=Store(), client=client)['code'] == 'not_linked'
    client.get.assert_not_called(); client.post.assert_not_called()
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503, text='PRIVATE_TOKEN_RESPONSE'))) as client:
        result = status(store=Store(record()), client=client)
    assert not result['verified'] and 'PRIVATE' not in json.dumps(result)


@pytest.mark.skipif(os.name != 'nt', reason='Windows credential encryption')
def test_actual_dpapi_roundtrip_and_mutex_with_synthetic_credentials(tmp_path):
    store = auth.CredentialStore(tmp_path / 'gmail.dpapi')
    item = record()
    with store.locked(): store.save(item)
    assert b'synthetic-access' not in store.path.read_bytes() and b'synthetic-secret' not in store.path.read_bytes()
    with store.locked(): assert store.load() == item
    assert list(tmp_path.iterdir()) == [store.path]
    with store.locked(): store.forget()
    assert not store.path.exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows named mutex')
def test_competing_process_cannot_refresh_or_replace_locked_link(tmp_path):
    store = auth.CredentialStore(tmp_path / 'gmail.dpapi')
    script = """
import sys
from core.gmail_auth import CredentialStore, GmailAuthError
try:
    with CredentialStore(sys.argv[1]).locked():
        raise AssertionError('Competing process acquired lock')
except GmailAuthError as error:
    assert error.code == 'busy'
"""
    with store.locked():
        child = subprocess.run([sys.executable, '-c', script, str(store.path)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10)
    assert child.returncode == 0, child.stderr


def test_manual_helper_check_and_forget_never_open_browser(monkeypatch, capsys):
    from tools import link_gmail
    store = MagicMock()
    monkeypatch.setattr(link_gmail, 'CredentialStore', lambda: store)
    monkeypatch.setattr(link_gmail, 'status', lambda **kwargs: {'verified': True, 'mailbox_access': False})
    browser = MagicMock(side_effect=AssertionError('No sign-in during check/forget'))
    monkeypatch.setattr(link_gmail.webbrowser, 'open', browser)
    assert link_gmail.main(['--check']) == 0
    store.save.assert_not_called(); store.forget.assert_not_called()
    assert link_gmail.main(['--forget']) == 0
    store.forget.assert_called_once()
    browser.assert_not_called()
    assert 'mailbox_access' in capsys.readouterr().out


def test_manual_sign_in_failure_preserves_old_link_and_hides_provider_details(monkeypatch, capsys):
    from tools import link_gmail
    store = MagicMock()
    monkeypatch.setattr(link_gmail, 'CredentialStore', lambda: store)
    monkeypatch.setattr('builtins.input', lambda prompt: 'synthetic-path')
    monkeypatch.setattr(link_gmail, 'load_client_file', lambda path: CLIENT)
    monkeypatch.setattr(link_gmail, 'authorize', lambda *args: ('synthetic-code', 'verifier', 'http://127.0.0.1:12345/'))
    monkeypatch.setattr(link_gmail, 'exchange_code', MagicMock(side_effect=RuntimeError('PRIVATE_TOKEN_BODY')))
    monkeypatch.setattr(link_gmail, 'http_client', MagicMock())
    assert link_gmail.main([]) == 1
    store.save.assert_not_called(); store.forget.assert_not_called()
    assert 'PRIVATE_TOKEN_BODY' not in capsys.readouterr().out


def test_encryption_failure_preserves_old_file_without_plaintext_temporary(tmp_path, monkeypatch):
    store = auth.CredentialStore(tmp_path / 'gmail.dpapi'); store.path.write_bytes(b'old-encrypted')
    monkeypatch.setattr(auth, 'protect', MagicMock(side_effect=OSError('PRIVATE')))
    with pytest.raises(OSError): store.save(record())
    assert store.path.read_bytes() == b'old-encrypted' and list(tmp_path.iterdir()) == [store.path]


def test_downloaded_client_secret_file_is_protected_from_generic_file_tools(tmp_path):
    from core.file_operations import checked_path
    path = tmp_path / 'client_secret_synthetic.json'; path.write_text('PRIVATE')
    with pytest.raises(PermissionError): checked_path(str(path))


@pytest.mark.asyncio
async def test_gmail_tool_and_checked_routing_do_not_claim_inbox_access(monkeypatch):
    from tools import gmail_tools
    from core.nodes import os_agent, supervisor_node
    safe_result = {'operation': 'gmail_connection', 'verified': True, 'status': 'success',
        'code': 'identity_linked', 'identity_only': True, 'mailbox_access': False, 'account_email': ACCOUNT['email']}
    probe = MagicMock(return_value=safe_result)
    monkeypatch.setattr(gmail_tools, 'status', probe)
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{'name': 'gmail_connection_status', 'args': {}, 'id': 'status'}]))
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Is Gmail connected?', 'input_source': 'gui', 'session_id': 'gmail-test', 'request_id': 'status', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    assert 'gmail_connection_status' in route['supervisor_task']
    result = await os_agent.run_os_agent(state)
    item = result['completed_subtasks'][0]
    assert item['status'] == 'succeeded' and item['connection_checked']
    assert 'no inbox or sending permissions' in item['summary']
    assert model.ainvoke.call_count == 1 and probe.call_count == 1


@pytest.mark.asyncio
async def test_automation_and_unrequested_status_probe_are_rejected(monkeypatch):
    from tools import gmail_tools
    from core.agent_contracts import Execution, current_execution
    probe = MagicMock(side_effect=AssertionError('No provider call'))
    monkeypatch.setattr(gmail_tools, 'status', probe)
    for source, goal in [('internal_schedule', 'Is Gmail connected?'), ('gui', 'Read Gmail messages')]:
        token = current_execution.set(Execution(deadline=time.monotonic() + 30, max_calls=1, owner='one',
            request_id='check', input_source=source, user_goal=goal))
        try: result = json.loads(await gmail_tools.gmail_connection_status.ainvoke({}))
        finally: current_execution.reset(token)
        assert not result['verified']
    probe.assert_not_called()


def test_status_is_not_promoted_to_long_term_memory():
    from core import memory
    assert memory.should_commit({'completed_subtasks': [{'status': 'succeeded', 'evidence': [{'tool': 'gmail_connection_status'}]}]}) is False
