import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.whatsapp_attachments import inspect_attachment, path_in_request, attachment_requested
from core.whatsapp_drafts import WhatsAppDrafts, draft_reply


def metadata(name):
    return {'status': 'success', 'verified': True, 'matches': [
        {'name': name, 'kind': 'individual', 'ref': 'a' * 24}],
        'has_more': False, '_instance': 'b' * 32}


@pytest.fixture
def file(tmp_path):
    path = tmp_path / 'test file.txt'
    path.write_bytes(b'ATTACHMENT TEST')
    return path


def test_prepare_metadata_caption_edits_and_cancel_never_send(file):
    sender = MagicMock(side_effect=AssertionError('No attachment sends'))
    drafts = WhatsAppDrafts(metadata, sender=sender)
    preview = drafts.prepare_attachment(recipient='Test', path=str(file), caption='Exact\nمرحبا', owner='one', request_id='prepare')
    assert preview['verified'] and not preview['sending_enabled']
    assert preview['draft']['attachment']['size_bytes'] == 15
    rendered = draft_reply(preview)
    assert 'not uploaded or sent' in rendered and 'Exact\nمرحبا' in rendered and str(file) in rendered
    drafts.mark_reviewed('one', preview['draft']['revision'], 'prepare', preview['draft']['preview_id'])
    assert drafts.send(owner='one', request_id='send', goal='Send it', input_source='gui')['code'] == 'attachment_sending_disabled'
    assert drafts.followup_arguments('one', 'Send it') == {'attachment_sending_disabled': True}
    args = drafts.followup_arguments('one', 'Change the caption to: New caption')['attachment_args']
    changed = drafts.prepare_attachment(owner='one', **args)
    assert changed['draft']['text'] == 'New caption' and changed['draft']['attachment'] == preview['draft']['attachment']
    cleared = drafts.prepare_attachment(owner='one', **drafts.followup_arguments('one', 'Remove the caption')['attachment_args'])
    assert cleared['draft']['text'] == ''
    assert 'Caption: (none)' in draft_reply(cleared)
    assert 'Nothing was sent' in draft_reply(drafts.apply('cancel', owner='one'))
    sender.assert_not_called()


def test_no_contents_are_read_and_kind_is_only_from_filename(file, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, 'open', MagicMock(side_effect=AssertionError('Do not read file bytes')))
    details = inspect_attachment(str(file))
    assert details['mime_type'] == 'text/plain' and details['kind'] == 'document'


def test_photo_classification(file):
    photo = file.with_suffix('.png')
    photo.write_bytes(b'not decoded in this stage')
    assert inspect_attachment(str(photo))['kind'] == 'photo'


def test_missing_path_and_recipient_continue_without_losing_caption(file):
    drafts = WhatsAppDrafts(metadata)
    first = drafts.prepare_attachment(recipient='Test', caption='Held caption', owner='one')
    assert first['stage'] == 'attachment' and not first['verified']
    args = drafts.followup_arguments('one', str(file))['attachment_args']
    ready = drafts.prepare_attachment(owner='one', **args)
    assert ready['draft']['text'] == 'Held caption'
    missing_name = drafts.prepare_attachment(path=str(file), caption='Another caption', owner='two')
    assert missing_name['stage'] == 'recipient'
    args = drafts.followup_arguments('two', 'Test')
    ready = drafts.apply(owner='two', **args)
    assert ready['draft']['attachment']['path'] == str(file) and ready['draft']['text'] == 'Another caption'


def test_ambiguity_requires_a_later_choice_and_preserves_file(file):
    def lookup(name):
        result = metadata(name)
        result['matches'].append({'name': name + ' Two', 'kind': 'individual', 'ref': 'c' * 24})
        return result
    drafts = WhatsAppDrafts(lookup)
    first = drafts.prepare_attachment(recipient='Test', path=str(file), owner='one', request_id='first')
    assert first['clarification_required']
    blocked = drafts.apply('choose', choice=1, owner='one', request_id='first')
    assert not blocked['verified']
    selected = drafts.apply('choose', choice=2, owner='one', request_id='second')
    assert selected['draft']['recipient']['name'] == 'Test Two'
    assert selected['draft']['attachment']['path'] == str(file)


def test_changed_removed_or_oversized_files_and_invalid_caption_keep_state(file):
    drafts = WhatsAppDrafts(metadata)
    original = drafts.prepare_attachment(recipient='Test', path=str(file), caption='Old', owner='one')
    assert not drafts.prepare_attachment('edit', path=str(file.parent), owner='one')['verified']
    assert drafts.prepare_attachment('edit', caption='x' * 1001, owner='one')['code'] == 'invalid_caption'
    assert drafts.apply('show', owner='one')['draft'] == original['draft']
    file.write_bytes(b'changed file')
    assert drafts.apply('show', owner='one')['code'] == 'attachment_changed'
    refreshed = drafts.prepare_attachment('edit', path=str(file), owner='one')
    assert refreshed['verified'] and refreshed['draft']['text'] == 'Old'
    file.unlink()
    assert drafts.apply('show', owner='one')['code'] == 'attachment_changed'


def test_protected_missing_relative_and_oversized_paths(file):
    from core.whatsapp_attachments import MAX_ATTACHMENT_BYTES
    for path in ['relative.txt', str(file.parent / 'missing.txt'), str(file.parent / '.env')]:
        with pytest.raises((OSError, ValueError)): inspect_attachment(path)
    with file.open('r+b') as output:
        output.truncate(MAX_ATTACHMENT_BYTES + 1)
    with pytest.raises(ValueError, match='16 MiB'): inspect_attachment(str(file))


def test_shared_lifecycle_has_no_old_text_send_or_cross_chat_attachment(file):
    clock = [0]
    drafts = WhatsAppDrafts(metadata, now=lambda: clock[0], ttl=10)
    drafts.apply(recipient='Old', text='Old text', owner='one')
    drafts.prepare_attachment(recipient='Test', path=str(file), owner='one')
    assert 'Old text' not in draft_reply(drafts.apply('show', owner='one'))
    assert 'attachment' not in drafts.apply('show', owner='two').get('draft', {})
    clock[0] = 11
    assert 'attachment' not in drafts.apply('show', owner='one').get('draft', {})
    drafts.prepare_attachment(recipient='Test', path=str(file), owner='one')
    plain = drafts.apply(recipient='Test', text='x' * 2000, owner='one')
    assert 'attachment' not in plain['draft'] and not drafts.entries['one'].attachment_mode


@pytest.mark.asyncio
async def test_mixed_attachment_and_send_batches_execute_neither(monkeypatch):
    from core.nodes import os_agent
    from langchain_core.messages import AIMessage
    execute = AsyncMock(side_effect=AssertionError('No mixed operations'))
    monkeypatch.setattr(os_agent, 'safe_os_tool_call', execute)
    result = await os_agent.os_tool_node({'messages': [AIMessage(content='', tool_calls=[
        {'name': 'whatsapp_prepare_attachment', 'args': {}, 'id': 'prepare'},
        {'name': 'whatsapp_send_draft', 'args': {}, 'id': 'send'}])], 'tool_calls': 0})
    execute.assert_not_called()
    assert all('no tools in this mixed batch were executed' in message.content for message in result['messages'])


@pytest.mark.parametrize('path,goal,expected', [
    (r'D:\a.txt', r'Prepare D:\a.txt for WhatsApp.', True),
    (r'D:\a.txt', r'Prepare "D:/a.txt" for WhatsApp', True),
    (r'D:\a.txt', r'Prepare D:\a.txt.other for WhatsApp', False),
    (r'D:\a.txt', r'Prepare D:\other.txt for WhatsApp', False),
])
def test_only_the_actual_requested_exact_file_is_eligible(path, goal, expected):
    assert path_in_request(path, goal) is expected


def test_text_body_mentioning_files_does_not_trigger_attachment_preparation():
    assert not attachment_requested('Draft a WhatsApp message to Test saying please send the file tomorrow.')
    assert attachment_requested(r'Prepare D:\test.txt as a WhatsApp attachment to Test with the caption: Hello')


@pytest.mark.asyncio
async def test_attachment_tool_rejects_automated_or_invented_paths(file, monkeypatch):
    from core.agent_contracts import Execution, current_execution
    from tools import whatsapp_tools
    drafts = WhatsAppDrafts(metadata)
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_drafts', drafts)
    for source, goal in [('internal_schedule', str(file)), ('gui', 'Prepare some other file')]:
        token = current_execution.set(Execution(deadline=float('inf'), max_calls=4, owner='one',
            request_id='test', input_source=source, user_goal=goal))
        try:
            result = json.loads(await whatsapp_tools.whatsapp_prepare_attachment.ainvoke({'recipient': 'Test', 'path': str(file)}))
        finally: current_execution.reset(token)
        assert not result['verified'] and not drafts.entries


@pytest.mark.asyncio
async def test_checked_os_preview_and_followups_without_executable_model_continuation(file, monkeypatch):
    from tools import whatsapp_tools
    from core.nodes import os_agent, supervisor_node
    drafts = WhatsAppDrafts(metadata, sender=MagicMock(side_effect=AssertionError('No sends')))
    for module in (whatsapp_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'whatsapp_drafts', drafts)
    model = MagicMock(); model.bind_tools.return_value = model
    from langchain_core.messages import AIMessage
    model.ainvoke = AsyncMock(return_value=AIMessage(content='', tool_calls=[{
        'name': 'whatsapp_prepare_attachment', 'args': {'recipient': 'Test', 'path': str(file), 'caption': 'Hello'}, 'id': 'attach'}]))
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    state = {'goal': f'Prepare the file {file} for Test on WhatsApp, caption Hello', 'session_id': 'one',
        'request_id': 'prepare', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    assert 'whatsapp_prepare_attachment' in route['supervisor_task']
    result = await os_agent.run_os_agent(state)
    record = result['completed_subtasks'][0]
    assert record['status'] == 'succeeded' and record['connection_checked']
    assert 'not uploaded or sent' in record['summary'] and 'Hello' in record['summary']
    assert model.ainvoke.call_count == 1
    follow = await supervisor_node.run_supervisor({**state, 'goal': 'Change the caption to: New caption', 'request_id': 'edit'})
    assert 'whatsapp_prepare_attachment' in follow['supervisor_task']
    blocked = await supervisor_node.run_supervisor({**state, 'goal': 'Send it', 'request_id': 'send'})
    assert blocked['next_agent'] == 'FINISH' and 'not enabled' in blocked['messages'][0].content
    drafts.sender.assert_not_called()
