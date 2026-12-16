import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessage

from core.whatsapp_reading import WhatsAppReads, read_messages, reading_reply
from core.whatsapp_unread import unread_chats, overview_reply, overview_requested


def overview(**extra):
    return {'operation': 'unread_chats', 'status': 'success', 'verified': True, 'read_only': True, 'code': '',
        'chats': [{'name': 'Test', 'kind': 'individual', 'unread_count': 3}],
        'total_chats': 1, 'has_more': False, 'incomplete': False, **extra}


def source(limit=5, **extra):
    return {'operation': 'message_read', 'status': 'success', 'verified': True, 'read_only': True, 'code': '',
        'messages': [{'text': 'UNREAD ONLY', 'from_me': False, 'timestamp': 123, 'type': 'chat', 'truncated': False}],
        'history_limited': False, 'requested_limit': limit, 'scope': 'unread_available', 'unread_count': 1,
        'selection_method': 'unread_count_tail', **extra}


def metadata(*names):
    return {'status': 'success', 'verified': True, 'read_only': True, 'operation': 'chat_lookup', 'has_more': False,
        '_instance': 'b' * 32, 'matches': [{'name': n, 'kind': 'individual', 'ref': format(i + 1, '024x')} for i, n in enumerate(names)]}


def endpoints(monkeypatch):
    from core import whatsapp_unread, whatsapp_reading
    for module in (whatsapp_unread, whatsapp_reading):
        monkeypatch.setattr(module, 'endpoint', lambda path: (8765, 'b' * 32, 'c' * 64))


def test_overview_transport_only_requests_metadata_and_discards_extra_fields(monkeypatch):
    endpoints(monkeypatch)
    def transport(request):
        assert request.url.path == '/chats/unread' and json.loads(request.content) == {'limit': 8}
        return httpx.Response(200, json={'protocol': 1, 'instance': 'b' * 32,
            **overview(chats=[{'name': 'Test', 'kind': 'individual', 'unread_count': 3, 'lastMessage': 'PRIVATE'}])})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = unread_chats(client=client)
    assert result['verified'] and '3 unread' in overview_reply(result)
    assert 'PRIVATE' not in json.dumps(result)


@pytest.mark.parametrize('changes', [{'verified': False}, {'total_chats': -1}, {'has_more': True},
    {'chats': [{'name': 'Test', 'kind': 'individual', 'unread_count': -1}]},
    {'chats': [{'name': 'Test', 'kind': 'individual', 'unread_count': True}]}, {'incomplete': 'yes'}])
def test_invalid_overview_is_never_reported_as_no_unreads(monkeypatch, changes):
    endpoints(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200,
        json={'protocol': 1, 'instance': 'b' * 32, **overview(**changes)}))) as client:
        result = unread_chats(client=client)
    assert not result['verified'] and 'No unread' not in overview_reply(result)


def test_partial_and_unknown_flag_wording_does_not_invent_counts_or_messages():
    result = overview(chats=[{'name': 'Manual', 'kind': 'group', 'unread_count': None}], total_chats=3,
        has_more=True, incomplete=True)
    rendered = overview_reply(result)
    assert 'count unavailable' in rendered and 'Showing 1 of 3' in rendered and 'partial overview' in rendered
    empty = overview_reply(overview(chats=[], total_chats=0, incomplete=True))
    assert 'check is incomplete' in empty
    no_content = {**source(messages=[], unread_count=None), 'chat': {'name': 'Manual', 'kind': 'individual'}}
    assert 'No message text was read' in reading_reply(no_content)


def test_unread_transport_enforces_unread_scope_and_filters_own_messages(monkeypatch):
    endpoints(monkeypatch)
    def transport(request):
        assert json.loads(request.content)['unread_only'] is True
        return httpx.Response(200, json={'protocol': 1, 'instance': 'b' * 32, **source()})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert read_messages('a' * 24, 5, unread_only=True, client=client)['scope'] == 'unread_available'
    for change in [{'scope': 'recent_available'}, {'unread_count': 0}, {'selection_method': 'guess'},
        {'messages': [{**source()['messages'][0], 'from_me': True}]}, {'unread_count': 4}]:
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200,
            json={'protocol': 1, 'instance': 'b' * 32, **source(**change)}))) as client:
            assert not read_messages('a' * 24, 5, unread_only=True, client=client)['verified']


def test_unread_mode_count_and_summary_survive_actual_recipient_clarification():
    calls = []
    manager = WhatsAppReads(lambda name: metadata('Test', 'Test Two'),
        lambda ref, limit, **kw: calls.append((ref, limit, kw)) or source(limit))
    first = manager.read('Test', owner='one', request_id='first', goal='Summarize unread WhatsApp messages from Test',
        limit=10, summarize=True)  # Even an omitted model flag must not broaden this read.
    assert first['clarification_required'] and not calls
    args = manager.followup_arguments('one', '2')
    assert args['unread_only'] and args['summarize'] and args['limit'] == 10
    result = manager.read(owner='one', request_id='second', goal='2', **args)
    assert result['scope'] == 'unread_available' and calls == [('0' * 23 + '2', 10, {'unread_only': True})]
    assert manager.followup_arguments('one', 'Summarize those messages')['unread_only']
    other = manager.read(owner='two', request_id='other', goal='Summarize those unread messages', unread_only=True)
    assert other['clarification_required'] and len(calls) == 1


def test_zero_unreads_never_fall_back_to_recent_content():
    manager = WhatsAppReads(lambda name: metadata(name), lambda ref, n, **kw: source(n, messages=[], unread_count=0))
    result = manager.read('Test', owner='one', request_id='read', goal='Read unread WhatsApp messages from Test')
    assert 'No unread messages' in reading_reply(result)
    assert result['messages'] == []


@pytest.mark.asyncio
async def test_summary_uses_only_unread_input_without_tools_and_labels_capped_count(monkeypatch):
    from tools import whatsapp_tools
    from config import settings
    from core.agent_contracts import Execution, current_execution
    manager = WhatsAppReads(lambda name: metadata(name), lambda ref, n, **kw: source(n, unread_count=10, history_limited=True))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_reads', manager)
    model = MagicMock(); model.ainvoke = AsyncMock(return_value=AIMessage(content='{"summary":"They asked to meet."}'))
    monkeypatch.setattr(settings, 'get_driver', lambda: model)
    token = current_execution.set(Execution(deadline=time.monotonic() + 40, max_calls=4, owner='one',
        request_id='read', input_source='gui', user_goal='Summarize unread WhatsApp messages from Test'))
    try:
        result = json.loads(await whatsapp_tools.whatsapp_read_messages.ainvoke({'name': 'Test', 'summarize': True}))
    finally: current_execution.reset(token)
    assert '1 unread messages' in result['display'] and 'Showing 1 of 10' in result['display']
    assert 'UNREAD ONLY' in model.ainvoke.call_args.args[0][1].content
    model.bind_tools.assert_not_called()


@pytest.mark.asyncio
async def test_overview_resets_old_selected_recipient_and_rejects_automation(monkeypatch):
    from tools import whatsapp_tools
    from core.agent_contracts import Execution, current_execution
    manager = WhatsAppReads(lambda name: metadata(name), lambda ref, n: source(n))
    manager.read('Old', owner='one', request_id='old', goal='Read WhatsApp messages from Old')
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_reads', manager)
    listing = MagicMock(return_value=overview())
    monkeypatch.setattr(whatsapp_tools, 'unread_chats', listing)
    for source_name in ['internal_schedule', 'gui']:
        token = current_execution.set(Execution(deadline=time.monotonic() + 30, max_calls=4, owner='one',
            request_id='overview', input_source=source_name, user_goal='Who has unread WhatsApp messages for me?'))
        try: result = json.loads(await whatsapp_tools.whatsapp_unread_chats.ainvoke({}))
        finally: current_execution.reset(token)
        assert result['verified'] is (source_name == 'gui')
    assert listing.call_count == 1 and manager.selected_reference('one') is None
    assert 'chats' not in result and '3 unread' in result['display']


@pytest.mark.asyncio
async def test_overview_is_checked_terminal_output_and_not_an_actionable_recipient(monkeypatch):
    from core.nodes import os_agent, supervisor_node
    from tools import whatsapp_tools
    monkeypatch.setattr(whatsapp_tools, 'unread_chats', lambda limit: overview())
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{'name': 'whatsapp_unread_chats', 'args': {}, 'id': 'unread'}]))
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Who has unread WhatsApp messages for me?', 'session_id': 'unread-test',
        'request_id': 'overview', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    assert 'whatsapp_unread_chats' in route['supervisor_task']
    result = await os_agent.run_os_agent(state)
    record = result['completed_subtasks'][0]
    assert record['connection_checked'] and 'Test (individual) — 3 unread' in record['summary']
    assert model.ainvoke.call_count == 1
    summary = await supervisor_node.run_supervisor({**state, 'goal': 'Summarize Test’s unread WhatsApp messages'})
    assert 'unread_only=True' in summary['supervisor_task']


def test_metadata_overview_is_not_automatically_promoted_to_shared_memory():
    from core import memory
    assert memory.should_commit({'completed_subtasks': [{'status': 'succeeded', 'evidence': [{'tool': 'whatsapp_unread_chats'}]}]}) is False


@pytest.mark.parametrize('goal,expected', [
    ('Who has unread messages for me?', True), ('Show my unread WhatsApp chats', True),
    ('Do I have unread WhatsApp messages?', True), ('What is unread on WhatsApp?', True),
    ('Show Test’s unread WhatsApp messages', False),
    ('Summarize Test’s unread WhatsApp messages', False), ('Show unread messages from Test', False),
    ('Draft a WhatsApp message saying show my unread messages', False), ('List unread email messages', False),
])
def test_overview_does_not_hijack_named_reads_drafts_or_other_services(goal, expected):
    assert overview_requested(goal) is expected
