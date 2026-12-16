import json
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.whatsapp_drafts import WhatsAppDrafts, draft_reply
from core.whatsapp_sending import explicit_send, send_draft, send_reply


def metadata(name):
    return {'status': 'success', 'verified': True, 'read_only': True, 'operation': 'chat_lookup',
        'matches': [{'name': name, 'kind': 'individual', 'ref': 'a' * 24}],
        'has_more': False, '_instance': 'b' * 32}


def accepted(*args):
    return {'operation': 'reviewed_send', 'status': 'success', 'verified': True,
            'delivery_verified': False, 'code': 'accepted'}


def preview(drafts, text='Exact\nمرحبا', request='preview'):
    result = drafts.apply(recipient='Test', text=text, owner='one', request_id=request)
    drafts.mark_reviewed('one', result['draft']['revision'], request, result['draft']['preview_id'])
    return result


def send(drafts, request='send', owner='one', **kwargs):
    return drafts.send(owner=owner, request_id=request, goal='Send it', input_source='gui', **kwargs)


def test_only_prior_checked_preview_and_later_explicit_input_can_send():
    calls = []
    drafts = WhatsAppDrafts(metadata, sender=lambda *args: calls.append(args) or accepted())
    draft = drafts.apply(recipient='Test', text='Exact\nمرحبا', owner='one', request_id='prepare')
    assert send(drafts)['code'] == 'review_required'
    drafts.mark_reviewed('one', draft['draft']['revision'], 'prepare', draft['draft']['preview_id'])
    assert send(drafts, request='prepare')['code'] == 'review_required'
    assert send(drafts, owner='two')['code'] == 'review_required'
    for source in ['', 'system', 'internal_schedule', 'background_task']:
        assert drafts.send(owner='one', request_id='send', goal='Send it', input_source=source)['code'] == 'review_required'
    for goal in ['yes', 'Draft a WhatsApp message saying send it', 'Do not send it', 'What does send it mean?']:
        assert drafts.send(owner='one', request_id='send', goal=goal, input_source='gui')['code'] == 'review_required'
    assert calls == []
    assert send(drafts)['code'] == 'accepted'
    assert len(calls) == 1 and calls[0][:2] == ('a' * 24, 'Exact\nمرحبا')
    assert len(calls[0][2]) == 32
    assert send(drafts)['code'] == 'accepted'
    assert send(drafts, request='another-human-input')['code'] == 'accepted'
    assert drafts.apply('choose', choice=1, owner='one')['status'] == 'requested'
    assert send(drafts, request='after-invalid-choice')['code'] == 'accepted' and len(calls) == 1
    shown = drafts.apply('show', owner='one')
    assert 'submitted to WhatsApp' in draft_reply(shown) and 'not sent' not in draft_reply(shown)
    drafts.mark_reviewed('one', draft['draft']['revision'], 'reshow', draft['draft']['preview_id'])
    assert send(drafts)['code'] == 'accepted' and len(calls) == 1


def test_edit_invalidates_review_and_cancel_expiry_restart_have_no_old_authority():
    clock = [10]
    calls = []
    drafts = WhatsAppDrafts(metadata, sender=lambda *args: calls.append(args) or accepted(), now=lambda: clock[0], ttl=30)
    preview(drafts)
    revised = drafts.apply('edit', text='New exact text', owner='one', request_id='edit')
    assert send(drafts)['code'] == 'review_required'
    drafts.mark_reviewed('one', revised['draft']['revision'] - 1, 'old', revised['draft']['preview_id'])
    assert send(drafts)['code'] == 'review_required'
    drafts.mark_reviewed('one', revised['draft']['revision'], 'edit', revised['draft']['preview_id'])
    assert send(drafts, request='edit')['code'] == 'review_required'
    assert send(drafts)['code'] == 'accepted' and calls[0][1] == 'New exact text'
    cancelled = drafts.apply('cancel', owner='one')
    assert 'already submitted' in draft_reply(cancelled)
    assert 'Nothing was sent' not in draft_reply(cancelled)
    assert send(drafts)['code'] == 'review_required'
    preview(drafts)
    clock[0] = 41
    assert send(drafts)['code'] == 'review_required'
    assert send(WhatsAppDrafts(metadata, sender=accepted))['code'] == 'review_required'


def test_unknown_or_exception_never_retries_and_preflight_needs_new_preview():
    for code in ['outcome_unknown', 'raises', 'not_connected']:
        calls = []
        def sender(*args):
            calls.append(args)
            if code == 'raises':
                raise RuntimeError('private provider error')
            return {'operation': 'reviewed_send', 'status': 'error', 'verified': False,
                    'delivery_verified': False, 'code': code}
        drafts = WhatsAppDrafts(metadata, sender=sender)
        draft = preview(drafts)
        result = send(drafts)
        assert result['code'] == ('outcome_unknown' if code == 'raises' else code)
        result = send(drafts, request='second')
        assert len(calls) == 1
        drafts.apply('show', owner='one')
        drafts.mark_reviewed('one', draft['draft']['revision'], 'shown', draft['draft']['preview_id'])
        send(drafts, request='third')
        assert len(calls) == (2 if code == 'not_connected' else 1)
        if code in {'raises', 'outcome_unknown'}:
            assert 'may have been sent' in draft_reply(drafts.apply('show', owner='one'))
            assert 'uncertain' in draft_reply(drafts.apply('cancel', owner='one'))


def test_concurrent_send_cannot_overlap_or_accept_edits():
    entered, finish = threading.Event(), threading.Event()
    calls = []
    def sender(*args):
        calls.append(args); entered.set()
        assert finish.wait(4)
        return accepted()
    drafts = WhatsAppDrafts(metadata, sender=sender)
    preview(drafts)
    thread = threading.Thread(target=lambda: send(drafts))
    thread.start()
    try:
        assert entered.wait(2)
        assert send(drafts, request='duplicate')['code'] == 'review_required'
        assert drafts.apply('edit', text='Changed', owner='one')['code'] == 'draft_busy'
    finally:
        finish.set(); thread.join(3)
    assert len(calls) == 1


def test_old_preview_cannot_review_a_recreated_draft_or_authorize_after_topic_change():
    calls = []
    drafts = WhatsAppDrafts(metadata, sender=lambda *args: calls.append(args) or accepted())
    old = preview(drafts)
    drafts.apply('cancel', owner='one')
    new = drafts.apply(recipient='Test', text='New', owner='one', request_id='new')
    assert new['draft']['revision'] == old['draft']['revision']
    drafts.mark_reviewed('one', old['draft']['revision'], 'old-response', old['draft']['preview_id'])
    assert send(drafts)['code'] == 'review_required'
    drafts.mark_reviewed('one', new['draft']['revision'], 'new', new['draft']['preview_id'])
    assert drafts.followup_arguments('one', 'Draft an email to someone else') is None
    assert drafts.followup_arguments('one', 'Send it') is None
    assert send(drafts)['code'] == 'review_required' and calls == []
    drafts.apply('show', owner='one', request_id='show')
    drafts.mark_reviewed('one', new['draft']['revision'], 'show', new['draft']['preview_id'])
    assert send(drafts)['code'] == 'accepted'


@pytest.mark.parametrize('goal,allowed', [('send it', True), ('Please send my WhatsApp draft now.', True),
    ('Send this draft', True), ('yes', False), ('send it to someone else', False),
    ('send it but change the message', False), ('Do not send it', False), ('send email', False)])
def test_send_intent_is_whole_explicit_command(goal, allowed):
    assert explicit_send(goal) is allowed


def test_http_transport_no_retries_no_body_or_private_fields_in_receipt(monkeypatch):
    from core import whatsapp_sending
    monkeypatch.setattr(whatsapp_sending, 'endpoint', lambda path: (35000, 'b' * 32, 'c' * 64))
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.path == '/drafts/send'
        assert json.loads(request.content) == {'ref': 'a' * 24, 'text': 'literal\nمرحبا', 'operation_id': 'd' * 32}
        return httpx.Response(200, json={'protocol': 1, 'instance': 'b' * 32, **accepted(), 'private': 'discard'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = send_draft('a' * 24, 'literal\nمرحبا', 'd' * 32, client=client)
    assert result == accepted() and len(calls) == 1
    def timeout(request):
        calls.append(request); raise httpx.ReadTimeout('no receipt')
    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        assert send_draft('a' * 24, 'literal\nمرحبا', 'd' * 32, client=client)['code'] == 'outcome_unknown'
    assert len(calls) == 2
    assert 'Delivery and read status have not been checked' in send_reply(result)


@pytest.mark.parametrize('diagnostic,expected', [('missing_message', 'missing_message'),
    ('outbound_receipt_checked', 'outbound_receipt_checked'), ('private message details', None), ({'private': 'data'}, None)])
def test_only_fixed_diagnostic_codes_cross_transport(monkeypatch, diagnostic, expected):
    from core import whatsapp_sending
    monkeypatch.setattr(whatsapp_sending, 'endpoint', lambda path: (35000, 'b' * 32, 'c' * 64))
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200,
        json={'protocol': 1, 'instance': 'b' * 32, **accepted(), 'diagnostic': diagnostic}))) as client:
        result = send_draft('a' * 24, 'Exact', 'd' * 32, client=client)
    assert result['code'] == 'accepted' and result.get('diagnostic') == expected


@pytest.mark.asyncio
async def test_os_direct_send_and_checked_renderer_without_model(monkeypatch):
    from core.nodes import os_agent, supervisor_node
    from tools import whatsapp_tools
    calls = []
    drafts = WhatsAppDrafts(metadata, sender=lambda *args: calls.append(args) or accepted())
    preview(drafts)
    for module in (os_agent, supervisor_node, whatsapp_tools):
        monkeypatch.setattr(module, 'whatsapp_drafts', drafts)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No model on send path')))
    state = {'goal': 'Send it', 'session_id': 'one', 'request_id': 'send', 'input_source': 'gui',
             'dispatch_count': 0, 'completed_subtasks': []}
    routed = await supervisor_node.run_supervisor(state)
    assert 'whatsapp_send_draft' in routed['supervisor_task']
    result = await os_agent.run_os_agent(state)
    record = result['completed_subtasks'][0]
    assert record['connection_checked'] and record['status'] == 'succeeded'
    assert record['summary'] == send_reply(accepted())
    await os_agent.run_os_agent(state)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ready_preview_is_marked_reviewed_by_os_renderer_only(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent
    from tools import whatsapp_tools
    calls = []
    drafts = WhatsAppDrafts(metadata, sender=lambda *args: calls.append(args) or accepted())
    monkeypatch.setattr(os_agent, 'whatsapp_drafts', drafts)
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_drafts', drafts)
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[
        {'id': 'prepare', 'name': 'whatsapp_draft', 'args': {'recipient': 'Test', 'text': 'Exact'}}]),
        AIMessage(content='I sent it')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Draft a WhatsApp message to Test saying Exact', 'session_id': 'one',
             'request_id': 'preview', 'input_source': 'gui'}
    result = await os_agent.run_os_agent(state)
    assert 'Draft only' in result['completed_subtasks'][0]['summary']
    assert send(drafts)['code'] == 'accepted' and calls[0][1] == 'Exact'
