import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import whatsapp_lookup as wa
from core.whatsapp_connection import protect_token


def candidate(name='Ahmed', ref='a' * 24, kind='individual'):
    return {'ref': ref, 'name': name, 'kind': kind}


def envelope(**changes):
    return {'protocol': 1, 'instance': 'b' * 32, 'status': 'success', 'verified': True,
        'read_only': True, 'operation': 'chat_lookup', 'code': '',
        'matches': [candidate()], 'has_more': False, **changes}


def response(**changes):
    return wa.clean_lookup(envelope(**changes), 'b' * 32)


def test_transport_uses_only_authenticated_local_lookup_and_strips_private_fields(tmp_path):
    path = tmp_path / 'endpoint.json'
    secret = 'f' * 64
    path.write_text(json.dumps({'port': 35000, 'instance': 'b' * 32, 'token': protect_token(secret)}))
    def handle(request):
        assert request.method == 'POST' and str(request.url) == 'http://127.0.0.1:35000/chats/lookup'
        assert request.headers['Authorization'] == 'Bearer ' + secret
        assert json.loads(request.content) == {'query': 'Ahmed'}
        return httpx.Response(200, json=envelope(phone='private-phone', matches=[{**candidate(), 'message': 'private-body'}]))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = wa.find_chats('Ahmed', path, client=client)
    assert result['verified'] and 'private' not in json.dumps(result) and secret not in json.dumps(result)


@pytest.mark.parametrize('change', [{'instance': 'wrong'}, {'verified': False}, {'read_only': False},
    {'matches': [candidate(ref='phone@c.us')]}, {'matches': [candidate(name='Bad\nname')]},
    {'matches': [candidate(), candidate()]}, {'has_more': 1}, {'operation': 'send'}])
def test_invalid_evidence_cannot_claim_a_found_chat(change):
    with pytest.raises(ValueError):
        wa.clean_lookup(envelope(**change), 'b' * 32)


def test_stopped_and_old_service_fail_without_leaking_private_errors(tmp_path):
    assert wa.find_chats('Ahmed', tmp_path / 'missing')['code'] == 'not_running'
    path = tmp_path / 'endpoint.json'
    path.write_text(json.dumps({'port': 35000, 'instance': 'b' * 32, 'token': protect_token('f' * 64)}))
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404))) as client:
        assert wa.find_chats('Ahmed', path, client=client)['code'] == 'upgrade_required'
    path.write_text('private-session-content')
    assert 'private' not in json.dumps(wa.find_chats('Ahmed', path))


def test_choices_are_scoped_to_conversation_rechecked_and_never_opened():
    matches = [candidate(), candidate('Ahmed family', ref='c' * 24, kind='group')]
    calls = []
    def lookup(name):
        calls.append(name); return response(matches=matches)
    store = wa.ChatLookup(lookup)
    result = store.find('Ahmed', owner='chat-a')
    assert result['clarification_required'] and '_instance' not in result
    assert store.find(choice=2, owner='chat-b')['code'] == 'no_pending_choice'
    chosen = store.find(choice=2, owner='chat-a')
    assert chosen['matches'] == [matches[1]] and chosen['selected']
    assert calls == ['Ahmed', 'Ahmed']
    assert 'Found' in wa.lookup_reply(chosen) and 'sent' not in wa.lookup_reply(chosen)
    assert store.find(choice=1, owner='chat-a')['code'] == 'no_pending_choice'


def test_expiry_changed_connection_and_new_queries_cannot_reuse_old_choices():
    clock = [10]
    items = [candidate(), candidate('Ahmed two', ref='c' * 24)]
    current = [response(matches=items)]
    store = wa.ChatLookup(lambda name: current[0], now=lambda: clock[0], ttl=5)
    store.find('Ahmed', owner='a'); clock[0] = 16
    assert store.find(choice=1, owner='a')['code'] == 'no_pending_choice'
    store.find('Ahmed', owner='a')
    current[0] = {**current[0], '_instance': 'd' * 32}
    assert store.find(choice=1, owner='a')['code'] == 'stale_choice'
    store.find('Ahmed', owner='a'); current[0] = response(matches=[])
    store.find('Other name', owner='a')
    assert store.find(choice=1, owner='a')['code'] == 'no_pending_choice'


def test_no_match_and_multiple_matches_have_honest_concise_replies():
    assert 'synced chat list' in wa.lookup_reply(response(matches=[]))
    result = response(matches=[candidate(), candidate('Ahmed two', ref='c' * 24)], has_more=True)
    reply = wa.lookup_reply(result)
    assert 'Which WhatsApp chat' in reply and '1.' in reply and '2.' in reply and 'More matches' in reply
    assert 'opened' not in reply and 'sent' not in reply


def test_no_match_retains_replacement_name_context_only_in_same_chat():
    clock = [10]
    store = wa.ChatLookup(lambda name: response(matches=[]), now=lambda: clock[0], ttl=5)
    store.find('Bro Jo', owner='one')
    assert store.followup_arguments('one', 'Masri') == {'name': 'Masri'}
    assert store.followup_arguments('one', 'try Bro Jo') == {'name': 'Bro Jo'}
    assert store.followup_arguments('two', 'Masri') is None
    clock[0] = 16
    assert store.followup_arguments('one', 'Masri') is None


def test_missing_choice_creates_only_a_fresh_name_prompt_in_that_chat():
    clock = [10]
    calls = []
    store = wa.ChatLookup(lambda name: calls.append(name) or response(matches=[candidate('Boss')]),
                          now=lambda: clock[0], ttl=5)
    result = store.find(choice=1, owner='new-chat')
    assert result['status'] == 'requested' and result['clarification_required']
    assert result['verified'] is False and result['matches'] == [] and calls == []
    assert store.followup_arguments('new-chat', 'Boss') == {'name': 'Boss'}
    assert store.followup_arguments('another-chat', 'Boss') is None
    assert store.pending['new-chat']['query'] == '' and store.pending['new-chat']['instance'] is None
    found = store.find('Boss', owner='new-chat')
    assert calls == ['Boss'] and found['matches'][0]['name'] == 'Boss'
    assert 'new-chat' not in store.pending
    store.find(choice=1, owner='expired-chat'); clock[0] = 16
    assert store.followup_arguments('expired-chat', 'Boss') is None


@pytest.mark.asyncio
async def test_new_chat_choice_name_handoff_through_os_and_supervisor(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent, supervisor_node
    from tools import whatsapp_tools
    calls = []
    store = wa.ChatLookup(lambda name: calls.append(name) or response(matches=[candidate('Boss')]))
    # Another conversation's pending matches must never enter the new prompt.
    store._remember('old-chat', 'private-old-query', [candidate('private-old-name')], 'b' * 32, store.now())
    monkeypatch.setattr(whatsapp_tools, 'chat_lookup', store)
    monkeypatch.setattr(supervisor_node, 'whatsapp_lookup', store)
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[{'id': 'choice', 'name': 'whatsapp_find_chat', 'args': {'choice': 1}}]),
        AIMessage(content='I found the old chat.'),
        AIMessage(content='', tool_calls=[{'id': 'name', 'name': 'whatsapp_find_chat', 'args': {'name': 'Boss'}}]),
        AIMessage(content='I opened the chat and sent a message.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Choose the first WhatsApp match', 'session_id': 'fresh-chat',
             'request_id': 'choose', 'input_source': 'gui'}
    result = await os_agent.run_os_agent(state)
    record = result['completed_subtasks'][0]
    assert record['status'] == 'partial' and 'chat name' in record['summary']
    assert 'private-old' not in json.dumps(record) and calls == []
    final = await supervisor_node.run_supervisor({**state, 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Choose match', 'depends_on': []}],
        'completed_subtasks': [{**record, 'task_id': 't1'}]})
    assert final['messages'][0].content == record['summary']
    assert 'Request incomplete' not in final['messages'][0].content
    next_state = {**state, 'goal': 'Boss', 'request_id': 'name', 'completed_subtasks': [], 'dispatch_count': 0}
    routed = await supervisor_node.run_supervisor(next_state)
    assert routed['next_agent'] == 'os_agent' and '"name": "Boss"' in routed['supervisor_task']
    found = await os_agent.run_os_agent({**next_state, **routed})
    assert found['completed_subtasks'][0]['summary'] == 'Found "Boss" (individual chat).'
    assert calls == ['Boss']


@pytest.mark.asyncio
async def test_real_lookup_failure_is_not_disguised_as_clarification():
    from tools.whatsapp_tools import summarize_connection
    from core.nodes import supervisor_node
    failed = wa.failure('unavailable', 'WhatsApp lookup is unavailable.')
    record = {'task_id': 't1', 'agent': 'os_agent', 'status': 'failed',
              'evidence': [{'tool': 'whatsapp_find_chat', 'result': json.dumps(failed)}]}
    summarize_connection(record)
    assert record['status'] == 'failed'
    final = await supervisor_node.run_supervisor({'goal': 'Find my WhatsApp chat with Boss', 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Find chat', 'depends_on': []}],
        'completed_subtasks': [record]})
    # Presentation may change. An outage must finish the turn as a failure
    # and preserve the checked explanation without asking for a contact.
    assert final['next_agent'] == 'FINISH'
    assert final['turn_incomplete'] is True
    assert final.get('pending_confirmation') is None
    assert not failed.get('clarification_required')
    assert final['messages'][0].content == failed['reason']


@pytest.mark.parametrize('goal', ['Pause Spotify', 'What is my name?', 'Open Notepad', 'thanks', 'cancel', 'my name', "what's my name"])
def test_new_topic_consumes_the_old_lookup_scope(goal):
    store = wa.ChatLookup(lambda name: response(matches=[]))
    store.find('Bro Jo', owner='one')
    assert store.followup_arguments('one', goal) is None
    assert store.followup_arguments('one', 'Masri') is None


@pytest.mark.asyncio
async def test_supervisor_routes_bare_name_after_no_match_without_model_guess(monkeypatch):
    from core.nodes import supervisor_node
    store = wa.ChatLookup(lambda name: response(matches=[]))
    store.find('Bro Jo', owner='same-chat')
    monkeypatch.setattr(supervisor_node, 'whatsapp_lookup', store)
    router = MagicMock(side_effect=AssertionError('Short lookup continuation must not require the routing model'))
    monkeypatch.setattr(supervisor_node, 'get_driver', router)
    result = await supervisor_node.run_supervisor({'goal': 'Masri', 'session_id': 'same-chat',
                                                  'completed_subtasks': [], 'dispatch_count': 0})
    assert result['next_agent'] == 'os_agent' and 'whatsapp_find_chat' in result['supervisor_task']
    assert '"name": "Masri"' in result['supervisor_task']
    router.assert_not_called()


@pytest.mark.asyncio
async def test_tool_followup_uses_runtime_chat_owner_and_rejects_new_chat(monkeypatch):
    from core.agent_contracts import Execution, current_execution
    from tools import whatsapp_tools
    store = wa.ChatLookup(lambda name: response(matches=[candidate(), candidate('Ahmed two', ref='c' * 24)]))
    monkeypatch.setattr(whatsapp_tools, 'chat_lookup', store)
    context = current_execution.set(Execution(deadline=float('inf'), max_calls=4, owner='chat-one'))
    try:
        first = json.loads(await whatsapp_tools.whatsapp_find_chat.ainvoke({'name': 'Ahmed'}))
        assert first['clarification_required']
        context_two = current_execution.set(Execution(deadline=float('inf'), max_calls=4, owner='chat-two'))
        try:
            other = json.loads(await whatsapp_tools.whatsapp_find_chat.ainvoke({'choice': 2}))
            assert other['code'] == 'no_pending_choice'
        finally:
            current_execution.reset(context_two)
        selected = json.loads(await whatsapp_tools.whatsapp_find_chat.ainvoke({'choice': 2}))
        assert selected['matches'][0]['name'] == 'Ahmed two' and selected['selected']
        assert '_instance' not in selected
    finally:
        current_execution.reset(context)


@pytest.mark.asyncio
async def test_os_subgraph_uses_lookup_evidence_and_supervisor_preserves_question(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent, supervisor_node
    from tools import whatsapp_tools
    monkeypatch.setattr(whatsapp_tools, 'chat_lookup', wa.ChatLookup(lambda name: response(matches=[
        candidate(), candidate('Ahmed two', ref='c' * 24)])))
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[
        {'id': 'lookup', 'name': 'whatsapp_find_chat', 'args': {'name': 'Ahmed'}}]),
        AIMessage(content='I opened Ahmed and sent a message.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    result = await os_agent.run_os_agent({'goal': 'Find my WhatsApp chat with Ahmed', 'session_id': 'lookup-chat',
                                        'request_id': 'lookup-input', 'input_source': 'gui'})
    subtask = result['completed_subtasks'][0]
    assert subtask['connection_checked'] and 'Which WhatsApp chat' in subtask['summary']
    assert subtask['status'] == 'succeeded' and 'sent a message' not in subtask['summary']
    final = await supervisor_node.run_supervisor({'goal': 'Find my WhatsApp chat with Ahmed', 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Find chat', 'depends_on': []}],
        'completed_subtasks': [{**subtask, 'task_id': 't1'}]})
    assert final['messages'][0].content == subtask['summary']
