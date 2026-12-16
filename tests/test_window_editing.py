import asyncio
import hashlib
import json
import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage

from core.agent_contracts import Execution, current_execution, record_evidence
from core.window_inspection import WindowInspector
from core.window_inspection_backend import UIAReader, inspect_tree
from core import window_editing_backend as backend
from core.window_reporting import summarize_editor_edit, summarize_editor_inspection
from tests.test_window_inspection import Element, Reader, hidden_native_window, window_row


GOAL = 'Replace the entire Notepad editor text with exactly BACKGROUND EDIT OK. Read back the result. Do not save.'


@pytest.fixture
def execution():
    execution = Execution(deadline=time.monotonic() + 45, max_calls=4, owner='edit_chat', user_goal=GOAL, input_source='gui')
    token = current_execution.set(execution)
    try:
        yield execution
    finally:
        current_execution.reset(token)


@pytest.fixture
def editor(monkeypatch):
    import win32gui
    from pywinauto import uia_defines
    document = Element('Editor', 'Document', 'ORIGINAL')
    document.CurrentProcessId = 123
    document.CurrentIsPassword = False
    document.CurrentIsEnabled = True
    document.CurrentNativeWindowHandle = 222
    document.GetRuntimeId = lambda: [42, 2]
    root = Element('Notepad', 'Window', children=[document])
    root.CurrentProcessId = 123
    class EditorReader(Reader):
        def root(self, handle):
            return root
        def properties(self, element):
            return {**super().properties(element), 'pattern_Value': element is document}
    reader = EditorReader()
    state = {'foreground': 999, 'writes': [], 'readonly': False, 'after_write': lambda: None}
    class Value:
        @property
        def CurrentIsReadOnly(self):
            return state['readonly']
        def SetValue(self, text):
            raise AssertionError('Notepad UIA SetValue must never be called in background mode')
    def native_settext(handle, message, wparam, text, flags, timeout):
        assert handle == 222
        state['writes'].append(text)
        document.text = text
        state['after_write']()
    monkeypatch.setattr(uia_defines, 'get_elem_interface', lambda *_args: Value())
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: state['foreground'])
    monkeypatch.setattr(win32gui, 'GetWindowText', lambda _handle: 'Notepad')
    monkeypatch.setattr(win32gui, 'GetClassName', lambda _handle: 'RichEditD2DPT')
    monkeypatch.setattr(win32gui, 'GetAncestor', lambda *_args: 111)
    monkeypatch.setattr(win32gui, 'GetWindowLong', lambda *_args: 0)
    monkeypatch.setattr(win32gui, 'SendMessageTimeout', native_settext)
    import win32process
    monkeypatch.setattr(win32process, 'GetWindowThreadProcessId', lambda _handle: (1, 123))
    monkeypatch.setattr(backend, 'validate_identity', lambda identity: identity['handle'])
    monkeypatch.setattr(backend, 'supported_host', lambda _identity: True)
    identity = {'handle': 111, 'pid': 123, 'started': 1, 'title': 'Notepad', 'title_hash': 'x', 'class_name': 'Notepad'}
    target = {'control_id': 'c2', 'runtime_id': [42, 2], 'class_name': 'TestControl',
              'automation_id': 'editor', 'method': 'native_settext', 'expected_sha256': backend.text_hash('ORIGINAL')}
    return reader, document, root, identity, target, state


@pytest.mark.parametrize('text', ['BACKGROUND EDIT OK', '', 'مرحبا\nHola\nBonjour 🚀'])
def test_checked_edit_writes_exact_text_once_and_verifies_it(editor, text):
    reader, doc, root, identity, target, state = editor
    result = backend.replace_checked_editor(identity, target, text, reader=reader)
    assert result['status'] == 'success' and result['verified'] and result['focus_unchanged']
    assert result['verified_text'] == text and doc.text == text and state['writes'] == [text]


@pytest.mark.parametrize('failure', ['changed_text', 'changed_id', 'protected', 'protected_descendant', 'readonly', 'wrong_host', 'foreground', 'method_changed', 'incomplete_editor', 'no_native_handle', 'native_readonly', 'wrong_native_root', 'wrong_native_process'])
def test_stale_unsafe_or_unsupported_edit_never_writes(editor, monkeypatch, failure):
    reader, doc, root, identity, target, state = editor
    if failure == 'changed_text':
        doc.text = 'USER CHANGED THIS'
    elif failure == 'changed_id':
        doc.GetRuntimeId = lambda: [42, 99]
    elif failure == 'protected':
        doc.password = True
    elif failure == 'protected_descendant':
        doc.children = [Element('secret', 'Edit', 'PASSWORD', True)]
    elif failure == 'readonly':
        state['readonly'] = True
    elif failure == 'wrong_host':
        monkeypatch.setattr(backend, 'supported_host', lambda _identity: False)
    elif failure == 'foreground':
        state['foreground'] = identity['handle']
    elif failure == 'method_changed':
        target['method'] = 'uia_value'
    elif failure == 'no_native_handle':
        doc.CurrentNativeWindowHandle = 0
    elif failure == 'native_readonly':
        import win32gui
        import win32con
        monkeypatch.setattr(win32gui, 'GetWindowLong', lambda *_args: win32con.ES_READONLY)
    elif failure == 'wrong_native_root':
        import win32gui
        monkeypatch.setattr(win32gui, 'GetAncestor', lambda *_args: 999)
    elif failure == 'wrong_native_process':
        import win32process
        monkeypatch.setattr(win32process, 'GetWindowThreadProcessId', lambda _handle: (1, 999))
    else:
        doc.children = [Element(str(i)) for i in range(150)]
    result = backend.replace_checked_editor(identity, target, 'NEW', reader=reader)
    assert result['status'] == 'blocked' and not result['attempted'], result
    assert state['writes'] == []


def test_change_during_preparation_is_not_overwritten(editor):
    reader, doc, root, identity, target, state = editor
    original = reader.text
    def concurrent_text(*args):
        if reader.text_reads:
            doc.text = 'USER TYPED DURING PREPARATION'
        return original(*args)
    reader.text = concurrent_text
    result = backend.replace_checked_editor(identity, target, 'NEW', reader=reader)
    assert result['status'] == 'blocked' and not state['writes']
    assert doc.text == 'USER TYPED DURING PREPARATION'


@pytest.mark.parametrize('failure', ['exception_after_write', 'focus_change', 'wrong_readback'])
def test_uncertain_write_reports_unknown_and_never_retries(editor, failure):
    reader, doc, root, identity, target, state = editor
    def after_write():
        if failure == 'exception_after_write':
            raise OSError('Provider stopped after applying the value')
        if failure == 'focus_change':
            state['foreground'] = 111
        else:
            doc.text = 'DIFFERENT VALUE'
    state['after_write'] = after_write
    result = backend.replace_checked_editor(identity, target, 'NEW', reader=reader)
    assert result['status'] == 'error' and not result['retry_safe']
    assert result['method'] == 'native_settext'
    if failure == 'focus_change':
        assert result['text_verified'] and not result['outcome_unknown'] and not result['focus_unchanged']
        assert result['foreground_is_target'] and result['verified_text'] == 'NEW'
    else:
        assert result['outcome_unknown']
    assert state['writes'] == ['NEW']


def test_same_text_is_verified_without_a_redundant_write(editor):
    reader, doc, root, identity, target, state = editor
    result = backend.replace_checked_editor(identity, target, 'ORIGINAL', reader=reader)
    assert result['status'] == 'success' and not result['attempted'] and not state['writes']


@pytest.mark.parametrize('text', ['x' * 2001, 'embedded\x00NUL'])
def test_invalid_text_is_refused_before_writing(editor, text):
    reader, doc, root, identity, target, state = editor
    result = backend.replace_checked_editor(identity, target, text, reader=reader)
    assert result['status'] == 'blocked' and not state['writes']


async def observed_editor(inspector):
    inspector._worker = AsyncMock(side_effect=[{'status': 'success', 'windows': [window_row()]},
        {'status': 'success', 'controls': [], '_editor_targets': [{'control_id': 'c7', 'method': 'native_settext',
            'runtime_id': [42, 7], 'expected_sha256': backend.text_hash('ORIGINAL'), 'class_name': 'Edit', 'automation_id': 'Editor'}]}])
    listing = await inspector.execute('list_windows')
    wid = listing['windows'][0]['window_id']
    result = await inspector.execute('inspect_window', window_id=wid)
    assert '_editor_targets' not in result and 'expected_sha256' not in json.dumps(result)
    return wid, result['editors'][0]['editor_id']


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['other_chat', 'expired', 'listing_refreshed', 'inspection_refreshed', 'readonly_goal', 'automated'])
async def test_editor_references_are_fresh_scoped_and_user_authorized(execution, invalid):
    inspector = WindowInspector()
    wid, eid = await observed_editor(inspector)
    if invalid == 'other_chat':
        execution.owner = 'another_chat'
    elif invalid == 'expired':
        inspector.targets[execution.owner][wid]['editors'][eid]['observed'] -= 61
    elif invalid == 'listing_refreshed':
        inspector._worker = AsyncMock(return_value={'status': 'success', 'windows': [window_row()]})
        await inspector.execute('list_windows')
    elif invalid == 'inspection_refreshed':
        inspector._worker = AsyncMock(return_value={'status': 'success', 'controls': []})
        await inspector.execute('inspect_window', window_id=wid)
    elif invalid == 'readonly_goal':
        execution.user_goal = 'Read the Notepad editor text. Do not click or change anything.'
    else:
        execution.input_source = 'background_task'
    inspector._worker = AsyncMock(side_effect=AssertionError('Invalid reference must not reach worker'))
    result = await inspector.execute('replace_editor_text', editor_id=eid, text='NEW')
    assert result['status'] == 'blocked'
    inspector._worker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'error', 'crash', 'cancel'])
async def test_editor_reference_is_consumed_even_on_crash_or_cancellation(execution, outcome):
    inspector = WindowInspector()
    wid, eid = await observed_editor(inspector)
    if outcome in {'crash', 'cancel'}:
        inspector._worker = AsyncMock(side_effect=OSError('Stopped') if outcome == 'crash' else asyncio.CancelledError())
    else:
        inspector._worker = AsyncMock(return_value={'status': outcome})
    if outcome == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await inspector.execute('replace_editor_text', editor_id=eid, text='NEW')
    else:
        result = await inspector.execute('replace_editor_text', editor_id=eid, text='NEW')
        if outcome != 'success':
            assert result['outcome_unknown'] and not result['retry_safe']
    result = await inspector.execute('replace_editor_text', editor_id=eid, text='NEW')
    assert result['status'] == 'blocked' and inspector._worker.await_count == 1


@pytest.mark.asyncio
async def test_known_text_but_failed_background_check_is_not_relabelled_unknown(execution):
    inspector = WindowInspector()
    wid, eid = await observed_editor(inspector)
    inspector._worker = AsyncMock(return_value={'status': 'error', 'text_verified': True,
        'focus_unchanged': False, 'outcome_unknown': False, 'method': 'native_settext'})
    result = await inspector.execute('replace_editor_text', editor_id=eid, text='NEW')
    assert result['text_verified'] and not result['outcome_unknown'] and not result['retry_safe']


@pytest.mark.parametrize('outcome', ['verified', 'unknown', 'blocked', 'missing', 'focus_changed'])
def test_edit_report_uses_verification_not_generated_prose(outcome):
    if outcome == 'verified':
        data = {'status': 'success', 'verified': True, 'focus_unchanged': True, 'verified_text': 'ACTUAL'}
    elif outcome == 'unknown':
        data = {'status': 'error', 'outcome_unknown': True}
    elif outcome == 'focus_changed':
        data = {'status': 'error', 'text_verified': True, 'focus_unchanged': False, 'foreground_is_target': True,
                'outcome_unknown': False, 'verified_text': 'ACTUAL'}
    else:
        data = {'status': 'blocked', 'reason': 'Editor changed'}
    entry = record_evidence('inspect_window' if outcome == 'missing' else 'replace_editor_text', 'x', {}, data).model_dump()
    result = {'status': 'succeeded', 'summary': 'I replaced it perfectly with INVENTED.', 'evidence': [entry]}
    summarize_editor_edit(result, GOAL)
    summarize_editor_inspection(result, GOAL)
    assert result['window_edit_checked'] and 'INVENTED' not in result['summary']
    if outcome == 'verified':
        assert 'ACTUAL' in result['summary']
    elif outcome == 'unknown':
        assert result['status'] == 'partial' and 'may already have happened' in result['summary']
    elif outcome == 'focus_changed':
        assert result['status'] == 'partial' and 'Notepad came to the foreground' in result['summary']
        assert 'may already have happened' not in result['summary']
    else:
        assert result['status'] != 'succeeded' and 'not replaced' in result['summary']


def test_unavailable_editor_keeps_specific_reason_in_reply():
    entry = record_evidence('inspect_window', 'read', {}, {'status': 'success',
        'editor_omissions': [{'control_id': 'c7', 'reason': 'The editor reports that its value is read-only'}]}).model_dump()
    result = {'status': 'succeeded', 'summary': 'Done', 'evidence': [entry]}
    summarize_editor_edit(result, GOAL)
    assert result['status'] == 'partial' and 'value is read-only' in result['summary']


@pytest.mark.parametrize('attempted', [True, False, None])
def test_verified_reply_distinguishes_actual_write_from_already_correct_text(attempted):
    entry = record_evidence('replace_editor_text', 'write', {}, {'status': 'success',
        'verified': True, 'focus_unchanged': True, 'verified_text': 'BACKGROUND EDIT OK',
        **({'attempted': attempted} if attempted is not None else {})}).model_dump()
    result = {'status': 'succeeded', 'summary': 'Changed it', 'evidence': [entry]}
    summarize_editor_edit(result, GOAL)
    assert result['status'] == 'succeeded' and 'BACKGROUND EDIT OK' in result['summary']
    assert ('replaced and read back' in result['summary']) is (attempted is True)
    assert ('no change was needed' in result['summary']) is (attempted is False)


@pytest.mark.asyncio
async def test_os_subgraph_runs_one_list_inspect_replace_workflow(monkeypatch, execution):
    from core.nodes import os_agent
    from core.control_policy import policy
    from tools import window_tools
    policy.set_enabled(True)
    inspector = WindowInspector()
    inspector._worker = AsyncMock(side_effect=[{'status': 'success', 'windows': [window_row()]},
        {'status': 'success', 'controls': [], '_editor_targets': [{'control_id': 'c7', 'runtime_id': [42, 7],
            'expected_sha256': backend.text_hash('ORIGINAL'), 'method': 'native_settext', 'class_name': 'Edit', 'automation_id': 'Editor'}]},
        {'status': 'success', 'verified': True, 'focus_unchanged': True, 'verified_text': 'BACKGROUND EDIT OK'}])
    monkeypatch.setattr(window_tools, 'inspector', inspector)
    calls = 0
    async def respond(messages):
        nonlocal calls
        calls += 1
        name, args = '', {}
        if calls == 1:
            name, args = 'list_windows', {'app_name': 'Notepad'}
        elif calls == 2:
            name, args = 'inspect_window', {'window_id': json.loads(messages[-1].content)['windows'][0]['window_id']}
        elif calls == 3:
            name, args = 'replace_editor_text', {'editor_id': json.loads(messages[-1].content)['editors'][0]['editor_id'], 'text': 'BACKGROUND EDIT OK'}
        else:
            return AIMessage(content='Wrong generated result')
        return AIMessage(content='', tool_calls=[{'id': str(calls), 'name': name, 'args': args}])
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=respond)
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': GOAL, 'session_id': 'edit_chat', 'input_source': 'gui'})
    result = result['completed_subtasks'][0]
    assert result['status'] == 'succeeded' and result['window_edit_checked']
    assert 'BACKGROUND EDIT OK' in result['summary']
    assert [e['tool'] for e in result['evidence']] == ['list_windows', 'inspect_window', 'replace_editor_text']


@pytest.mark.parametrize('value_available', [True, False])
def test_real_native_fixture_is_edited_without_keyboard_or_focus(monkeypatch, hidden_native_window, value_available):
    import psutil
    import win32gui
    handle = hidden_native_window
    title = win32gui.GetWindowText(handle)
    identity = {'handle': handle, 'pid': os.getpid(), 'started': psutil.Process().create_time(),
                'title': title, 'title_hash': hashlib.sha256(title.encode('utf-8')).hexdigest(), 'class_name': win32gui.GetClassName(handle)}
    # The disposable fixture is deliberately outside the screen; only this test
    # supplies its visibility/host eligibility. Production still checks both.
    monkeypatch.setattr(backend, 'supported_host', lambda _identity: True)
    class FixtureReader(UIAReader):
        def properties(self, element):
            props = super().properties(element)
            props['IsOffscreen'] = False
            if not value_available:
                props['pattern_Value'] = False
            return props
        def text(self, element, maximum, properties):
            # Exercise the native writer independently of the fixture's actual
            # Value-based reader; Notepad may expose a Text-only document.
            return super().text(element, maximum, {**properties, 'pattern_Value': True})
    reader = FixtureReader()
    elements = {}
    scan = inspect_tree(reader, reader.root(handle), elements=elements)
    candidates = backend.editor_candidates(identity, reader, elements, scan['controls'])
    assert len(candidates) == 1 and candidates[0]['method'] == 'native_settext', scan
    foreground = win32gui.GetForegroundWindow()
    result = backend.replace_checked_editor(identity, candidates[0], 'مرحبا BACKGROUND EDIT OK', reader=reader)
    assert result['status'] == 'success' and result['verified'], result
    assert result['verified_text'] == 'مرحبا BACKGROUND EDIT OK'
    assert result['focus_unchanged'] and win32gui.GetForegroundWindow() == foreground != handle
