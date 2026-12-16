import asyncio
import json
import os
from pathlib import Path
import queue
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from core.control_policy import ControlPolicy, policy
from core.file_operations import perform


def test_default_on_persistence_and_invalid_settings_fail_closed(tmp_path):
    path = tmp_path / 'mode.json'
    assert ControlPolicy(path).enabled
    settings = ControlPolicy(path)
    settings.set_enabled(False)
    assert not ControlPolicy(path).enabled
    path.write_text('{broken', encoding='utf-8')
    assert ControlPolicy(path).enabled
    path.write_text('{"background_mode":"false"}', encoding='utf-8')
    assert ControlPolicy(path).enabled


def test_failed_save_does_not_disable_live_protection(tmp_path, monkeypatch):
    settings = ControlPolicy(tmp_path / 'mode.json')
    assert settings.enabled
    monkeypatch.setattr(os, 'replace', lambda *_: (_ for _ in ()).throw(OSError('disk failure')))
    with pytest.raises(OSError):
        settings.set_enabled(False)
    assert settings.enabled
    assert not list(tmp_path.glob('.control-*'))


@pytest.mark.asyncio
async def test_real_tool_entrypoints_block_before_any_desktop_work(monkeypatch):
    from tools import system_tools as tools
    policy.set_enabled(True)
    monkeypatch.setattr(tools, '_ensure_com_thread', lambda: pytest.fail('No desktop worker may start'))
    monkeypatch.setattr(tools.psutil, 'process_iter', lambda *_: pytest.fail('No process may be touched'))
    cases = [(tools.open_application, {'app_name': 'Notepad'}),
             (tools.focus_window, {'window_title': 'Notepad'}),
             (tools.manage_window_layout, {'partial_title': 'Notepad', 'action': 'maximize'}),
             (tools.kill_process, {'process_name': 'notepad', 'confirmation': True}),
             (tools.set_process_priority, {'process_name': 'notepad', 'priority': 'high', 'confirmation': True})]
    for fn, args in cases:
        result = json.loads(await fn.ainvoke(args))
        assert result['status'] == 'blocked' and result['code'] == 'background_mode'


def test_queued_com_action_rechecks_mode_and_skips_abandoned_work(monkeypatch):
    from tools import system_tools as tools
    tasks = queue.Queue()
    touched = []
    tasks.put(('pending', lambda: touched.append('ran'), (), 'open_application'))
    tasks.put(('cancelled', lambda: touched.append('late'), (), 'set_volume'))
    tasks.put(None)
    events = {'pending': threading.Event()}
    monkeypatch.setattr(tools, '_com_queue', tasks)
    monkeypatch.setattr(tools, '_com_events', events)
    monkeypatch.setattr(tools, '_com_results', {})
    monkeypatch.setattr(tools.comtypes, 'CoInitialize', lambda: None)
    monkeypatch.setattr(tools.comtypes, 'CoUninitialize', lambda: None)
    policy.set_enabled(True)
    tools._com_worker()
    assert not touched and events['pending'].is_set()
    assert json.loads(tools._com_results['pending'])['status'] == 'blocked'


@pytest.mark.asyncio
async def test_background_cannot_be_bypassed_with_confirmation_or_skill():
    from core.nodes.os_agent import safe_os_tool_call
    from core.nodes.skill_executor import skill_executor_node
    policy.set_enabled(True)
    fn = MagicMock(ainvoke=AsyncMock())
    result = await safe_os_tool_call(fn, 'kill_process', {'confirmation': True},
                                     {'confirmation_verified': True, 'user_goal': 'yes'})
    assert json.loads(result)['status'] == 'blocked'
    fn.ainvoke.assert_not_awaited()
    result = await skill_executor_node({'next_agent': 'skill:anything'})
    assert result['completed_subtasks'][0]['status'] == 'blocked'


@pytest.mark.asyncio
async def test_mode_commands_are_exact_and_do_not_call_model():
    from core.agent_service import AgentService, TurnRequest
    from core.events import TurnResponse
    graph = MagicMock()
    service = AgentService(graph, 'test', asyncio.get_running_loop())
    service._clear_confirmation = AsyncMock()
    events = service.subscribe()
    await service._process_turn(TurnRequest('one', '/background on', 'gui'))
    event = events.get_nowait()
    assert isinstance(event, TurnResponse) and 'on' in event.text
    assert policy.enabled and ControlPolicy(policy.path).enabled
    graph.astream.assert_not_called()
    service._clear_confirmation.assert_awaited_once()
    await service._process_turn(TurnRequest('two', '/background off', 'terminal'))
    assert not policy.enabled


def test_file_lifecycle_verifies_content_without_overwrite(tmp_path):
    folder = tmp_path / 'files'
    assert perform('create_folder', path=str(folder))['verified']
    original, copied, renamed = (folder / name for name in ('a.txt', 'copy.txt', 'renamed.txt'))
    text = 'Hello مرحبا español français\n'
    assert perform('create_text_file', path=str(original), content=text)['verified']
    assert perform('create_text_file', path=str(original), content='WRONG')['status'] == 'blocked'
    assert original.read_text(encoding='utf-8') == text
    result = perform('copy_file', path=str(original), destination=str(copied))
    assert result['verified'] and original.exists() and copied.read_bytes() == original.read_bytes()
    result = perform('move_file', path=str(copied), destination=str(renamed))
    assert result['verified'] and not copied.exists() and renamed.read_bytes() == original.read_bytes()
    assert perform('move_file', path=str(original), destination=str(renamed))['status'] == 'blocked'
    assert original.exists()
    result = perform('read_text_file', path=str(renamed), max_chars=6)
    assert result['text'] == text[:6] and result['has_more'] and result['content_is_untrusted']
    assert perform('read_text_file', path=str(renamed), offset=result['next_offset'])['text'] == text[6:]


def test_binary_copy_allowed_but_binary_read_and_execution_unavailable(tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF\x00sample')
    assert perform('read_text_file', path=str(source))['status'] == 'error'
    assert perform('copy_file', path=str(source), destination=str(tmp_path / 'copy.pdf'))['verified']
    assert perform('create_text_file', path=str(tmp_path / 'run.exe'), content='no')['status'] == 'error'


def test_search_is_scoped_sorted_filtered_and_honest_about_limits(tmp_path):
    for i in range(3):
        path = tmp_path / f'{i}.txt'
        path.write_text(str(i), encoding='utf-8')
        os.utime(path, (1000 + i, 1000 + i))
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'inner.txt').write_text('inner', encoding='utf-8')
    result = perform('find_files', directory=str(tmp_path), pattern='*.txt', limit=2)
    assert result['matched'] == 3 and result['truncated']
    assert [f['name'] for f in result['files']] == ['2.txt', '1.txt']
    result = perform('find_files', directory=str(tmp_path), pattern='inner*', recursive=True)
    assert result['files'][0]['name'] == 'inner.txt'
    result = perform('find_files', directory=str(tmp_path), pattern='*.txt', modified_after='2000-01-01')
    assert result['files'] == []
    assert perform('find_files', directory=str(tmp_path), pattern='../*')['status'] == 'error'


@pytest.mark.parametrize('name', ['.env', '.env.backup', 'jarvis-keys.json', 'credentials.json', 'id_rsa', 'private.key'])
def test_sensitive_files_cannot_be_read_copied_or_changed(tmp_path, name):
    path = tmp_path / name
    path.write_text('secret', encoding='utf-8')
    for action, args in [('file_info', {}), ('read_text_file', {}),
                         ('copy_file', {'destination': str(tmp_path / 'leak.txt')}),
                         ('move_file', {'destination': str(tmp_path / 'leak.txt')})]:
        assert perform(action, path=str(path), **args)['status'] == 'blocked'
    assert not (tmp_path / 'leak.txt').exists()


def test_protected_roots_relative_paths_and_no_recursive_folder_moves(tmp_path, monkeypatch):
    from core import file_operations as files
    project = tmp_path / 'installation'
    project.mkdir()
    vault = tmp_path / 'vault'
    vault.mkdir()
    monkeypatch.setattr(files, 'PROJECT_ROOT', project)
    monkeypatch.setenv('OBSIDIAN_VAULT_ROOT', str(vault))
    assert perform('create_text_file', path=str(project / 'main.py'), content='bad')['status'] == 'blocked'
    assert perform('create_text_file', path=str(vault / 'note.md'), content='bad')['status'] == 'blocked'
    assert perform('file_info', path='relative.txt')['status'] == 'error'
    assert perform('move_file', path=str(tmp_path), destination=str(tmp_path / 'new'))['status'] == 'error'


def test_hardlinks_cannot_alias_protected_files(tmp_path):
    target = tmp_path / 'private.txt'
    target.write_text('secret', encoding='utf-8')
    alias = tmp_path / 'alias.txt'
    os.link(target, alias)
    assert perform('read_text_file', path=str(alias))['status'] == 'blocked'


def test_move_does_not_remove_a_source_that_changed_after_copy(tmp_path, monkeypatch):
    from core import file_operations as files
    source, destination = tmp_path / 'source.txt', tmp_path / 'destination.txt'
    source.write_text('original', encoding='utf-8')
    publish = files._publish
    def changed(*args, **kwargs):
        result = publish(*args, **kwargs)
        source.write_text('external edit', encoding='utf-8')
        return result
    monkeypatch.setattr(files, '_publish', changed)
    result = perform('move_file', path=str(source), destination=str(destination))
    assert result['status'] == 'requested' and source.read_text() == 'external edit'
    assert destination.read_text() == 'original'


@pytest.mark.asyncio
async def test_real_os_subgraph_can_write_files_while_background_is_on(tmp_path, monkeypatch):
    from core.nodes import os_agent
    policy.set_enabled(True)
    path = tmp_path / 'background.txt'
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[{'id': 'write', 'name': 'create_text_file',
                    'args': {'path': str(path), 'content': 'BACKGROUND OK'}}]),
        AIMessage(content='Created and verified the file.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': f'Create {path} containing BACKGROUND OK'})
    record = result['completed_subtasks'][0]
    assert record['status'] == 'succeeded' and record['evidence'][0]['status'] == 'success'
    assert path.read_text() == 'BACKGROUND OK'


@pytest.mark.asyncio
async def test_generated_success_cannot_hide_a_background_block(monkeypatch):
    from core.nodes import os_agent
    policy.set_enabled(True)
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[{'id': 'open', 'name': 'open_application', 'args': {'app_name': 'Notepad'}}]),
        AIMessage(content='Notepad opened successfully.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = (await os_agent.run_os_agent({'goal': 'Open Notepad'}))['completed_subtasks'][0]
    assert result['status'] == 'blocked' and 'Not run' in result['summary']
    assert 'opened successfully' not in result['summary'] and 'pending_confirmation' not in result


def test_local_file_age_request_is_not_forced_to_web_research():
    from core.nodes.supervisor_node import _is_realtime_query
    assert not _is_realtime_query('Find files in Downloads from the last 48 hours')
    assert not _is_realtime_query(r'Read D:\Documents\news.txt')
    assert _is_realtime_query('Find the latest news')


def test_standard_folder_alias_uses_resolved_windows_location(tmp_path, monkeypatch):
    from core import file_operations as files
    monkeypatch.setattr(files, 'user_folder', lambda name: tmp_path)
    assert perform('file_info', path='Documents')['path'] == str(tmp_path)


def test_text_and_copy_limits_do_not_publish_partial_files(tmp_path, monkeypatch):
    from core import file_operations as files
    source = tmp_path / 'large.txt'
    source.write_bytes(b'a' * 12)
    monkeypatch.setattr(files, 'MAX_BYTES', 10)
    destination = tmp_path / 'copy.txt'
    assert perform('copy_file', path=str(source), destination=str(destination))['status'] == 'error'
    assert not destination.exists()
    monkeypatch.setattr(files, 'MAX_TEXT_BYTES', 5)
    assert perform('read_text_file', path=str(source))['status'] == 'error'
    assert perform('create_text_file', path=str(destination), content='123456')['status'] == 'error'
    assert not destination.exists()


def test_search_skips_sensitive_and_private_subtrees(tmp_path):
    hidden = tmp_path / '.ssh'
    hidden.mkdir()
    (hidden / 'data.txt').write_text('secret', encoding='utf-8')
    (tmp_path / '.env').write_text('secret', encoding='utf-8')
    (tmp_path / 'visible.txt').write_text('visible', encoding='utf-8')
    result = perform('find_files', directory=str(tmp_path), recursive=True)
    assert [f['name'] for f in result['files']] == ['visible.txt']
    assert result['skipped'] == 2


def test_symlink_or_junction_is_never_followed(tmp_path):
    source, alias = tmp_path / 'real', tmp_path / 'alias'
    source.mkdir()
    (source / 'file.txt').write_text('private', encoding='utf-8')
    try:
        alias.symlink_to(source, target_is_directory=True)
    except OSError:
        # Windows unprivileged junction creation, confined to this test directory.
        import subprocess
        completed = subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(source)], capture_output=True)
        if completed.returncode:
            pytest.skip('This filesystem does not permit test links')
    assert perform('read_text_file', path=str(alias / 'file.txt'))['status'] == 'blocked'


def test_background_setting_and_tray_toggle_share_durable_policy(tmp_path):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication, QDialog
    from core.conversation_store import ConversationStore
    from interfaces.live_chat import LiveChatWindow
    from interfaces.gui_settings import GuiSettingsDialog
    from interfaces.tray_controller import TrayController
    from tests.test_tray import FakeTray
    app = QApplication.instance() or QApplication([])
    store = ConversationStore(tmp_path / 'gui.sqlite3')
    window = LiveChatWindow(store, SimpleNamespace(subscribe=lambda: asyncio.Queue()), asyncio.Event())
    tray = TrayController(window, tray_factory=FakeTray, available=True)
    registration = SimpleNamespace(status=lambda: 'disabled', set_enabled=lambda _: None)
    dialog = GuiSettingsDialog(window, registration)
    try:
        dialog.background_mode.setChecked(True)
        assert policy.enabled and ControlPolicy(policy.path).enabled
        dialog.reject()  # Like startup settings, this control applies immediately.
        assert dialog.result() == QDialog.DialogCode.Rejected and policy.enabled
        tray.sync_background()
        assert tray.background_action.isChecked()
        tray.background_action.trigger()
        assert not policy.enabled and not ControlPolicy(policy.path).enabled
    finally:
        dialog.close()
        tray.dispose()
        window.tray_controller = None
        window.close()
        store.close()


@pytest.mark.asyncio
async def test_cancelled_file_task_never_mutates_after_waiting_for_worker(tmp_path, monkeypatch):
    from tools import file_tools
    entered, released, finished = threading.Event(), threading.Event(), threading.Event()
    original = file_tools.perform
    def delayed(*args, **kwargs):
        entered.set()
        assert released.wait(3)
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()
    monkeypatch.setattr(file_tools, 'perform', delayed)
    path = tmp_path / 'must-not-exist.txt'
    task = asyncio.create_task(file_tools._run('create_text_file', path=str(path), content='no'))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        released.set()
    assert await asyncio.to_thread(finished.wait, 3)
    assert not path.exists()


def test_cancellation_before_publication_removes_staging_file(tmp_path, monkeypatch):
    from core import file_operations as files
    cancelled = threading.Event()
    original = files._digest
    def cancelling(path):
        result = original(path)
        cancelled.set()
        return result
    monkeypatch.setattr(files, '_digest', cancelling)
    path = tmp_path / 'must-not-exist.txt'
    result = perform('create_text_file', path=str(path), content='no', cancelled=cancelled)
    assert result['status'] == 'error' and not path.exists()
    assert not list(tmp_path.glob('.jarvis-file-*'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows filename semantics')
@pytest.mark.parametrize('name', ['wrong.txt ', 'wrong.txt.', 'NUL.txt', 'file.txt:stream'])
def test_ambiguous_windows_paths_are_rejected(tmp_path, name):
    result = perform('create_text_file', path=str(tmp_path / name), content='no')
    assert result['status'] == 'error'
