import base64
import json
import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.whatsapp_attachments import attachment_snapshot
from core.whatsapp_drafts import WhatsAppDrafts, draft_reply
from core.whatsapp_sending import send_attachment, send_reply


def lookup(name):
    return {'status': 'success', 'verified': True, 'matches': [
        {'name': name, 'kind': 'individual', 'ref': 'a' * 24}], 'has_more': False, '_instance': 'b' * 32}


@pytest.fixture
def file(tmp_path):
    path = tmp_path / 'synthetic.txt'
    path.write_bytes(b'SYNTHETIC TEST ONLY')
    return path


def accepted(*args):
    return {'operation': 'reviewed_send', 'attachment': True, 'status': 'success', 'verified': True,
        'delivery_verified': False, 'code': 'accepted'}


def prepare(drafts, file, request='prepare'):
    return drafts.prepare_attachment(recipient='Test', path=str(file), caption='Exact\nمرحبا', owner='one', request_id=request)


def review(drafts, result, request='prepare'):
    item = result['draft']
    drafts.mark_reviewed('one', item['revision'], request, item['preview_id'])


def send(drafts, request='send', **kwargs):
    return drafts.send(owner='one', request_id=request, goal='Send it', input_source='gui', **kwargs)


def test_attachment_requires_checked_prior_preview_and_never_sends_text_or_duplicates(file):
    text_sender = MagicMock(side_effect=AssertionError('No caption-only send'))
    media_sender = MagicMock(side_effect=accepted)
    drafts = WhatsAppDrafts(lookup, sender=text_sender, attachment_sender=media_sender)
    initial = prepare(drafts, file)
    assert initial['sending_enabled'] and 'Review this attachment' in draft_reply(initial)
    assert send(drafts)['code'] == 'review_required'
    review(drafts, initial)
    assert send(drafts, request='prepare')['code'] == 'review_required'
    assert drafts.send(owner='two', request_id='send', goal='Send it', input_source='gui')['code'] == 'review_required'
    for source in ['internal_schedule', 'system', 'background_task', '']:
        assert drafts.send(owner='one', request_id='send', goal='Send it', input_source=source)['code'] == 'review_required'
    assert send(drafts)['code'] == 'accepted'
    assert send(drafts, request='again')['code'] == 'accepted'
    assert media_sender.call_count == 1
    args = media_sender.call_args.args
    assert args[0] == 'a' * 24 and args[1] == initial['draft']['attachment'] and args[2] == 'Exact\nمرحبا'
    assert len(args[3]) == 32
    text_sender.assert_not_called()
    assert 'Attachment and caption submitted' in draft_reply(drafts.apply('show', owner='one'))


def test_caption_edit_invalidates_review_and_file_is_held(file):
    sender = MagicMock(side_effect=accepted)
    drafts = WhatsAppDrafts(lookup, attachment_sender=sender)
    initial = prepare(drafts, file); review(drafts, initial)
    changed = drafts.prepare_attachment('edit', caption='', owner='one')
    assert changed['draft']['attachment'] == initial['draft']['attachment']
    assert send(drafts)['code'] == 'review_required'
    review(drafts, changed, 'show')
    assert send(drafts)['code'] == 'accepted' and sender.call_args.args[2] == ''


def test_byte_change_even_with_same_size_and_restored_mtime_requires_reprepare(file):
    drafts = WhatsAppDrafts(lookup, attachment_sender=MagicMock(side_effect=accepted))
    first = prepare(drafts, file)
    info = file.stat()
    file.write_bytes(b'X' * info.st_size)
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert first['draft']['attachment']['size_bytes'] == file.stat().st_size
    assert drafts.apply('show', owner='one')['code'] == 'attachment_changed'
    assert send(drafts)['code'] == 'review_required'
    drafts.attachment_sender.assert_not_called()


def test_changed_file_after_review_never_reaches_transport(file, monkeypatch):
    from core import whatsapp_sending
    endpoint = MagicMock(side_effect=AssertionError('No HTTP setup on changed file'))
    monkeypatch.setattr(whatsapp_sending, 'endpoint', endpoint)
    drafts = WhatsAppDrafts(lookup, attachment_sender=send_attachment)
    initial = prepare(drafts, file); review(drafts, initial)
    file.write_bytes(b'DIFFERENT')
    result = send(drafts)
    assert result['code'] == 'attachment_changed' and not result['verified']
    endpoint.assert_not_called()
    assert drafts.apply('show', owner='one')['code'] == 'attachment_changed'


@pytest.mark.parametrize('code', ['outcome_unknown', 'conflict', 'raises'])
def test_uncertainty_never_retries_attachment(file, code):
    sender = MagicMock(side_effect=RuntimeError('private') if code == 'raises' else lambda *args: {**accepted(), 'code': code, 'verified': False, 'status': 'error'})
    drafts = WhatsAppDrafts(lookup, attachment_sender=sender)
    initial = prepare(drafts, file); review(drafts, initial)
    result = send(drafts)
    assert result['code'] == ('outcome_unknown' if code == 'raises' else code)
    send(drafts, request='again')
    assert sender.call_count == 1


def test_transport_sends_exact_snapshot_without_local_path_in_payload(file, monkeypatch):
    from core import whatsapp_sending
    monkeypatch.setattr(whatsapp_sending, 'endpoint', lambda path: (8765, 'b' * 32, 'c' * 64))
    snapshot = attachment_snapshot(str(file))
    def transport(request):
        assert request.url.path == '/attachments/send'
        body = json.loads(request.content)
        assert body['ref'] == 'a' * 24 and body['caption'] == 'Exact\nمرحبا'
        assert set(body['attachment']) == {'name', 'mime_type', 'kind', 'size_bytes', 'sha256', 'data'}
        assert str(file) not in request.content.decode()
        assert base64.b64decode(body['attachment']['data']) == b'SYNTHETIC TEST ONLY'
        return httpx.Response(200, json={'protocol': 1, 'instance': 'b' * 32, **accepted()})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = send_attachment('a' * 24, snapshot, 'Exact\nمرحبا', 'd' * 32, client=client)
    assert result['verified'] and 'Attachment and caption' in send_reply(result)
    assert 'data' not in result and 'path' not in result


@pytest.mark.parametrize('status,body,code', [(404, {}, 'upgrade_required'), (500, {}, 'outcome_unknown'),
    (200, {'protocol': 1, 'instance': 'WRONG', **accepted()}, 'outcome_unknown')])
def test_transport_failure_is_upgrade_or_uncertain_without_retry(file, monkeypatch, status, body, code):
    from core import whatsapp_sending
    monkeypatch.setattr(whatsapp_sending, 'endpoint', lambda path: (8765, 'b' * 32, 'c' * 64))
    count = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: count.append(1) or httpx.Response(status, json=body))) as client:
        result = send_attachment('a' * 24, attachment_snapshot(str(file)), '', 'd' * 32, client=client)
    assert result['code'] == code and count == [1]


@pytest.mark.asyncio
async def test_attachment_preview_is_checked_and_later_send_uses_no_model(file, monkeypatch):
    from tools import whatsapp_tools
    from core.nodes import os_agent, supervisor_node
    from langchain_core.messages import AIMessage
    sender = MagicMock(side_effect=accepted)
    drafts = WhatsAppDrafts(lookup, attachment_sender=sender)
    for module in (whatsapp_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'whatsapp_drafts', drafts)
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{'name': 'whatsapp_prepare_attachment',
        'args': {'recipient': 'Test', 'path': str(file), 'caption': 'Exact'}, 'id': 'prepare'}]))
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': f'Prepare {file} as a WhatsApp attachment to Test', 'session_id': 'one', 'request_id': 'prepare', 'input_source': 'gui'}
    first = await os_agent.run_os_agent(state)
    assert first['completed_subtasks'][0]['status'] == 'succeeded'
    assert model.ainvoke.call_count == 1
    again = await os_agent.run_os_agent({**state, 'goal': 'Send it', 'request_id': 'prepare'})
    assert 'Show and review' in again['completed_subtasks'][0]['summary']
    submitted = await os_agent.run_os_agent({**state, 'goal': 'Send it', 'request_id': 'send'})
    assert 'Attachment and caption submitted' in submitted['completed_subtasks'][0]['summary']
    assert sender.call_count == 1 and model.ainvoke.call_count == 1


def test_photo_header_must_match_before_preparing(file):
    invalid = file.with_suffix('.png'); invalid.write_bytes(b'Not a PNG')
    with pytest.raises(ValueError, match='photo header'): attachment_snapshot(str(invalid))


def test_caption_preview_stays_complete_in_evidence(file):
    from core.agent_contracts import record_evidence
    drafts = WhatsAppDrafts(lookup, attachment_sender=accepted)
    result = drafts.prepare_attachment(recipient='Test', path=str(file), caption='"\\' * 500, owner='one')
    evidence = record_evidence('whatsapp_prepare_attachment', 'prepare', {}, json.dumps(result, ensure_ascii=False))
    assert json.loads(evidence.result)['draft'] == result['draft']
