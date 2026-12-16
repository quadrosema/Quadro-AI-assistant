import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from core.agent_contracts import Execution, current_execution
from core.window_inspection import WindowInspector
from core.window_inspection_backend import inspect_tree
from core.control_policy import policy


def assert_process_stopped(pid):
    """A terminated Windows process ID can remain allocated while handles exist."""
    import psutil
    import win32api
    import win32con
    import win32event
    import win32process
    if not psutil.pid_exists(pid):
        return
    try:
        handle = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION, False, pid)
    except Exception:
        assert not psutil.pid_exists(pid)
        return
    try:
        assert win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0, \
            f'Worker {pid} is still active; exit code={win32process.GetExitCodeProcess(handle)}'
    finally:
        handle.Close()


@dataclass
class Element:
    name: str
    kind: str = 'Button'
    text: str = ''
    password: object = False
    children: list = field(default_factory=list)


class Reader:
    def __init__(self):
        self.parents = {}
        self.text_reads = []

    def properties(self, element):
        return {'Name': element.name, 'ControlType': element.kind, 'IsPassword': element.password,
                'IsEnabled': True, 'IsOffscreen': False, 'HasKeyboardFocus': False,
                'AutomationId': element.name.lower(), 'ClassName': 'TestControl',
                'pattern_Text': element.kind in {'Edit', 'Document'}, 'pattern_Invoke': element.kind == 'Button'}

    def first_child(self, element):
        for child in element.children:
            self.parents[id(child)] = element
        return element.children[0] if element.children else None

    def next_sibling(self, element):
        siblings = self.parents[id(element)].children
        index = next(i for i, child in enumerate(siblings) if child is element)
        return siblings[index + 1] if index + 1 < len(siblings) else None

    def text(self, element, maximum, _properties):
        self.text_reads.append(element.name)
        return element.text[:maximum]


def test_read_only_tree_reports_controls_states_patterns_and_unsaved_text():
    root = Element('Notepad', 'Window', children=[Element('Editor', 'Document', 'UNSAVED INSPECTION TEST'), Element('Save')])
    reader = Reader()
    result = inspect_tree(reader, root)
    assert result['read_only'] and not result['truncated']
    assert result['controls'][1]['text'] == 'UNSAVED INSPECTION TEST'
    assert result['controls'][2]['available_patterns'] == ['Invoke']
    assert result['controls'][1]['parent_id'] == 'c1'
    assert reader.text_reads == ['Editor']


@pytest.mark.parametrize('password', [True, None])
def test_password_or_unknown_controls_and_their_descendants_are_redacted(password):
    secret = Element('SECRET PASSWORD', 'Edit', 'secret-value', password, children=[Element('secret-child')])
    document = Element('Document', 'Document', 'aggregate includes secret-value', children=[secret])
    root = Element('App', 'Window', children=[document])
    reader = Reader()
    result = inspect_tree(reader, root)
    serialized = json.dumps(result)
    assert 'SECRET PASSWORD' not in serialized and 'secret-value' not in serialized and 'secret-child' not in serialized
    assert result['redacted_controls'] == 1 and not reader.text_reads
    assert result['controls'][1]['text_omitted_reason']


def test_incomplete_trees_do_not_collect_aggregate_document_text():
    editor = Element('Document', 'Document', 'sensitive aggregate',
                     children=[Element('Pane', 'Pane', children=[Element('Password', password=True)])])
    root = Element('App', 'Window', children=[editor])
    reader = Reader()
    result = inspect_tree(reader, root, max_controls=2)
    assert result['truncated'] and result['control_count'] <= 2
    assert not reader.text_reads and 'sensitive aggregate' not in json.dumps(result)
    result = inspect_tree(Reader(), root, max_depth=1)
    assert result['depth_limited']


def test_unrelated_truncated_toolbar_does_not_hide_verified_editor_text():
    editor = Element('Editor', 'Document', 'JARVIS WINDOW INSPECTION TEST')
    toolbar = Element('Toolbar', 'Pane', children=[Element(f'Button {i}') for i in range(50)])
    root = Element('App', 'Window', children=[editor, toolbar])
    for limit in (10, 20):
        result = inspect_tree(Reader(), root, max_controls=limit)
        assert result['truncated'] and result['redacted_controls'] == 0
        assert result['text_readings'][0]['text'] == 'JARVIS WINDOW INSPECTION TEST'
        assert result['text_readings'][0]['text_scope_verified']


def test_unrelated_password_control_does_not_redact_a_separate_verified_editor():
    editor = Element('Editor', 'Document', 'public editor text')
    password = Element('PASSWORD SECRET', 'Edit', 'secret-value', password=True)
    result = inspect_tree(Reader(), Element('App', 'Window', children=[editor, password]))
    assert result['redacted_controls'] == 1
    assert result['text_readings'][0]['text'] == 'public editor text'
    assert 'PASSWORD SECRET' not in json.dumps(result) and 'secret-value' not in json.dumps(result)


def test_unrelated_provider_error_does_not_poison_a_complete_editor_subtree():
    class BrokenBranch(Reader):
        def first_child(self, element):
            if element.name == 'Broken toolbar':
                raise OSError('Provider failed')
            return super().first_child(element)
    root = Element('App', 'Window', children=[Element('Editor', 'Document', 'safe text'), Element('Broken toolbar', 'Pane')])
    result = inspect_tree(BrokenBranch(), root)
    assert result['provider_errors'] == 1 and result['text_readings'][0]['text'] == 'safe text'


def test_text_and_name_budgets_are_enforced():
    root = Element('x' * 1000, 'Window', children=[Element(str(i), 'Edit', 'a' * 5000) for i in range(4)])
    result = inspect_tree(Reader(), root)
    assert len(result['controls'][0]['name']) == 240
    assert sum(len(c.get('text', '')) for c in result['controls']) == 6000
    assert all(len(c.get('text', '')) <= 2000 for c in result['controls'])
    assert result['truncated'] and result['controls'][1]['text_truncated']


def test_include_text_false_never_calls_text_provider():
    reader = Reader()
    result = inspect_tree(reader, Element('Editor', 'Document', 'UNSAVED'), include_text=False)
    assert not reader.text_reads and 'text' not in result['controls'][0]


def test_provider_errors_remain_visible_and_do_not_imply_no_controls():
    class Broken(Reader):
        def first_child(self, _element):
            raise OSError('Provider inaccessible')
    result = inspect_tree(Broken(), Element('App', 'Window'))
    assert result['provider_errors'] == 1 and result['control_count'] == 1


@pytest.fixture
def execution():
    token = current_execution.set(Execution(deadline=time.monotonic() + 30, max_calls=4,
                                            owner='chat_one', user_goal='Inspect Notepad'))
    try:
        yield current_execution.get()
    finally:
        current_execution.reset(token)


def window_row():
    return {'title': 'Untitled - Notepad', 'process_name': 'notepad.exe', 'pid': 123,
            '_identity': {'handle': 45, 'pid': 123, 'started': 1000, 'title': 'Untitled - Notepad',
                          'title_hash': 'hash', 'class_name': 'Notepad'}}


@pytest.mark.asyncio
async def test_targets_are_chat_scoped_fresh_and_cannot_be_guessed(execution):
    inspector = WindowInspector()
    inspector._worker = AsyncMock(side_effect=[{'status': 'success', 'windows': [window_row()]},
                                               {'status': 'success', 'controls': [], 'read_only': True}])
    listed = await inspector.execute('list_windows', app_name='Notepad')
    target = listed['windows'][0]['window_id']
    assert '_identity' not in listed['windows'][0] and str(45) != target
    assert (await inspector.execute('inspect_window', window_id='45'))['status'] == 'blocked'
    execution.owner = 'chat_two'
    assert (await inspector.execute('inspect_window', window_id=target))['status'] == 'blocked'
    execution.owner = 'chat_one'
    result = await inspector.execute('inspect_window', window_id=target)
    assert result['read_only'] and inspector._worker.await_args.args[0]['identity']['handle'] == 45
    inspector.targets['chat_one'][target]['observed'] -= 301
    assert (await inspector.execute('inspect_window', window_id=target))['status'] == 'blocked'


@pytest.mark.asyncio
async def test_listing_refresh_invalidates_old_targets(execution):
    inspector = WindowInspector()
    inspector._worker = AsyncMock(side_effect=[{'status': 'success', 'windows': [window_row()]},
                                               {'status': 'success', 'windows': [window_row()]}])
    first = (await inspector.execute('list_windows'))['windows'][0]['window_id']
    second = (await inspector.execute('list_windows'))['windows'][0]['window_id']
    assert first != second
    assert (await inspector.execute('inspect_window', window_id=first))['status'] == 'blocked'


@pytest.mark.asyncio
async def test_missing_owner_and_mutation_operations_are_refused(execution):
    inspector = WindowInspector()
    inspector._worker = AsyncMock()
    assert (await inspector.execute('click', window_id='anything'))['status'] == 'blocked'
    execution.owner = ''
    assert (await inspector.execute('list_windows'))['status'] == 'blocked'
    inspector._worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_unfinished_cleanup_blocks_additional_workers(execution):
    inspector = WindowInspector()
    inspector.cleanup_failed = True
    inspector._worker = AsyncMock()
    result = await inspector.execute('list_windows')
    assert result['status'] == 'blocked' and 'Restart Jarvis' in result['reason']
    inspector._worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_failure_and_timeout_are_bounded_without_target_process_kill(tmp_path, execution):
    import psutil
    script = tmp_path / 'slow_worker.py'
    pid_file = tmp_path / 'worker-pid.txt'
    script.write_text('import os,sys,time\nfrom pathlib import Path\n'
                      f'Path({str(pid_file)!r}).write_text(str(os.getpid()))\n'
                      'sys.stdin.buffer.read()\ntime.sleep(60)\n', encoding='utf-8')
    inspector = WindowInspector(script, timeout=0.7)
    result = await inspector.execute('list_windows')
    assert result['status'] == 'error' and 'timed out' in result['reason']
    if pid_file.exists():
        assert_process_stopped(int(pid_file.read_text()))
    assert psutil.pid_exists(os.getpid())


@pytest.mark.asyncio
async def test_cancelled_worker_is_stopped_before_another_operation(tmp_path, execution):
    import psutil
    script, pid_file = tmp_path / 'worker.py', tmp_path / 'pid.txt'
    script.write_text('import os,sys,time\nfrom pathlib import Path\n'
                      f'Path({str(pid_file)!r}).write_text(str(os.getpid()))\n'
                      'sys.stdin.buffer.read()\ntime.sleep(60)\n', encoding='utf-8')
    inspector = WindowInspector(script, timeout=60)
    task = asyncio.create_task(inspector.execute('list_windows'))
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.01)
    assert pid_file.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_process_stopped(int(pid_file.read_text()))


@pytest.mark.asyncio
async def test_crashing_or_malformed_worker_cannot_become_success(tmp_path, execution):
    script = tmp_path / 'bad_worker.py'
    script.write_text('print("not JSON")\n', encoding='utf-8')
    assert (await WindowInspector(script).execute('list_windows'))['status'] == 'error'
    script.write_text('raise RuntimeError("reader crashed")\n', encoding='utf-8')
    assert (await WindowInspector(script).execute('list_windows'))['status'] == 'error'


@pytest.mark.asyncio
async def test_actual_window_enumeration_worker_with_no_matching_app(execution):
    inspector = WindowInspector()
    result = await inspector.execute('list_windows', app_name='__JARVIS_NO_SUCH_TEST_WINDOW_9381__', limit=2)
    assert result['status'] == 'success', result
    assert result['windows'] == [] and result['read_only'] and result['focus_unchanged']


@pytest.fixture
def hidden_native_window():
    """A native offscreen/nonactivating fixture with a separate message pump.

    Windows omits children of genuinely hidden windows from Control View. This
    fixture stays entirely outside the virtual screen and can never activate.
    """
    import win32api
    import win32con
    import win32gui
    ready, stopped = threading.Event(), threading.Event()
    state = {}
    def run():
        handle = None
        try:
            instance = win32api.GetModuleHandle(None)
            handle = win32gui.CreateWindowEx(win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW,
                'STATIC', 'Jarvis read-only UIA fixture', win32con.WS_OVERLAPPEDWINDOW,
                -30000, -30000, 400, 220, 0, 0, instance, None)
            win32gui.CreateWindowEx(0, 'EDIT', 'UNSAVED NATIVE WINDOW TEST',
                win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.ES_MULTILINE,
                5, 5, 300, 100, handle, 101, instance, None)
            win32gui.CreateWindowEx(0, 'BUTTON', 'Practice button',
                win32con.WS_CHILD | win32con.WS_VISIBLE, 5, 115, 180, 30, handle, 102, instance, None)
            win32gui.ShowWindow(handle, win32con.SW_SHOWNOACTIVATE)
            state['handle'] = handle
            ready.set()
            while not stopped.wait(0.01):
                win32gui.PumpWaitingMessages()
        except Exception as exc:
            state['error'] = exc
            ready.set()
        finally:
            if handle:
                win32gui.DestroyWindow(handle)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(3)
    try:
        if 'error' in state:
            raise state['error']
        rect = win32gui.GetWindowRect(state['handle'])
        assert rect[2] < -10000 and rect[3] < -10000
        assert win32gui.GetForegroundWindow() != state['handle']
        yield state['handle']
    finally:
        stopped.set()
        thread.join(timeout=3)


@pytest.mark.asyncio
async def test_real_uia_worker_reads_offscreen_native_fixture_without_focusing_it(execution, hidden_native_window):
    import hashlib
    import psutil
    import win32gui
    handle = hidden_native_window
    title = win32gui.GetWindowText(handle)
    identity = {'handle': handle, 'pid': os.getpid(), 'started': psutil.Process().create_time(),
                'title': title, 'title_hash': hashlib.sha256(title.encode('utf-8')).hexdigest(),
                'class_name': win32gui.GetClassName(handle)}
    inspector = WindowInspector()
    inspector.targets['chat_one'] = {'w-fixture': {'identity': identity, 'observed': time.monotonic()}}
    result = await inspector.execute('inspect_window', window_id='w-fixture', max_controls=60, max_depth=6, include_text=True)
    assert result['status'] == 'success', result
    assert result['read_only'] and win32gui.GetForegroundWindow() != handle
    assert 'Practice button' in json.dumps(result)
    assert 'UNSAVED NATIVE WINDOW TEST' in json.dumps(result), json.dumps(result, indent=2)


@pytest.mark.asyncio
async def test_os_subgraph_can_inspect_with_background_protection_on(monkeypatch, execution):
    from core.nodes import os_agent
    from tools import window_tools
    policy.set_enabled(True)
    inspector = WindowInspector()
    inspector._worker = AsyncMock(side_effect=[{'status': 'success', 'windows': [window_row()]},
        {'status': 'success', 'controls': [{'name': 'Editor', 'text': 'UNSAVED TEST'}],
         'control_count': 1, 'read_only': True, 'focus_unchanged': True}])
    monkeypatch.setattr(window_tools, 'inspector', inspector)
    calls = 0
    async def respond(messages):
        nonlocal calls
        calls += 1
        if calls == 1:
            return AIMessage(content='', tool_calls=[{'id': 'list', 'name': 'list_windows', 'args': {'app_name': 'Notepad'}}])
        if calls == 2:
            target = json.loads(messages[-1].content)['windows'][0]['window_id']
            return AIMessage(content='', tool_calls=[{'id': 'inspect', 'name': 'inspect_window', 'args': {'window_id': target}}])
        return AIMessage(content='Notepad exposes an Editor containing UNSAVED TEST.')
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=respond)
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': 'Inspect Notepad without changing it', 'session_id': 'inspection_chat'})
    outcome = result['completed_subtasks'][0]
    assert outcome['status'] == 'succeeded'
    assert [e['tool'] for e in outcome['evidence']] == ['list_windows', 'inspect_window']


@pytest.mark.asyncio
@pytest.mark.parametrize('model_include_text', [True, False])
async def test_editor_request_recovers_from_model_scanning_only_three_controls(monkeypatch, execution, model_include_text):
    from core.nodes import os_agent
    from tools import window_tools
    policy.set_enabled(True)
    root = Element('App', 'Window', children=[Element('Main', 'Pane', children=[
        Element('Content', 'Pane', children=[Element('Editor', 'Document', 'UNSAVED REGRESSION TEXT'),
                                            Element('Minimize'), Element('Maximize'), Element('Close')])])])
    # Reproduce the actual failure: the editor lies beyond the first three nodes.
    assert not inspect_tree(Reader(), root, max_controls=3)['text_readings']
    inspector = WindowInspector()
    async def worker(request):
        if request['action'] == 'list_windows':
            return {'status': 'success', 'windows': [window_row()]}
        limits = {key: request[key] for key in ('max_controls', 'max_depth', 'include_text')}
        return {'status': 'success', 'focus_unchanged': True, **inspect_tree(Reader(), root, **limits)}
    inspector._worker = AsyncMock(side_effect=worker)
    monkeypatch.setattr(window_tools, 'inspector', inspector)
    calls = 0
    async def respond(messages):
        nonlocal calls
        calls += 1
        if calls == 1:
            return AIMessage(content='', tool_calls=[{'id': 'list', 'name': 'list_windows', 'args': {'app_name': 'Notepad'}}])
        if calls == 2:
            target = json.loads(messages[-1].content)['windows'][0]['window_id']
            return AIMessage(content='', tool_calls=[{'id': 'inspect', 'name': 'inspect_window', 'args': {
                'window_id': target, 'max_controls': 3, 'max_depth': 1, 'include_text': model_include_text}}])
        return AIMessage(content='I could not read the editor.')
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=respond)
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': 'Inspect Notepad. Read its editor text and tell me three controls. Do not change anything.',
                                        'session_id': 'inspection_chat'})
    outcome = result['completed_subtasks'][0]
    assert outcome['status'] == 'succeeded' and outcome['inspection_checked']
    assert 'UNSAVED REGRESSION TEXT' in outcome['summary']
    assert all(name in outcome['summary'] for name in ('Minimize', 'Maximize', 'Close'))
    request = inspector._worker.call_args_list[-1].args[0]
    assert (request['max_controls'], request['max_depth'], request['include_text']) == (60, 6, True)
    assert len(outcome['evidence']) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('goal', ['Inspect control metadata only; do not collect content.',
                                'Inspect the controls. Do not read the editor text.',
                                'Inspect the controls without reading document text.'])
@pytest.mark.parametrize('model_include_text', [True, False])
async def test_metadata_only_tool_keeps_small_scan_and_does_not_read_text(monkeypatch, execution, goal, model_include_text):
    from tools import window_tools
    execution.user_goal = goal
    inspector = WindowInspector()
    reader = Reader()
    async def worker(request):
        if request['action'] == 'list_windows':
            return {'status': 'success', 'windows': [window_row()]}
        return {'status': 'success', **inspect_tree(reader, Element('Editor', 'Document', 'PRIVATE'),
                **{key: request[key] for key in ('max_controls', 'max_depth', 'include_text')})}
    inspector._worker = AsyncMock(side_effect=worker)
    monkeypatch.setattr(window_tools, 'inspector', inspector)
    listed = await inspector.execute('list_windows')
    result = json.loads(await window_tools.inspect_window.ainvoke({
        'window_id': listed['windows'][0]['window_id'], 'max_controls': 3, 'max_depth': 1, 'include_text': model_include_text}))
    assert not reader.text_reads and not result['text_readings']
    request = inspector._worker.call_args_list[-1].args[0]
    assert (request['max_controls'], request['max_depth'], request['include_text']) == (3, 1, False)
