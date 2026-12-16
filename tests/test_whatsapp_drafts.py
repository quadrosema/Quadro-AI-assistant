import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.whatsapp_drafts import WhatsAppDrafts, draft_reply, MAX_DRAFT_CHARS, SEND_DISABLED


def match(name='Boss', ref='a' * 24, kind='individual'):
    return {'name': name, 'ref': ref, 'kind': kind}


def metadata(*items):
    return {'status': 'success', 'verified': True, 'read_only': True, 'operation': 'chat_lookup',
            'matches': list(items), 'has_more': False, '_instance': 'b' * 32}


@pytest.mark.asyncio
async def test_supervisor_resumes_and_narrows_current_preview_without_opening_whatsapp(monkeypatch):
    from langchain_core.messages import HumanMessage
    from core.nodes import supervisor_node

    sender = MagicMock()
    lookup = MagicMock(side_effect=lambda name: metadata(match(name)))
    drafts = WhatsAppDrafts(lookup, sender=sender)
    monkeypatch.setattr(supervisor_node, 'whatsapp_drafts', drafts)
    body = 'The invoice total is 17.250 JOD, including 1.250 JOD in sales tax.'
    created = drafts.apply(recipient='Dana', text=body, owner='a')['draft']
    drafts.mark_reviewed('a', created['revision'], 'first', created['preview_id'])
    messages = [HumanMessage(content='Prepare a draft', id='first')]
    for turn, goal, expected in [('recap', 'Where were we?', body), ('edit', 'Just the amount.', '17.250 JOD')]:
        messages.append(HumanMessage(content=goal, id=turn))
        result = await supervisor_node.run_supervisor({
            'goal': goal, 'input_source': 'gui', 'messages': messages, 'session_id': 'a', 'request_id': turn})
        assert result['next_agent'] == 'FINISH' and not result['turn_incomplete']
        reply = result['messages'][0]
        assert 'Dana' in reply.content and reply.content.endswith('\n\n' + expected)
        messages.append(reply)
    assert drafts.entries['a'].recipient['ref'] == match()['ref']
    assert drafts.entries['a'].reviewed_request == 'edit'
    lookup.assert_called_once_with('Dana')
    sender.assert_not_called()


def test_focus_requires_adjacent_review_and_clarifies_ambiguous_values():
    drafts = WhatsAppDrafts(lambda name: metadata(match(name)), sender=MagicMock())
    body = 'Ticket 10 USD or 14 EUR.\nBooking reference: BA-146'
    preview = drafts.apply(recipient='Dana', text=body, owner='a')['draft']
    drafts.mark_reviewed('a', preview['revision'], 'first', preview['preview_id'])
    assert drafts.focus_preview('b', 'first', detail='amount') is None
    assert drafts.focus_preview('a', 'unrelated', detail='amount') is None
    question = drafts.focus_preview('a', 'first', detail='amount')
    assert question['clarification_required'] and 'Dana' in draft_reply(question)
    assert drafts.entries['a'].text == body
    assert drafts.send(owner='a', request_id='next', goal='send it', input_source='gui')['code'] == 'review_required'
    shown = drafts.apply('show', owner='a')['draft']
    drafts.mark_reviewed('a', shown['revision'], 'second', shown['preview_id'])
    assert drafts.focus_preview('a', 'second', detail='booking reference')['draft']['text'] == 'BA-146'
    drafts.apply('cancel', owner='a')
    assert drafts.focus_preview('a', 'second') is None


def test_currency_on_tax_alone_does_not_make_it_the_invoice_total():
    drafts = WhatsAppDrafts(lambda name: metadata(match(name)))
    preview = drafts.apply(recipient='Dana', text='Total 35.00, including tax of 5.00 USD.', owner='a')['draft']
    drafts.mark_reviewed('a', preview['revision'], 'first', preview['preview_id'])
    assert drafts.focus_preview('a', 'first', detail='amount')['clarification_required']


def test_exact_text_create_edit_show_and_cancel_only_call_name_lookup():
    calls = []
    drafts = WhatsAppDrafts(lambda name: calls.append(name) or metadata(match(name)))
    text = 'I’ll be ten minutes late.\nمرحبا — do not change \\n or "quotes".'
    created = drafts.apply(recipient='Boss', text=text, owner='one')
    assert created['draft']['text'] == text and created['draft']['recipient']['name'] == 'Boss'
    assert created['local_only'] and created['sending_enabled'] is False
    updated = drafts.apply('edit', text='I’ll be twenty minutes late.', owner='one')
    assert updated['draft']['recipient'] == created['draft']['recipient']
    assert updated['draft']['revision'] > created['draft']['revision']
    assert drafts.apply('show', owner='one')['draft'] == updated['draft']
    assert drafts.apply('send', owner='one')['status'] == 'blocked'
    assert drafts.apply('show', owner='one')['draft'] == updated['draft']
    cancelled = drafts.apply('cancel', owner='one')
    assert cancelled['cancelled'] and 'Nothing was sent' in draft_reply(cancelled)
    assert drafts.followup_arguments('one', 'the first one') is None
    assert calls == ['Boss']
    assert not drafts.apply('cancel', owner='one')['cancelled']
    assert 'no active draft' in draft_reply(drafts.apply('show', owner='one'))


def test_ambiguous_choice_keeps_text_and_rechecks_recipient():
    items = [match('Bro Jo'), match('Bro Jordan', 'c' * 24)]
    calls = []
    drafts = WhatsAppDrafts(lambda name: calls.append(name) or metadata(*items))
    result = drafts.apply(recipient='Bro Jo', text='Exact held message', owner='one')
    assert result['clarification_required'] and result['stage'] == 'recipient'
    assert result['text_present'] and 'Which WhatsApp chat' in draft_reply(result)
    assert drafts.followup_arguments('one', 'the second one') == {'action': 'choose', 'choice': 2}
    chosen = drafts.apply('choose', choice=2, owner='one')
    assert chosen['draft']['recipient']['name'] == 'Bro Jordan'
    assert chosen['draft']['text'] == 'Exact held message' and calls == ['Bro Jo', 'Bro Jo']


def test_ambiguous_recipient_cannot_be_guessed_in_the_original_request():
    calls = []
    def lookup(name):
        calls.append(name)
        return metadata(match('Bro Jo'), match('Bro Jordan', 'c' * 24))
    drafts = WhatsAppDrafts(lookup)
    drafts.apply(recipient='Bro', text='Original exact text', owner='one', request_id='input-1')
    for action, kwargs in [('choose', {'choice': 1}), ('edit', {'recipient': 'Bro Jordan'}),
                           ('create', {'recipient': 'Bro Jordan', 'text': 'invented replacement'})]:
        result = drafts.apply(action, owner='one', request_id='input-1', **kwargs)
        assert result['clarification_required'] and 'draft' not in result
    chosen = drafts.apply('choose', choice=1, owner='one', request_id='input-2')
    assert chosen['draft']['recipient']['name'] == 'Bro Jo'
    assert chosen['draft']['text'] == 'Original exact text' and calls == ['Bro', 'Bro']


@pytest.mark.asyncio
async def test_tool_requires_the_users_actual_numbered_reply_for_a_choice(monkeypatch):
    from core.agent_contracts import Execution, current_execution
    from tools import whatsapp_tools
    drafts = WhatsAppDrafts(lambda name: metadata(match('Bro Jo'), match('Bro Jordan', 'c' * 24)))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_drafts', drafts)
    token = current_execution.set(Execution(deadline=float('inf'), max_calls=4, owner='draft-choice',
        request_id='create-1', user_goal='Draft a WhatsApp message to Bro saying Hello'))
    try:
        await whatsapp_tools.whatsapp_draft.ainvoke({'recipient': 'Bro', 'text': 'Hello'})
        denied = json.loads(await whatsapp_tools.whatsapp_draft.ainvoke({'action': 'choose', 'choice': 1}))
        assert denied['clarification_required'] and not denied['verified'] and 'draft' not in denied
    finally:
        current_execution.reset(token)
    token = current_execution.set(Execution(deadline=float('inf'), max_calls=4, owner='draft-choice',
        request_id='choice-2', user_goal='Choose the first draft recipient'))
    try:
        chosen = json.loads(await whatsapp_tools.whatsapp_draft.ainvoke({'action': 'choose', 'choice': 1}))
        assert chosen['draft']['recipient']['name'] == 'Bro Jo' and chosen['draft']['text'] == 'Hello'
    finally:
        current_execution.reset(token)


def test_show_then_edit_has_one_final_checked_preview():
    from tools.whatsapp_tools import summarize_connection
    drafts = WhatsAppDrafts(lambda name: metadata(match()))
    drafts.apply(recipient='Boss', text='Old text', owner='one')
    before = drafts.apply('show', owner='one')
    after = drafts.apply('edit', text='Final exact text', owner='one')
    record = {'status': 'succeeded', 'evidence': [
        {'tool': 'whatsapp_draft', 'result': json.dumps(before)},
        {'tool': 'whatsapp_draft', 'result': json.dumps(after)}]}
    summarize_connection(record)
    assert record['summary'].count('Draft only') == 1
    assert record['summary'].endswith('Final exact text') and 'Old text' not in record['summary']


def test_no_match_and_missing_name_hold_text_for_a_replacement_name():
    drafts = WhatsAppDrafts(lambda name: metadata() if name == 'Unknown' else metadata(match(name)))
    result = drafts.apply(recipient='Unknown', text='Keep this text', owner='one')
    assert result['clarification_required'] and 'No matching chat' in draft_reply(result)
    assert drafts.followup_arguments('one', 'Boss') == {'action': 'edit', 'recipient': 'Boss'}
    found = drafts.apply('edit', recipient='Boss', owner='one')
    assert found['draft']['text'] == 'Keep this text'
    missing = drafts.apply(text='Another exact message', owner='two')
    assert missing['clarification_required'] and 'Who should' in draft_reply(missing)
    assert drafts.followup_arguments('two', 'Boss') == {'action': 'edit', 'recipient': 'Boss'}
    assert drafts.apply('edit', recipient='Boss', owner='two')['draft']['text'] == 'Another exact message'


def test_missing_text_and_edit_prompt_accept_exact_followup():
    drafts = WhatsAppDrafts(lambda name: metadata(match(name)))
    result = drafts.apply(recipient='Boss', owner='one')
    assert result['stage'] == 'text' and 'What should' in draft_reply(result)
    body = 'I’ll be ten minutes late.\nThanks!'
    assert drafts.followup_arguments('one', body) == {'action': 'edit', 'text': body}
    assert drafts.apply('edit', text=body, owner='one')['draft']['text'] == body
    assert drafts.apply('edit', owner='one')['stage'] == 'text'
    assert drafts.followup_arguments('one', 'Replacement message')['text'] == 'Replacement message'


def test_changing_recipient_never_keeps_old_recipient_during_ambiguity():
    drafts = WhatsAppDrafts(lambda name: metadata(match('Boss')) if name == 'Boss'
                            else metadata(match('Other one'), match('Other two', 'c' * 24)))
    drafts.apply(recipient='Boss', text='Held', owner='one')
    pending = drafts.apply('edit', recipient='Other', owner='one')
    assert pending['stage'] == 'recipient' and 'draft' not in pending
    assert drafts.entries['one'].recipient is None
    selected = drafts.apply('choose', choice=2, owner='one')
    assert selected['draft']['recipient']['name'] == 'Other two' and selected['draft']['text'] == 'Held'


def test_other_conversations_expiry_and_restart_cannot_recover_the_draft():
    clock = [10]
    drafts = WhatsAppDrafts(lambda name: metadata(match()), now=lambda: clock[0], ttl=5)
    drafts.apply(recipient='Boss', text='private message', owner='one')
    other = drafts.apply('show', owner='two')
    assert other['clarification_required'] and 'private message' not in json.dumps(other)
    assert drafts.followup_arguments('two', 'the first one') == {'action': 'choose', 'choice': 1}
    assert 'private message' not in json.dumps(drafts.apply('choose', choice=1, owner='two'))
    clock[0] = 16
    assert 'private message' not in json.dumps(drafts.apply('show', owner='one'))
    restarted = WhatsAppDrafts(lambda name: metadata(match()))
    assert 'private message' not in json.dumps(restarted.apply('show', owner='one'))


@pytest.mark.parametrize('body', ['', ' ', 'x' * (MAX_DRAFT_CHARS + 1), 'bell\x07', 'nul\0'])
def test_invalid_text_cannot_replace_an_existing_draft(body):
    drafts = WhatsAppDrafts(lambda name: metadata(match()))
    original = drafts.apply(recipient='Boss', text='Original', owner='one')['draft']
    assert drafts.apply('edit', text=body, owner='one')['code'] == 'invalid_text'
    assert drafts.apply('show', owner='one')['draft'] == original


def test_long_escaped_text_remains_exact_inside_the_tool_evidence_limit():
    from core.agent_contracts import record_evidence
    drafts = WhatsAppDrafts(lambda name: metadata(match('"' * 160)))
    body = '"\\' * (MAX_DRAFT_CHARS // 2)
    result = drafts.apply(recipient='Boss', text=body, owner='one')
    receipt = record_evidence('whatsapp_draft', 'draft', {}, json.dumps(result, ensure_ascii=False))
    assert json.loads(receipt.result)['draft']['text'] == body
    assert body in draft_reply(result)


def test_edit_show_cancel_and_send_commands_do_not_become_message_text():
    drafts = WhatsAppDrafts(lambda name: metadata(match()))
    drafts.apply(recipient='Boss', owner='one')
    assert drafts.followup_arguments('one', 'Change the draft to: Send it later.') == {'action': 'edit', 'text': 'Send it later.'}
    assert drafts.followup_arguments('one', 'Change the draft to say: Hello.') == {'action': 'edit', 'text': 'Hello.'}
    assert drafts.followup_arguments('one', 'show my draft') == {'action': 'show'}
    assert drafts.followup_arguments('one', 'send it') == {'sending_disabled': True}
    assert drafts.followup_arguments('one', 'cancel the draft') == {'action': 'cancel'}
    assert drafts.followup_arguments('one', 'Send a report by email') is None
    assert drafts.entries['one'].text is None
    assert drafts.followup_arguments('one', 'What is the weather?') is None
    assert drafts.followup_arguments('one', 'Boss') is None


def test_transport_is_lookup_only_even_when_send_is_requested(tmp_path):
    from core.whatsapp_connection import protect_token
    from core.whatsapp_lookup import find_chats
    path = tmp_path / 'endpoint.json'
    path.write_text(json.dumps({'port': 35000, 'instance': 'b' * 32, 'token': protect_token('f' * 64)}))
    calls = []
    def handle(request):
        calls.append((request.method, request.url.path))
        assert json.loads(request.content) == {'query': 'Boss'}
        return httpx.Response(200, json={'protocol': 1, 'instance': 'b' * 32, 'status': 'success', 'code': '',
            'verified': True, 'read_only': True, 'operation': 'chat_lookup', 'matches': [match()], 'has_more': False})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        drafts = WhatsAppDrafts(lambda name: find_chats(name, path, client=client))
        drafts.apply(recipient='Boss', text='Do not send', owner='one')
        drafts.apply('edit', text='Still not sent', owner='one')
        drafts.apply('show', owner='one')
        assert drafts.apply('send', owner='one')['reason'] == SEND_DISABLED
        drafts.apply('cancel', owner='one')
    assert calls == [('POST', '/chats/lookup')]


def test_conversation_scope_is_required_and_cache_is_bounded():
    calls = []
    drafts = WhatsAppDrafts(lambda name: calls.append(name) or metadata(match()), capacity=2)
    assert drafts.apply(recipient='Boss', text='Message')['code'] == 'conversation_required'
    assert calls == []
    for owner in ['one', 'two', 'three']:
        drafts.apply(recipient='Boss', text=owner, owner=owner)
    assert len(drafts.entries) == 2 and 'one' not in drafts.entries


def test_slow_recipient_lookup_does_not_lock_other_conversations():
    import threading
    entered, release = threading.Event(), threading.Event()
    def lookup(name):
        entered.set()
        assert release.wait(3)
        return metadata(match())
    drafts = WhatsAppDrafts(lookup)
    results = []
    worker = threading.Thread(target=lambda: results.append(drafts.apply(recipient='Boss', text='Held', owner='one')))
    worker.start()
    try:
        assert entered.wait(1)
        assert drafts.apply('show', owner='two')['stage'] == 'recipient'
        assert drafts.apply('cancel', owner='one')['code'] == 'draft_busy'
    finally:
        release.set(); worker.join(3)
    assert results[0]['draft']['text'] == 'Held'
    assert drafts.apply('cancel', owner='one')['cancelled']


@pytest.mark.asyncio
async def test_tool_os_and_supervisor_display_checked_local_draft_not_model_sent_claim(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent, supervisor_node
    from tools import whatsapp_tools
    drafts = WhatsAppDrafts(lambda name: metadata(match()))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'whatsapp_drafts', drafts)
    monkeypatch.setattr(os_agent, 'whatsapp_drafts', drafts)
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[{'id': 'draft', 'name': 'whatsapp_draft',
            'args': {'action': 'create', 'recipient': 'Boss', 'text': 'I’ll be ten minutes late.'}}]),
        AIMessage(content='I sent the WhatsApp message.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Draft a WhatsApp message to Boss saying I’ll be ten minutes late.',
             'session_id': 'draft-chat', 'request_id': 'draft-input', 'input_source': 'gui'}
    result = await os_agent.run_os_agent(state)
    record = result['completed_subtasks'][0]
    assert record['connection_checked'] and record['status'] == 'succeeded'
    assert 'Draft only — not sent.' in record['summary'] and 'I sent' not in record['summary']
    assert record['summary'].endswith('I’ll be ten minutes late.')
    final = await supervisor_node.run_supervisor({**state, 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Prepare draft', 'depends_on': []}],
        'completed_subtasks': [{**record, 'task_id': 't1'}]})
    assert final['messages'][0].content == record['summary']
    edit = await supervisor_node.run_supervisor({'goal': 'Change the draft to: I’ll be twenty minutes late.',
        'session_id': 'draft-chat', 'dispatch_count': 0, 'completed_subtasks': []})
    assert 'whatsapp_draft' in edit['supervisor_task'] and 'twenty minutes' in edit['supervisor_task']
    blocked = await supervisor_node.run_supervisor({'goal': 'send it', 'session_id': 'draft-chat',
        'dispatch_count': 0, 'completed_subtasks': []})
    assert blocked['next_agent'] == 'FINISH' and blocked['messages'][0].content == SEND_DISABLED
    assert drafts.apply('show', owner='draft-chat')['draft']['text'] == 'I’ll be ten minutes late.'


@pytest.mark.asyncio
async def test_ambiguous_draft_recipient_followup_stays_with_draft_not_plain_lookup(monkeypatch):
    from core.nodes import supervisor_node
    drafts = WhatsAppDrafts(lambda name: metadata(match('Bro Jo'), match('Bro Jordan', 'c' * 24)))
    drafts.apply(recipient='Bro Jo', text='Keep this exact text', owner='one')
    monkeypatch.setattr(supervisor_node, 'whatsapp_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'get_driver', MagicMock(side_effect=AssertionError('Followup must route directly')))
    result = await supervisor_node.run_supervisor({'goal': '1', 'session_id': 'one', 'dispatch_count': 0, 'completed_subtasks': []})
    assert 'whatsapp_draft' in result['supervisor_task'] and '"choice": 1' in result['supervisor_task']
    selected = drafts.apply('choose', choice=1, owner='one')
    assert selected['draft']['text'] == 'Keep this exact text'
