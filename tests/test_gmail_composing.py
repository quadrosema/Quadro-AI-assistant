import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage

from core.gmail_drafts import GmailDrafts
from core.gmail_composing import fields_from, new_request, generate_new_email
from core.gmail_sending import send_reply

GOAL = 'Draft a new email to friend@example.com with subject Jarvis test saying exactly: Hello, this is a test.'


def manager(*, generator=None, now=time.monotonic):
    reads = MagicMock()
    reads.has_context.return_value = False
    reads.execute.side_effect = AssertionError('New drafts must not read the mailbox')
    writer = generator or AsyncMock(return_value={'body': 'Hello, this is a test.', 'question': None})
    sender = MagicMock(side_effect=AssertionError('New drafts cannot send'))
    replies = AsyncMock(side_effect=AssertionError('New drafts cannot use reply context'))
    return GmailDrafts(reads, replies, sender=sender, new_generator=writer, now=now), reads, writer, sender


async def run(drafts, goal=GOAL, request='prepare', owner='one'):
    return await drafts.run(owner=owner, goal=goal, request_id=request)


@pytest.mark.parametrize('goal', [GOAL, 'Compose a new Gmail email', 'Write an email to my friend',
    'Draft an email\nTo: friend@example.com\nSubject: Test\nBody: Hello'])
def test_new_request_detection(goal):
    assert new_request(goal)


@pytest.mark.parametrize('goal', ['Draft a Gmail reply', 'Draft a WhatsApp message', 'Read my email',
    'Show Gmail emails with subject draft', 'Draft a reply to the first email', 'Send a new email'])
def test_other_operations_are_not_new_compositions(goal):
    assert not new_request(goal)


def test_request_detection_ignores_header_and_body_words_and_edit_commands():
    assert new_request('Draft a new email to friend@example.com with subject WhatsApp reply saying exactly: Draft an email')
    assert not new_request('Change the draft to: Please draft a new email')
    assert not new_request('Email this draft')


@pytest.mark.asyncio
@pytest.mark.parametrize('recipient', ['reply@example.com', 'whatsapp@example.com', 'draft@example.com'])
async def test_recipient_words_do_not_change_the_requested_email_operation(recipient):
    drafts, reads, _, sender = manager()
    result = await run(drafts, f'Draft a new email to: {recipient} with subject Test saying exactly: Hello.')
    assert result['verified'] and f'To: {recipient}' in result['display']
    reads.execute.assert_not_called(); sender.assert_not_called()


@pytest.mark.asyncio
async def test_exact_new_draft_needs_no_account_or_mailbox_and_does_not_use_writer():
    drafts, reads, writer, sender = manager()
    result = await run(drafts)
    assert result['verified'] and result['local_only'] and result['draft_only']
    assert 'Local Gmail new email draft' in result['display']
    assert 'To: friend@example.com\nSubject: Jarvis test' in result['display']
    assert 'Hello, this is a test.' in result['display'] and 'New-email sending is not enabled' in result['display']
    assert drafts.entries['one']['draft']['kind'] == 'new'
    assert 'account' not in drafts.entries['one']['draft'] and 'message_id' not in drafts.entries['one']['draft']
    reads.execute.assert_not_called(); writer.assert_not_called(); sender.assert_not_called()


@pytest.mark.asyncio
async def test_multiline_fields_preserve_unicode_and_header_like_body_text():
    drafts, _, writer, _ = manager()
    result = await run(drafts, 'Draft a new email\nTo: Friend <friend@example.com>\nSubject: موعد الغد\nBody: مرحباً\nSubject: this is body text\nGracias.')
    assert result['verified'] and 'To: friend@example.com' in result['display']
    assert 'Subject: موعد الغد' in result['display'] and 'مرحباً\nSubject: this is body text\nGracias.' in result['display']
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_missing_fields_are_collected_in_this_chat_without_guessing_a_name():
    drafts, reads, writer, _ = manager()
    first = await run(drafts, 'Draft a new email to Boss')
    assert first['code'] == 'new_email_to' and 'email address' in first['display']
    second = await run(drafts, 'boss@example.com', 'address')
    assert second['code'] == 'new_email_subject'
    third = await run(drafts, 'Subject: Attendance', 'subject')
    assert third['code'] == 'new_email_body'
    result = await run(drafts, 'Body: I can attend tomorrow.', 'body')
    assert result['verified'] and 'Subject: Attendance' in result['display'] and 'I can attend tomorrow.' in result['display']
    reads.execute.assert_not_called(); writer.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('recipient', ['first@example.com, second@example.com', 'Boss', 'bad-address',
    'first@example.com and second@example.com', 'friend@example.com; other@example.com'])
async def test_ambiguous_or_invalid_recipient_is_not_guessed(recipient):
    drafts, _, writer, _ = manager()
    result = await run(drafts, f'Draft a new email\nTo: {recipient}\nSubject: Test\nBody: Hello')
    assert result['code'] == 'new_email_to' and drafts.entries['one']['draft'] is None
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_recipient_subject_body_edit_show_cancel_and_send_refusal():
    drafts, reads, writer, sender = manager()
    await run(drafts)
    for i, (goal, expected) in enumerate([
        ('Change the recipient to: other@example.com', 'To: other@example.com'),
        ('Change the subject to: Updated test', 'Subject: Updated test'),
        ('Change the draft to: Updated body.', 'Updated body.')]):
        result = await run(drafts, goal, f'edit{i}')
        assert result['verified'] and expected in result['display']
    shown = await run(drafts, 'Show my draft', 'show')
    assert shown['display'] == result['display']
    assert not drafts.mark_reviewed('one', shown['preview_id'], 'show', shown['display'])
    for goal in ['Send it', 'Send my Gmail draft', 'Send it now', 'Email this draft']:
        blocked = await run(drafts, goal, goal)
        assert blocked['code'] == 'new_email_sending_disabled' and 'nothing was sent' in blocked['display'].lower()
    assert (await run(drafts, 'Cancel the draft', 'cancel'))['code'] == 'draft_cancelled'
    assert (await run(drafts, 'Show my Gmail draft', 'empty'))['code'] == 'no_draft'
    reads.execute.assert_not_called(); writer.assert_not_called(); sender.assert_not_called()


@pytest.mark.asyncio
async def test_new_chat_restart_and_expiry_do_not_reuse_new_draft():
    clock = [1.0]
    drafts, _, _, _ = manager(now=lambda: clock[0])
    await run(drafts)
    assert (await run(drafts, 'Show my Gmail draft', 'other', 'other'))['code'] == 'no_draft'
    fresh, _, _, _ = manager()
    assert (await run(fresh, 'Show my Gmail draft'))['code'] == 'no_draft'
    clock[0] = 2000
    assert (await run(drafts, 'Show my Gmail draft', 'expired'))['code'] == 'no_draft'


@pytest.mark.asyncio
async def test_natural_body_generation_and_edit_cannot_change_headers():
    writer = AsyncMock(side_effect=[{'body': 'Can we meet tomorrow?', 'question': None},
        {'body': 'Would you be available to meet tomorrow?', 'question': None}])
    drafts, _, _, sender = manager(generator=writer)
    result = await run(drafts, 'Draft a new email to friend@example.com with subject Meeting saying ask to meet tomorrow')
    assert result['verified'] and writer.call_count == 1
    result = await run(drafts, 'Make it more formal', 'formal')
    assert result['verified'] and 'To: friend@example.com\nSubject: Meeting' in result['display']
    assert writer.call_args.args[2] == 'Can we meet tomorrow?'
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_generation_questions_continue_without_losing_the_human_headers():
    writer = AsyncMock(side_effect=[{'body': None, 'question': 'What time should I suggest?'},
        {'body': 'Can we meet tomorrow at four?', 'question': None}])
    drafts, _, _, _ = manager(generator=writer)
    result = await run(drafts, 'Draft a new email to friend@example.com with subject Meeting saying ask to meet tomorrow')
    assert result['code'] == 'new_email_clarification'
    result = await run(drafts, 'At four tomorrow', 'answer')
    assert result['verified'] and 'User clarification: At four tomorrow' in writer.call_args.args[0]


@pytest.mark.asyncio
async def test_edit_question_keeps_the_draft_and_accepts_a_later_detail():
    writer = AsyncMock(side_effect=[{'body': None, 'question': 'What time should I suggest?'},
        {'body': 'Can we meet at four?', 'question': None}])
    drafts, _, _, _ = manager(generator=writer)
    await run(drafts)
    result = await run(drafts, 'Make it ask to meet', 'edit')
    assert result['code'] == 'new_email_edit_clarification'
    shown = await run(drafts, 'Show my draft', 'show')
    assert shown['display'] == 'What time should I suggest?'
    result = await run(drafts, 'At four', 'answer')
    assert result['verified'] and 'To: friend@example.com\nSubject: Jarvis test' in result['display']
    assert 'User clarification: At four' in writer.call_args.args[0]


@pytest.mark.asyncio
async def test_failed_edits_keep_the_previous_draft_and_never_enable_sending():
    drafts, _, writer, sender = manager()
    original = await run(drafts)
    writer.side_effect = RuntimeError('PRIVATE ERROR TOKEN')
    failed = await run(drafts, 'Make it more formal', 'bad')
    assert failed['code'] == 'new_email_edit_failed' and 'PRIVATE' not in json.dumps(failed)
    assert (await run(drafts, 'Show my draft', 'show'))['display'] == original['display']
    assert (await run(drafts, 'Send it', 'send'))['code'] == 'new_email_sending_disabled'
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_pending_new_composition_cannot_send_an_old_reply():
    from tests.test_gmail_sending import make_drafts, prepare, review
    sender = MagicMock(side_effect=AssertionError('Old reply must not send'))
    drafts, _ = make_drafts(sender)
    old = await prepare(drafts); review(drafts, old)
    partial = await run(drafts, 'Draft a new email to Boss', 'new')
    assert partial['code'] == 'new_email_to'
    assert (await run(drafts, 'Send it', 'send'))['code'] == 'new_email_incomplete'
    sender.assert_not_called()
    assert not drafts.entries['one']['draft']['reviewed_request']


@pytest.mark.asyncio
async def test_unrelated_service_changes_topic_and_stops_pending_field_capture():
    drafts, reads, _, _ = manager()
    await run(drafts, 'Draft a new email')
    assert not drafts.route_requested('one', 'Play Spotify')
    drafts.observe('one', 'Play Spotify')
    assert not drafts.route_requested('one', 'friend@example.com')
    assert not drafts.route_requested('one', 'Send it')
    reads.observe.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('goal', ['Draft a new email\nTo: friend@example.com\nCc: other@example.com\nSubject: Test\nBody: Hi',
    'Draft a new email to friend@example.com with an attachment',
    'Draft a new email\nTo: friend@example.com\nSubject: Bad\x00subject\nBody: Hi'])
async def test_unsupported_headers_and_invalid_subjects_do_not_create_ready_draft(goal):
    drafts, _, writer, _ = manager()
    result = await run(drafts, goal)
    assert not result['verified'] and not drafts.entries.get('one', {}).get('draft')
    writer.assert_not_called()


def test_backend_rejects_new_email_without_a_verified_sender_account():
    store, client, journal = MagicMock(), MagicMock(), MagicMock()
    result = send_reply({'kind': 'new', 'to': 'friend@example.com', 'subject': 'Test', 'body': 'Hello'}, store=store, client=client, journal=journal)
    assert not result['attempted'] and not result['submitted']
    store.locked.assert_not_called(); client.stream.assert_not_called(); journal.locked.assert_not_called()


@pytest.mark.asyncio
async def test_writer_uses_no_tools_or_mailbox_context_and_rejects_tool_calls(monkeypatch):
    from config import settings
    model = MagicMock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{'name': 'whatsapp_send_draft', 'args': {}, 'id': 'bad'}]))
    monkeypatch.setattr(settings, 'get_driver', lambda: model)
    with pytest.raises(ValueError):
        await generate_new_email('Ask to meet', {'to': 'friend@example.com', 'subject': 'Meeting', 'body': 'Ask to meet'})
    model.bind_tools.assert_not_called()
    assert 'No tools, mailbox access' in model.ainvoke.call_args.args[0][0].content
    assert model.ainvoke.call_args.kwargs['response_mime_type'] == 'application/json'


@pytest.mark.asyncio
async def test_runtime_routes_new_drafts_and_refusals_without_outer_model_or_whatsapp(monkeypatch):
    from core.nodes import os_agent, supervisor_node
    from core import memory
    from tools import gmail_tools, whatsapp_tools
    drafts, reads, _, sender = manager()
    for module in (gmail_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', reads)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No outer model')))
    wrong = MagicMock(); wrong.ainvoke = AsyncMock(side_effect=AssertionError('No WhatsApp send'))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_send_draft', wrong)
    state = {'goal': GOAL, 'session_id': 'one', 'request_id': 'prepare', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert result['completed_subtasks'][0]['status'] == 'succeeded'
    assert not memory.should_commit(result)
    assert not drafts.entries['one']['draft']['reviewed_request']
    state.update(goal='Send it', request_id='send')
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert 'New-email sending is not enabled' in result['completed_subtasks'][0]['summary']
    wrong.ainvoke.assert_not_called(); sender.assert_not_called(); reads.execute.assert_not_called()
