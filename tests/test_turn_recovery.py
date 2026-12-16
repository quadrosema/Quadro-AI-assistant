import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from PySide6.QtWidgets import QApplication, QLabel, QPushButton
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from core.agent_service import AgentService
from core.attachments import Attachment
from core.conversation_store import ConversationStore
from core.events import TurnEnded, TurnError, TurnResponse
from core.nodes import supervisor_node
from core.state import JarvisState
from core import memory
from interfaces.live_chat import LiveChatWindow


async def until(predicate):
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(.005)
    assert predicate()


@pytest.mark.asyncio
async def test_terminal_failure_finishes_stream_before_clearing_confirmation():
    steps = []
    class Graph:
        async def astream(self, inputs, config):
            yield {'supervisor_node': {'next_agent': 'FINISH', 'turn_error': 'Model unavailable'}}
            steps.append('checkpoint finished')

        async def aupdate_state(self, config, update):
            steps.append('confirmation cleared')

    service = AgentService(Graph(), 'session', asyncio.get_running_loop())
    events = service.subscribe()
    dispatcher = asyncio.create_task(service.run())
    try:
        rid = service.submit_turn('Help me plan', 'gui')
        event = await asyncio.wait_for(events.get(), 2)
        while not isinstance(event, TurnEnded):
            if isinstance(event, TurnError):
                assert event.request_id == rid and event.error == 'Model unavailable'
            assert not isinstance(event, TurnResponse)
            event = await asyncio.wait_for(events.get(), 2)
        assert steps == ['checkpoint finished', 'confirmation cleared']
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_active_and_queued_turn_does_not_dispatch_queued_action():
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    seen = []
    class Graph:
        async def astream(self, inputs, config):
            seen.append(inputs['goal'])
            if inputs['goal'] == 'waiting':
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            yield {'supervisor_node': {'messages': [AIMessage(content='Done')]}}
        def get_state(self, config):
            return SimpleNamespace(values={})
    service = AgentService(Graph(), 'session', asyncio.get_running_loop())
    events = service.subscribe()
    dispatcher = asyncio.create_task(service.run())
    try:
        first = service.submit_turn('waiting', 'gui')
        await entered.wait()
        second = service.submit_turn('must not run', 'gui')
        service.cancel_turn(second)
        service.cancel_turn(first)
        await until(lambda: cancelled.is_set() and not service._requests)
        third = service.submit_turn('new turn', 'gui')
        await until(lambda: 'new turn' in seen and not service._requests)
        delivered = []
        while not events.empty(): delivered.append(events.get_nowait())
        assert seen == ['waiting', 'new turn']
        for rid in (first, second):
            assert len([e for e in delivered if isinstance(e, TurnError) and e.request_id == rid and e.interrupted]) == 1
            assert len([e for e in delivered if isinstance(e, TurnEnded) and e.request_id == rid]) == 1
            assert not any(isinstance(e, TurnResponse) and e.request_id == rid for e in delivered)
        assert any(isinstance(e, TurnResponse) and e.request_id == third for e in delivered)
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_clears_real_checkpoint_confirmation_without_replaying_action():
    entered = asyncio.Event()
    calls = []
    async def node(state):
        calls.append(state['goal'])
        if state['goal'] == 'waiting':
            entered.set()
            await asyncio.Event().wait()
        return {'messages': [AIMessage(content='Finished')]}
    builder = StateGraph(JarvisState)
    builder.add_node('supervisor_node', node)
    builder.add_edge(START, 'supervisor_node')
    builder.add_edge('supervisor_node', END)
    graph = builder.compile(checkpointer=MemorySaver())
    config = {'configurable': {'thread_id': 'session'}}
    await graph.aupdate_state(config, {'messages': [], 'completed_subtasks': [],
        'pending_confirmation': {'tool': 'terminate_process', 'args': {}}, 'confirmed_action': None})
    service = AgentService(graph, 'session', asyncio.get_running_loop())
    dispatcher = asyncio.create_task(service.run())
    try:
        rid = service.submit_turn('waiting', 'gui')
        await entered.wait()
        service.cancel_turn(rid)
        await until(lambda: not service._requests)
        assert graph.get_state(config).values['pending_confirmation'] is None
        service.submit_turn('yes', 'gui')
        await until(lambda: calls == ['waiting', 'yes'] and not service._requests)
        assert calls == ['waiting', 'yes']
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_deadline_produces_error_and_dispatcher_remains_usable():
    class Graph:
        async def astream(self, inputs, config):
            await asyncio.Event().wait()
            yield
    service = AgentService(Graph(), 'session', asyncio.get_running_loop(), turn_timeout=.02)
    events = service.subscribe()
    dispatcher = asyncio.create_task(service.run())
    try:
        rid = service.submit_turn('blocked', 'gui')
        await until(lambda: not events.empty())
        await until(lambda: not service._requests)
        delivered=[]
        while not events.empty(): delivered.append(events.get_nowait())
        assert any(isinstance(e, TurnError) and 'time limit' in e.error for e in delivered)
        assert sum(isinstance(e, TurnEnded) and e.request_id == rid for e in delivered) == 1
        assert not dispatcher.done()
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)


@pytest.mark.asyncio
async def test_actual_supervisor_timeout_is_not_a_successful_gui_exchange(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    class Driver:
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages): raise asyncio.TimeoutError()
    monkeypatch.setattr(supervisor_node, 'get_driver', Driver)
    class Graph:
        async def astream(self, inputs, config):
            # The compiled main graph reduces the None reset into an empty list.
            yield {'supervisor_node': await supervisor_node.run_supervisor({**inputs, 'completed_subtasks': []})}
        def get_state(self, config):
            pytest.fail('Failure must not reach background memory snapshot')
    store = ConversationStore(tmp_path/'chat.sqlite3')
    key = store.create()
    service = AgentService(Graph(), 'session', asyncio.get_running_loop())
    window = LiveChatWindow(store, service, asyncio.Event())
    window.select_sample(key)
    consumer = asyncio.create_task(window.consume())
    dispatcher = asyncio.create_task(service.run())
    try:
        attachment = Attachment('example.py', 'text/plain', b'print(1)')
        window.composer.set_attachments([attachment])
        window.submit_sample('Please explain this code')
        rid = next(iter(window.pending))
        await until(lambda: not window.pending)
        saved = store.messages(key)
        assert len(saved) == 1 and saved[0]['status'] == 'failed'
        assert 'timed out' in saved[0]['detail']
        assert store.completed_exchanges(key) == []
        assert any('timed out' in label.text() for label in window.conversation.findChildren(QLabel))
        retry = next(b for b in window.conversation.findChildren(QPushButton) if b.text() == 'Review & retry')
        retry.click()
        assert window.composer.editor.toPlainText() == 'Please explain this code'
        assert window.composer.attachments == [attachment]
        assert not window.pending  # Review never silently re-executes an action.
        assert len(store.messages(key)) == 1
        window.handle_event(TurnResponse(rid, 'Late response', False))
        assert len(store.messages(key)) == 1
    finally:
        consumer.cancel(); dispatcher.cancel()
        await asyncio.gather(consumer, dispatcher, return_exceptions=True)
        window.close(); window.deleteLater(); app.processEvents(); store.close()


def test_failed_and_interrupted_status_survives_reopen_and_recovery(tmp_path):
    path = tmp_path/'chat.sqlite3'
    store = ConversationStore(path)
    key = store.create()
    store.append(key, 'user', 'Original', request_id='failure')
    store.set_turn_status(key, 'failure', 'failed', 'Offline')
    store.append(key, 'user', 'Interrupted action', request_id='pending')
    store.close()
    reopened = ConversationStore(path)
    try:
        assert reopened.recover_interrupted() == 1
        rows = reopened.messages(key)
        assert rows[0]['detail'] == 'Offline'
        assert rows[1]['status'] == 'interrupted'
        assert reopened.completed_exchanges(key) == []
        assert reopened.recover_interrupted() == 0
        assert reopened.db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally: reopened.close()


def test_structured_error_never_commits_episode(monkeypatch):
    monkeypatch.setattr(memory, 'get_collection', lambda: pytest.fail('Must not initialize Chroma for a failed turn'))
    assert not memory.should_commit({'turn_error': 'Timed out',
        'messages': [HumanMessage(content='Remember this fact'), AIMessage(content='Try again')]})


@pytest.mark.asyncio
@pytest.mark.parametrize('quit_instead', [False, True])
async def test_gui_stop_button_and_quit_acknowledge_cancel_before_unlocking(tmp_path, quit_instead):
    app = QApplication.instance() or QApplication([])
    entered = asyncio.Event()
    class Graph:
        async def astream(self, inputs, config):
            entered.set()
            await asyncio.Event().wait()
            yield
    store = ConversationStore(tmp_path/'chat.sqlite3')
    key = store.create()
    service = AgentService(Graph(), 'session', asyncio.get_running_loop())
    closed = asyncio.Event()
    window = LiveChatWindow(store, service, closed)
    window.select_sample(key)
    consumer = asyncio.create_task(window.consume())
    dispatcher = asyncio.create_task(service.run())
    try:
        window.submit_sample('Please start this request')
        await entered.wait()
        if quit_instead:
            window.request_quit()
        else:
            window.composer.stop.click()
        assert window.pending  # Keep input locked until cancellation is acknowledged.
        await until(lambda: not window.pending)
        rows = store.messages(key)
        assert len(rows) == 1 and rows[0]['status'] == 'interrupted'
        assert 'Already-started' in rows[0]['detail']
        assert store.completed_exchanges(key) == []
        if quit_instead:
            window._finish_quit()
            assert closed.is_set()
        else:
            assert window.composer.editor.isEnabled()
            window.review_retry(rows[0]['request_id'])
            assert not window.pending
            assert window.composer.editor.toPlainText() == 'Please start this request'
    finally:
        consumer.cancel(); dispatcher.cancel()
        await asyncio.gather(consumer, dispatcher, return_exceptions=True)
        window.close(); window.deleteLater(); app.processEvents(); store.close()


@pytest.mark.asyncio
async def test_failed_checkpoint_cleanup_blocks_further_actions_until_restart():
    entered = asyncio.Event()
    calls = []
    class Graph:
        async def astream(self, inputs, config):
            calls.append(inputs['goal'])
            entered.set()
            await asyncio.Event().wait()
            yield
        async def aupdate_state(self, config, values):
            raise RuntimeError('checkpoint unavailable')
    service = AgentService(Graph(), 'session', asyncio.get_running_loop())
    events = service.subscribe()
    dispatcher = asyncio.create_task(service.run())
    try:
        rid = service.submit_turn('waiting', 'gui')
        await entered.wait()
        service.cancel_turn(rid)
        await until(lambda: not service._requests)
        service.submit_turn('yes', 'gui')
        await asyncio.sleep(.02)
        await until(lambda: not service._requests)
        delivered = []
        while not events.empty(): delivered.append(events.get_nowait())
        assert calls == ['waiting']
        assert any(isinstance(e, TurnError) and 'Restart Jarvis' in e.error for e in delivered)
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)


def test_v3_status_migration_preserves_transcript_and_attachment_bytes(tmp_path):
    path = tmp_path/'v3.sqlite3'
    store = ConversationStore(path)
    key = store.create()
    data = Attachment('notes.txt', 'text/plain', b'original attachment')
    store.append(key, 'user', 'Original message', request_id='original', attachments=[data])
    store.complete_turn(key, 'original', 'Original answer')
    store.db.execute('ALTER TABLE messages DROP COLUMN detail')
    store.db.execute('PRAGMA user_version=3')
    store.db.commit(); store.close()
    migrated = ConversationStore(path)
    try:
        rows = migrated.messages(key)
        assert [row['content'] for row in rows] == ['Original message', 'Original answer']
        assert rows[0]['attachments'] == [data]
        assert all(row['detail'] == '' for row in rows)
        assert migrated.db.execute('PRAGMA user_version').fetchone()[0] == 4
        assert migrated.db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally: migrated.close()
