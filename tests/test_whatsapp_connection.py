import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import whatsapp_connection as wa
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def snapshot(**changes):
    return {'protocol': 1, 'mode': 'connection_only', 'instance': 'a' * 32,
            'phase': 'connected', 'connected': True, 'saved_session': True,
            'qr_available': False, 'code': '', **changes}


def test_status_validates_and_strips_private_extra_fields():
    result = wa.clean_status(snapshot(phone='private-number', token='private-token', chats=['private-chat']), 'a' * 32)
    assert result['verified'] and result['connected']
    assert 'private' not in json.dumps(result)
    assert 'instance' not in result


def test_status_only_advertises_reading_when_the_running_companion_supports_it():
    old = wa.clean_status(snapshot(mode='reviewed_send'), 'a' * 32)
    new = wa.clean_status(snapshot(mode='reviewed_send', message_reading=True), 'a' * 32)
    assert 'reading and summaries' not in wa.status_reply(old)
    assert 'reading and summaries' in wa.status_reply(new)


@pytest.mark.parametrize('changes', [{'instance': 'wrong'}, {'mode': 'messaging'}, {'phase': 'invented'},
    {'connected': 1}, {'connected': True, 'phase': 'pairing'}, {'code': 'private-account-info'}])
def test_invalid_status_cannot_claim_success(changes):
    with pytest.raises(ValueError): wa.clean_status(snapshot(**changes), 'a' * 32)


def test_dpapi_endpoint_is_local_and_status_never_exposes_credential(tmp_path):
    path = tmp_path / 'endpoint.json'
    secret = 'f' * 64
    path.write_text(json.dumps({'port': 35000, 'instance': 'a' * 32, 'token': wa.protect_token(secret)}))
    assert secret not in path.read_text()
    calls = []
    def handle(request):
        calls.append(request)
        assert str(request.url) == 'http://127.0.0.1:35000/status'
        assert request.method == 'GET' and request.headers['Authorization'] == 'Bearer ' + secret
        return httpx.Response(200, json=snapshot())
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = wa.status(path, client=client)
    assert result['connected'] and len(calls) == 1 and secret not in json.dumps(result)


def test_not_running_is_distinct_from_connected_and_does_not_start_anything(tmp_path):
    result = wa.status(tmp_path / 'missing')
    assert result['phase'] == 'not_running' and not result['connected']
    assert 'not running' in wa.status_reply(result)


def test_corrupt_endpoint_error_does_not_print_file_content(tmp_path):
    path = tmp_path / 'endpoint.json'
    path.write_text('private session contents')
    result = wa.status(path)
    assert not result['verified'] and 'private session' not in json.dumps(result)


def test_live_connection_failure_does_not_claim_cached_success(tmp_path):
    path = tmp_path / 'endpoint.json'
    path.write_text(json.dumps({'port': 35000, 'instance': 'a' * 32, 'token': wa.protect_token('f' * 64)}))
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403))) as client:
        result = wa.status(path, client=client)
    assert not result['verified'] and not result['connected']


def test_private_profile_acl_allows_only_current_user_and_system(tmp_path):
    import win32security
    from core.whatsapp_companion import private_state_root
    path = private_state_root(tmp_path / 'whatsapp')
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                                   win32security.DACL_SECURITY_INFORMATION)
    assert descriptor.GetSecurityDescriptorDacl().GetAceCount() == 2
    assert descriptor.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED


@pytest.mark.asyncio
async def test_real_os_subgraph_connection_summary_uses_status_evidence(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent
    from tools import whatsapp_tools
    monkeypatch.setattr(whatsapp_tools, 'status', lambda: wa.clean_status(snapshot(phase='pairing', connected=False, qr_available=True), 'a' * 32))
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[
        {'id': 'wa-status', 'name': 'whatsapp_connection_status', 'args': {}}]), AIMessage(content='I sent the message.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    result = await os_agent.run_os_agent({'goal': 'Is WhatsApp connected?', 'session_id': 'wa-test',
                                        'request_id': 'wa-input', 'input_source': 'gui'})
    subtask = result['completed_subtasks'][0]
    assert subtask['connection_checked'] and 'needs pairing' in subtask['summary']
    assert 'sent the message' not in subtask['summary']


@pytest.mark.asyncio
async def test_supervisor_retains_checked_connection_reply():
    from core.nodes import supervisor_node
    result = await supervisor_node.run_supervisor({'goal': 'Is WhatsApp connected?', 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Check connection', 'depends_on': []}],
        'completed_subtasks': [{'task_id': 't1', 'status': 'succeeded', 'connection_checked': True,
                               'summary': 'WhatsApp needs pairing.'}]})
    assert result['messages'][0].content == 'WhatsApp needs pairing.'


def test_only_narrow_whatsapp_tools_are_bound():
    from tools.whatsapp_tools import WHATSAPP_TOOLS
    assert [tool.name for tool in WHATSAPP_TOOLS] == ['whatsapp_connection_status', 'whatsapp_find_chat', 'whatsapp_draft', 'whatsapp_send_draft', 'whatsapp_read_messages', 'whatsapp_draft_reply', 'whatsapp_prepare_attachment', 'whatsapp_unread_chats']


def test_failed_stop_explains_saved_session_recovery():
    result = wa.clean_status(snapshot(phase='error', connected=False, code='stop_unverified'), 'a' * 32)
    reply = wa.status_reply(result)
    assert 'did not stop cleanly' in reply and 'Quit' in reply and 'saved session' in reply
    assert 'Check the connection panel' not in reply


def test_panel_clears_qr_after_pairing_and_cannot_restore_late_qr(qapp):
    from PySide6.QtCore import QTimer
    from interfaces import whatsapp_pairing as panel_module
    class Reader:
        def __init__(self, *args):
            self.ready = MagicMock(); self.failed = MagicMock()
        def start(self): pass
        def wait(self, *args): pass
    monkey = pytest.MonkeyPatch()
    monkey.setattr(panel_module, 'EndpointReader', Reader)
    companion = MagicMock(instance='a' * 32, token='f' * 64)
    panel = panel_module.PairingPanel(companion, autoconnect=False)
    try:
        panel.qr_label.setText('Test QR placeholder')
        panel.show_status(wa.clean_status(snapshot(), 'a' * 32))
        assert panel.qr_label.text() == 'Connected' and panel.allow_qr is False
        assert panel.logout_button.isEnabled() and not panel.connect_button.isEnabled()
        panel.show_status(wa.clean_status(snapshot(phase='stopped', connected=False), 'a' * 32))
        assert panel.qr_label.text() == 'Disconnected' and panel.connect_button.isEnabled()
    finally:
        panel.cleanup(); panel.deleteLater(); qapp.processEvents(); monkey.undo()
