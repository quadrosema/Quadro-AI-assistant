"""No real WhatsApp profile, browser, account or messages in these tests."""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.whatsapp_startup import OnDemandWhatsApp, connection_provider, needs_connection, saved_link
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def snapshot(phase='connected', **changes):
    return {'status': 'success', 'verified': True, 'connected': phase == 'connected',
        'phase': phase, 'saved_session': True, **changes}


def setup(states, **kwargs):
    values = iter(states)
    last = states[-1]
    check = MagicMock(side_effect=lambda: next(values, last))
    linked = MagicMock(return_value=True)
    child = SimpleNamespace(start=MagicMock(), close=AsyncMock())
    factory = MagicMock(return_value=child)
    manager = OnDemandWhatsApp(check=check, linked=linked, factory=factory,
        interval=.001, timeout=.1, **kwargs)
    return manager, check, linked, factory, child


def test_saved_marker_is_small_boolean_only_and_never_reads_authentication(tmp_path):
    root = tmp_path / 'whatsapp'; root.mkdir()
    assert not saved_link(root)
    for data in [{'linked': False}, {'linked': 1}, {'linked': True, 'extra': 'private'}, 'private']:
        (root / 'linked.json').write_text(json.dumps(data))
        assert not saved_link(root)
    (root / 'linked.json').write_text('{"linked":true}')
    assert saved_link(root)
    (root / 'linked.json').write_text(' ' * 600 + '{"linked":true}')
    assert not saved_link(root)


def test_constructing_manager_does_not_check_accounts_or_start_processes():
    manager, check, linked, factory, child = setup([snapshot()])
    check.assert_not_called(); linked.assert_not_called(); factory.assert_not_called()


@pytest.mark.asyncio
async def test_existing_connection_is_reused_without_ownership_or_activation():
    manager, check, linked, factory, child = setup([snapshot()])
    assert await manager.ensure() is None
    await manager.close()
    linked.assert_not_called(); factory.assert_not_called(); child.close.assert_not_called()


@pytest.mark.asyncio
async def test_first_task_starts_once_waits_and_quit_closes_only_owned_child():
    manager, check, linked, factory, child = setup([snapshot('not_running'), snapshot('starting'), snapshot()])
    assert await manager.ensure() is None
    assert await manager.ensure() is None
    child.start.assert_called_once(); factory.assert_called_once(); linked.assert_called_once()
    await manager.close(); await manager.close()
    child.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_start():
    manager, check, linked, factory, child = setup([snapshot('not_running'), snapshot()])
    assert await asyncio.gather(manager.ensure(), manager.ensure()) == [None, None]
    child.start.assert_called_once()
    await manager.close()


@pytest.mark.asyncio
async def test_missing_link_asks_for_manual_pairing_without_launching():
    manager, check, linked, factory, child = setup([snapshot('not_running')])
    linked.return_value = False
    assert 'manual pairing' in await manager.ensure()
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['pairing', 'auth_failed', 'logged_out', 'stopped', 'disconnected', 'error', 'stopping'])
async def test_external_panel_state_is_not_overridden(phase):
    manager, check, linked, factory, child = setup([snapshot(phase)])
    assert await manager.ensure()
    factory.assert_not_called(); child.close.assert_not_called()


@pytest.mark.asyncio
async def test_existing_startup_is_waited_for_without_launching():
    manager, check, linked, factory, child = setup([snapshot('starting'), snapshot()])
    assert await manager.ensure() is None
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_expired_saved_link_needs_manual_panel_and_never_shows_qr():
    manager, check, linked, factory, child = setup([snapshot('not_running'), snapshot('pairing')])
    assert 'manual pairing' in await manager.ensure()
    child.start.assert_called_once()
    await manager.close()


@pytest.mark.asyncio
async def test_wait_timeout_has_no_task_or_repeated_process_launch():
    manager, check, linked, factory, child = setup([snapshot('not_running')])
    manager.timeout = .006
    assert 'not ready' in await manager.ensure()
    assert 'repeatedly restart' in await manager.ensure()
    child.start.assert_called_once()
    await manager.close()


@pytest.mark.asyncio
async def test_failed_request_cannot_resume_itself_after_late_connection():
    manager, check, linked, factory, child = setup([snapshot('not_running')])
    manager.timeout = .003
    failed = await manager.ensure(request_id='original')
    assert failed
    check.side_effect = lambda: snapshot()
    before = check.call_count
    assert await manager.ensure(request_id='original') == failed
    assert check.call_count == before
    assert await manager.ensure(request_id='new-request') is None
    child.start.assert_called_once()
    await manager.close()


@pytest.mark.asyncio
async def test_cancelled_start_closes_owned_child_preserves_link_and_does_not_retry():
    manager, check, linked, factory, child = setup([snapshot('not_running'), snapshot('starting')])
    manager.interval = 1
    task = asyncio.create_task(manager.ensure())
    for _ in range(100):
        if child.start.called: break
        await asyncio.sleep(.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    child.close.assert_awaited_once()
    assert manager.child is None and manager.attempted


@pytest.mark.asyncio
async def test_start_error_closes_partial_child_and_does_not_log_private_data(capsys):
    manager, check, linked, factory, child = setup([snapshot('not_running')])
    child.start.side_effect = RuntimeError('PRIVATE PROFILE TOKEN')
    result = await manager.ensure()
    child.close.assert_awaited_once()
    assert 'PRIVATE' not in result + capsys.readouterr().out
    assert 'repeatedly restart' in await manager.ensure()


@pytest.mark.asyncio
async def test_shutdown_while_initial_status_pending_cannot_launch_late_child():
    manager, check, linked, factory, child = setup([snapshot('not_running')])
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed():
        entered.set(); await release.wait(); return snapshot('not_running')
    manager.snapshot = delayed
    task = asyncio.create_task(manager.ensure())
    await entered.wait(); await manager.close(); release.set()
    assert 'shutting down' in await task
    factory.assert_not_called()


@pytest.mark.parametrize('goal,task,source,expected', [
    ('Is WhatsApp connected?', '', 'gui', True),
    ('Summarize Gmail attachment 1 and draft a WhatsApp message to Pat using the summary.', '', 'gui', True),
    ('Find my WhatsApp chat with Pat', '', 'internal_schedule', False),
    ('1', 'Continue the WhatsApp lookup.', 'gui', True),
    ('Show my WhatsApp draft', '', 'gui', False),
    ('Cancel my draft', 'Call whatsapp_draft for this WhatsApp draft.', 'gui', False),
    ('Change the caption to: New caption', 'Edit WhatsApp draft.', 'gui', False),
    ('Open Notepad', 'Open Notepad', 'gui', False),
    ('Read WhatsApp and open Notepad', 'Open Notepad', 'gui', False),
    ('Is WhatsApp connected?', 'Call whatsapp_connection_status once.', 'gui', True),
])
def test_preflight_only_for_human_whatsapp_tasks_not_local_preview_or_cancel(goal, task, source, expected):
    assert needs_connection({'goal': goal, 'supervisor_task': task or goal, 'input_source': source}) is expected


@pytest.mark.asyncio
async def test_failed_connection_stops_before_model_read_lookup_or_send(monkeypatch):
    from core.nodes import os_agent
    connector = AsyncMock(return_value='WhatsApp needs manual pairing.')
    model = MagicMock(side_effect=AssertionError('No model/tool actions before connected'))
    monkeypatch.setattr(os_agent, 'get_driver', model)
    token = connection_provider.set(connector)
    try:
        result = await os_agent.run_os_agent({'goal': 'Find my WhatsApp chat with Pat',
            'input_source': 'gui', 'session_id': 'one'})
    finally:
        connection_provider.reset(token)
    record = result['completed_subtasks'][0]
    assert record['status'] == 'failed' and record['connection_checked']
    assert record['summary'] == 'WhatsApp needs manual pairing.'
    connector.assert_awaited_once(); model.assert_not_called()


@pytest.mark.asyncio
async def test_ready_preflight_continues_status_task_with_normal_checked_evidence(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent
    from tools import whatsapp_tools
    connector = AsyncMock(return_value=None)
    status = MagicMock(return_value={**snapshot(), 'mode': 'reviewed_send'})
    monkeypatch.setattr(whatsapp_tools, 'status', status)
    model = MagicMock(); model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[
        {'id': 'status', 'name': 'whatsapp_connection_status', 'args': {}}]), AIMessage(content='Done')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    token = connection_provider.set(connector)
    try:
        result = await os_agent.run_os_agent({'goal': 'Is WhatsApp connected?',
            'input_source': 'gui', 'session_id': 'one', 'request_id': 'check'})
    finally:
        connection_provider.reset(token)
    record = result['completed_subtasks'][0]
    assert record['connection_checked'] and record['status'] == 'succeeded'
    assert 'connected in the background' in record['summary']
    connector.assert_awaited_once(); status.assert_called_once()


@pytest.mark.asyncio
async def test_service_propagates_connection_provider_only_during_its_graph_stream():
    from core.agent_service import AgentService
    connector = AsyncMock()
    seen = []
    class Graph:
        async def astream(self, *args, **kwargs):
            seen.append(connection_provider.get())
            yield {'supervisor_node': {'next_agent': 'FINISH'}}
    service = AgentService(Graph(), 'one', asyncio.get_running_loop())
    service.whatsapp_connection_provider = connector
    req = SimpleNamespace(request_id='test', attachments=())
    assert connection_provider.get() is None
    chunks = [chunk async for chunk in service._stream_with_attachments({}, req, 'one')]
    assert chunks and seen == [connector] and connection_provider.get() is None
    connector.assert_not_called()


def test_duplicate_hidden_launch_never_requests_window_activation(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from interfaces.single_instance import SingleInstance
    app = QApplication.instance() or QApplication([])
    first, second = SingleInstance(tmp_path), SingleInstance(tmp_path)
    try:
        assert first.acquire()
        activated = MagicMock(); first.activated.connect(activated)
        assert not second.acquire(activate_existing=False)
        app.processEvents()
        activated.assert_not_called()
    finally:
        second.release(); first.release()


def test_hidden_launcher_command_is_windowless_and_owned(monkeypatch):
    from core import whatsapp_startup
    from core import worker_process
    job = MagicMock(); process = MagicMock(pid=123)
    monkeypatch.setattr(worker_process, 'WorkerJob', lambda: job)
    popen = MagicMock(return_value=process)
    monkeypatch.setattr(whatsapp_startup.subprocess, 'Popen', popen)
    child = whatsapp_startup.HiddenConnection(); child.start()
    args, kwargs = popen.call_args
    assert args[0][-1] == '--background' and kwargs['creationflags'] & 4
    assert kwargs['creationflags'] & whatsapp_startup.subprocess.CREATE_NO_WINDOW
    assert kwargs['stdout'] == kwargs['stderr'] == whatsapp_startup.subprocess.DEVNULL
    job.attach_and_resume.assert_called_once_with(123)


@pytest.mark.parametrize('hidden', [True, False])
def test_connection_helper_shows_panel_only_on_manual_launch(monkeypatch, hidden):
    import sys
    from tools import whatsapp_connection
    from core import whatsapp_companion, whatsapp_startup
    from interfaces import single_instance, whatsapp_pairing
    from PySide6 import QtWidgets
    app, instance, companion, panel = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    app.exec.return_value = 0; instance.acquire.return_value = True
    monkeypatch.setattr(sys, 'argv', ['whatsapp_connection.py'] + (['--background'] if hidden else []))
    monkeypatch.setattr(whatsapp_startup, 'saved_link', lambda: True)
    monkeypatch.setattr(QtWidgets, 'QApplication', lambda *args: app)
    monkeypatch.setattr(single_instance, 'SingleInstance', lambda *args: instance)
    monkeypatch.setattr(whatsapp_companion, 'Companion', lambda: companion)
    monkeypatch.setattr(whatsapp_pairing, 'PairingPanel', lambda *args: panel)
    assert whatsapp_connection.main() == 0
    instance.acquire.assert_called_once_with(activate_existing=not hidden)
    companion.start.assert_called_once(); companion.close.assert_called_once()
    if hidden: panel.show.assert_not_called()
    else: panel.show.assert_called_once()


def test_hidden_helper_without_saved_link_exits_before_qt_or_browser(monkeypatch):
    import sys
    from tools import whatsapp_connection
    from core import whatsapp_startup, whatsapp_companion
    monkeypatch.setattr(sys, 'argv', ['whatsapp_connection.py', '--background'])
    monkeypatch.setattr(whatsapp_startup, 'saved_link', lambda: False)
    factory = MagicMock(side_effect=AssertionError('No browser without a saved link'))
    monkeypatch.setattr(whatsapp_companion, 'Companion', factory)
    assert whatsapp_connection.main() == 1
    factory.assert_not_called()
