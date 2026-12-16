import asyncio
from contextlib import contextmanager
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessage

from core.gmail_drafts import GmailDrafts, address, generate_reply, response_fields
from core.gmail_reading import GmailAPI
from tests.test_gmail_reading import make_reader, default_transport, message, read_record

GOAL = 'Draft a Gmail reply saying I can attend tomorrow.'


def manager(*, transport=default_transport, generator=None, now=time.monotonic, selected=True):
    reads, calls = make_reader(transport, now=now)
    reads.search(owner='one', goal='Show my latest five Gmail emails')
    if selected: reads.execute(owner='one', goal='Read the second email')
    generator = generator or AsyncMock(return_value={'body': 'I can attend tomorrow.', 'question': None})
    return GmailDrafts(reads, generator, now=now), reads, calls, generator


async def run(drafts, goal=GOAL, *, owner='one', request='prepare'):
    return await drafts.run(owner=owner, request_id=request, goal=goal)


@pytest.mark.asyncio
async def test_selected_reply_draft_has_fixed_recipient_subject_and_only_get_requests():
    drafts, reads, calls, generator = manager()
    result = await run(drafts)
    assert result['verified'] and result['local_only'] and result['draft_only']
    assert 'To: friend@example.com' in result['display'] and 'Subject: Re: Meeting' in result['display']
    assert 'I can attend tomorrow.' in result['display'] and 'not saved to Gmail or sent' in result['display']
    assert all(r.method == 'GET' for r in calls)
    assert all('/drafts' not in str(r.url) and '/send' not in str(r.url) for r in calls)
    assert len(calls) == 5  # list, two metadata fetches, read, fresh reply context
    assert 'abc2' not in json.dumps(result) and 'synthetic-access' not in json.dumps(result)


@pytest.mark.asyncio
async def test_reply_to_header_takes_precedence_and_no_duplicate_re_prefix():
    def transport(request):
        if request.url.path.endswith('/messages'): return default_transport(request)
        data = message(request.url.path.rsplit('/', 1)[-1])
        data['payload']['headers'][1]['value'] = 'Re: Meeting'
        data['payload']['headers'].append({'name': 'Reply-To', 'value': 'Coordinator <reply@example.com>'})
        return httpx.Response(200, json=data)
    drafts, _, _, _ = manager(transport=transport)
    result = await run(drafts)
    assert 'To: reply@example.com' in result['display'] and 'Subject: Re: Meeting' in result['display']
    assert 'Re: Re:' not in result['display']


@pytest.mark.parametrize('value', ['first@example.com, second@example.com', 'bad\r\nBcc: other@example.com',
    'not-an-address', '"name" <first@example.com>, <other@example.com>', ''])
def test_ambiguous_or_injected_reply_addresses_are_rejected(value):
    with pytest.raises(ValueError): address(value)


@pytest.mark.asyncio
@pytest.mark.parametrize('headers', [
    [{'name': 'Reply-To', 'value': 'first@example.com, other@example.com'}],
    [{'name': 'Reply-To', 'value': 'first@example.com'}, {'name': 'Reply-To', 'value': 'other@example.com'}],
    [{'name': 'From', 'value': 'someoneelse@example.com'}],
    [{'name': 'Reply-To', 'value': 'synthetic@example.com'}],
])
async def test_unsafe_recipient_never_reaches_generator_or_replaces_old_draft(headers):
    bad = [False]
    def transport(request):
        if not bad[0] or request.url.path.endswith('/messages'): return default_transport(request)
        data = message(request.url.path.rsplit('/', 1)[-1]); data['payload']['headers'] += headers
        return httpx.Response(200, json=data)
    drafts, _, _, generator = manager(transport=transport)
    original = await run(drafts)
    bad[0] = True
    failed = await run(drafts, request='new-prepare')
    assert failed['code'] == 'invalid_reply_target' and not failed['verified']
    assert generator.call_count == 1
    assert (await run(drafts, 'Show my Gmail draft', request='show'))['display'] == original['display']


@pytest.mark.asyncio
async def test_edit_show_cancel_and_send_stay_local_and_preserve_recipient():
    drafts, _, calls, generator = manager()
    await run(drafts)
    before = len(calls)
    edited = await run(drafts, 'Change the draft to: سأحضر غداً.', request='edit')
    assert edited['verified'] and 'سأحضر غداً.' in edited['display']
    assert 'To: friend@example.com' in edited['display']
    subject = await run(drafts, 'Change the subject to: Tomorrow works', request='subject')
    assert 'Subject: Tomorrow works' in subject['display'] and 'سأحضر غداً.' in subject['display']
    shown = await run(drafts, 'Show my draft', request='show')
    assert shown['display'] == subject['display']
    blocked = await run(drafts, 'Send it', request='send')
    assert blocked['code'] == 'sending_disabled' and 'nothing was sent' in blocked['display']
    cancelled = await run(drafts, 'Cancel the draft', request='cancel')
    assert cancelled['verified'] and cancelled['code'] == 'draft_cancelled'
    assert (await run(drafts, 'Show my draft', request='show-after'))['code'] == 'no_draft'
    assert len(calls) == before and generator.call_count == 1


@pytest.mark.asyncio
async def test_natural_edit_uses_existing_body_and_preserves_subject():
    generator = AsyncMock(side_effect=[{'body': 'Tomorrow works.', 'question': None},
        {'body': 'Thank you for the invitation. I can attend tomorrow.', 'question': None}])
    drafts, _, calls, _ = manager(generator=generator)
    await run(drafts)
    await run(drafts, 'Change the subject to: Attendance', request='subject')
    before = len(calls)
    result = await run(drafts, 'Make it more formal', request='edit')
    assert result['verified'] and 'Subject: Attendance' in result['display']
    assert generator.call_args.args[2] == 'Tomorrow works.' and len(calls) == before


@pytest.mark.asyncio
async def test_changing_recipient_is_refused_and_generation_failure_keeps_draft():
    generator = AsyncMock(side_effect=[{'body': 'Tomorrow works.', 'question': None}, RuntimeError('PRIVATE MODEL DATA')])
    drafts, _, _, _ = manager(generator=generator)
    original = await run(drafts)
    blocked = await run(drafts, 'Change the recipient to: other@example.com', request='recipient')
    assert blocked['code'] == 'fixed_recipient' and generator.call_count == 1
    failed = await run(drafts, 'Make the reply more formal', request='fail')
    assert failed['code'] == 'generation_failed' and 'PRIVATE' not in json.dumps(failed)
    shown = await run(drafts, 'Show my draft', request='show')
    assert shown['display'] == original['display']


@pytest.mark.asyncio
async def test_missing_selection_asks_then_uses_actual_number_only_in_same_chat():
    drafts, _, calls, generator = manager(selected=False)
    first = await run(drafts)
    assert first['clarification_required'] and generator.call_count == 0 and len(calls) == 3
    chosen = await run(drafts, '2', request='choose')
    assert chosen['verified'] and drafts.entries['one']['draft']['message_id'] == 'abc2'
    before = len(calls)
    other = await run(drafts, owner='new-chat', request='other')
    assert other['clarification_required'] and len(calls) == before
    assert not (await run(drafts, 'Show my Gmail draft', owner='new-chat', request='show'))['verified']


@pytest.mark.asyncio
async def test_ordinal_words_in_reply_body_do_not_switch_selected_email():
    drafts, _, _, generator = manager()
    await run(drafts, 'Draft a Gmail reply saying I can attend the first meeting tomorrow.')
    assert drafts.entries['one']['draft']['message_id'] == 'abc2'
    assert generator.call_args.args[1]['message']['id'] == 'abc2'
    await run(drafts, 'Draft a Gmail reply that says the first meeting works.', request='another')
    assert drafts.entries['one']['draft']['message_id'] == 'abc2'


@pytest.mark.asyncio
async def test_exact_dictation_is_copied_without_model_and_direct_number_is_honored():
    drafts, _, _, generator = manager()
    result = await run(drafts, 'Draft a Gmail reply to the first email saying exactly: سأحضر غداً.')
    assert result['verified'] and 'سأحضر غداً.' in result['display']
    assert drafts.entries['one']['draft']['message_id'] == 'abc1'
    generator.assert_not_called()
    drafts, _, _, generator = manager(selected=False)
    first = await run(drafts, 'Draft a Gmail reply saying exactly: Tomorrow works.')
    assert first['clarification_required']
    chosen = await run(drafts, '2', request='choose')
    assert chosen['verified'] and 'Tomorrow works.' in chosen['display']
    generator.assert_not_called()


@pytest.mark.asyncio
async def test_personal_detail_question_continues_with_actual_human_answer():
    generator = AsyncMock(side_effect=[{'body': None, 'question': 'What time works for you?'},
        {'body': 'Tomorrow at four works.', 'question': None}])
    drafts, _, calls, _ = manager(generator=generator)
    question = await run(drafts)
    assert question['clarification_required'] and not question['verified']
    before = len(calls)
    result = await run(drafts, 'Tomorrow at four', request='answer')
    assert result['verified'] and 'Tomorrow at four' in generator.call_args.args[0]
    assert len(calls) == before


@pytest.mark.asyncio
async def test_same_request_is_idempotent_and_expired_local_draft_is_unavailable():
    clock = [1.0]
    drafts, _, calls, generator = manager(now=lambda: clock[0])
    first = await run(drafts)
    before = len(calls)
    assert await run(drafts) == first and generator.call_count == 1 and len(calls) == before
    clock[0] = 2000
    result = await run(drafts, 'Show my Gmail draft', request='expired')
    assert result['code'] == 'no_draft'


@pytest.mark.asyncio
async def test_busy_generation_cannot_overwrite_or_cancel_draft_in_flight():
    started, finish = asyncio.Event(), asyncio.Event()
    async def generator(*args):
        started.set(); await finish.wait(); return {'body': 'Tomorrow works.', 'question': None}
    drafts, _, _, _ = manager(generator=generator)
    task = asyncio.create_task(run(drafts))
    await asyncio.wait_for(started.wait(), 2)
    blocked = await run(drafts, 'Cancel my draft', request='cancel')
    assert blocked['code'] == 'busy'
    finish.set()
    assert (await task)['verified']


@pytest.mark.parametrize('content', ['{}', '{"body":"okay","question":"question"}',
    '{"body":"okay","question":null,"to":"other@example.com"}',
    '{"body":null,"question":null}', 'not json'])
def test_invalid_generation_does_not_become_a_draft(content):
    with pytest.raises((ValueError, TypeError)): response_fields(AIMessage(content=content))


@pytest.mark.asyncio
async def test_generator_is_tool_free_and_email_borne_tool_calls_are_rejected(monkeypatch):
    from config import settings
    model = MagicMock(); model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[
        {'name': 'whatsapp_send_draft', 'args': {}, 'id': 'injected'}]))
    monkeypatch.setattr(settings, 'get_driver', lambda: model)
    drafts, reads, _, _ = manager()
    context = reads.execute(owner='one', goal=GOAL, _reply=True)
    with pytest.raises(ValueError): await generate_reply(GOAL, context)
    model.bind_tools.assert_not_called()
    human = model.ainvoke.call_args.args[0][1].content
    assert 'synthetic-access' not in human and 'synthetic-subject' not in human and 'abc2' not in human
    assert model.ainvoke.call_args.kwargs['response_mime_type'] == 'application/json'


@pytest.mark.asyncio
async def test_checked_os_draft_preview_stops_model_and_send_is_never_whatsapp(monkeypatch):
    from tools import gmail_tools
    from core.nodes import os_agent, supervisor_node
    from core import memory
    drafts, reads, calls, _ = manager()
    monkeypatch.setattr(gmail_tools, 'gmail_drafts', drafts)
    monkeypatch.setattr(os_agent, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', reads)
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{
        'name': 'gmail_reply_draft', 'args': {}, 'id': 'draft'}]))
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': 'Draft a reply saying I can attend tomorrow.', 'input_source': 'gui',
        'session_id': 'one', 'request_id': 'draft', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    assert 'gmail_reply_draft' in route['supervisor_task'] and reads.has_context('one')
    completed = await os_agent.run_os_agent({**state, **route})
    item = completed['completed_subtasks'][0]
    assert item['connection_checked'] and item['status'] == 'succeeded'
    assert 'To: friend@example.com' in item['summary']
    model.ainvoke.assert_not_called(); model.bind_tools.assert_not_called()
    assert not memory.should_commit(completed)
    sending = await supervisor_node.run_supervisor({**state, 'goal': 'Send it', 'request_id': 'send'})
    assert 'gmail_reply_draft' in sending['supervisor_task']
    assert 'whatsapp_send_draft' not in sending['supervisor_task']
    drafts.observe('one', 'Find my WhatsApp chat with Friend')
    assert not drafts.route_requested('one', 'Send it')


@pytest.mark.asyncio
async def test_draft_tool_blocks_automated_sources_and_mixed_action_batches(monkeypatch):
    from tools import gmail_tools
    from core.nodes import os_agent
    from core.agent_contracts import Execution, current_execution
    probe = AsyncMock(side_effect=AssertionError('No draft for automation'))
    monkeypatch.setattr(gmail_tools.gmail_drafts, 'run', probe)
    token = current_execution.set(Execution(deadline=time.monotonic() + 60, max_calls=2, owner='one',
        request_id='auto', input_source='internal_schedule', user_goal=GOAL))
    try: result = json.loads(await gmail_tools.gmail_reply_draft.ainvoke({}))
    finally: current_execution.reset(token)
    assert not result['verified']; probe.assert_not_called()
    execute = AsyncMock(side_effect=AssertionError('Mixed batch must not execute'))
    monkeypatch.setattr(os_agent, 'safe_os_tool_call', execute)
    result = await os_agent.os_tool_node({'messages': [AIMessage(content='', tool_calls=[
        {'name': 'gmail_reply_draft', 'args': {}, 'id': 'draft'},
        {'name': 'whatsapp_send_draft', 'args': {}, 'id': 'send'}])], 'tool_calls': 0})
    execute.assert_not_called()
    assert all('no tools in this mixed batch' in item.content for item in result['messages'])


def test_draft_tool_schema_accepts_no_model_recipient_or_body_arguments():
    from tools.gmail_tools import gmail_reply_draft
    assert not gmail_reply_draft.args


@pytest.mark.asyncio
async def test_gmail_draft_task_blocks_wrong_whatsapp_tool_before_execution():
    from core.nodes import os_agent
    wrong_tool = MagicMock(); wrong_tool.ainvoke = AsyncMock(side_effect=AssertionError('Never send an old WhatsApp draft'))
    result = json.loads(await os_agent.safe_os_tool_call(wrong_tool, 'whatsapp_send_draft', {}, {'gmail_draft_task': True}))
    assert result['status'] == 'blocked' and result['code'] == 'gmail_local_draft_only'
    wrong_tool.ainvoke.assert_not_called()


@pytest.mark.asyncio
async def test_active_gmail_draft_guard_uses_actual_user_intent_even_with_generic_plan(monkeypatch):
    from tools import gmail_tools, whatsapp_tools
    from core.nodes import os_agent
    drafts, _, _, _ = manager()
    await run(drafts)
    monkeypatch.setattr(os_agent, 'gmail_drafts', drafts)
    monkeypatch.setattr(gmail_tools, 'gmail_drafts', drafts)
    sent = AsyncMock(side_effect=AssertionError('Wrong-service send must not execute'))
    wrong_tool = SimpleNamespace(name='whatsapp_send_draft', ainvoke=sent)
    monkeypatch.setattr(os_agent, 'OS_TOOLS', [wrong_tool if t.name == 'whatsapp_send_draft' else t for t in os_agent.OS_TOOLS])
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_send_draft', wrong_tool)
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[{
        'name': 'whatsapp_send_draft', 'args': {}, 'id': 'wrong'}]), AIMessage(content='Blocked.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    result = await os_agent.run_os_agent({'goal': 'Send it', 'supervisor_task': 'Continue the requested task.',
        'session_id': 'one', 'request_id': 'send', 'input_source': 'gui'})
    sent.assert_not_called()
    model.ainvoke.assert_not_called(); model.bind_tools.assert_not_called()
    assert 'Gmail sending is not enabled' in result['completed_subtasks'][0]['summary']


@pytest.mark.asyncio
async def test_connection_and_read_requests_are_not_taken_as_personal_clarifications():
    generator = AsyncMock(return_value={'body': None, 'question': 'What time works?'})
    drafts, _, _, _ = manager(generator=generator)
    await run(drafts)
    assert not drafts.route_requested('one', 'Is Gmail connected?')
    assert not drafts.route_requested('one', 'Show my latest Gmail emails')
