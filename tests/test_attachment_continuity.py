import asyncio
import io
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from types import SimpleNamespace
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QDialog
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver
from core.attachments import Attachment, model_parts, MAX_TEXT_CONTEXT, MAX_FILES
from core.attachment_context import providers, MAX_CATALOG_ITEMS
from core.conversation_store import ConversationStore
from core.agent_service import AgentService, TurnRequest
from core.events import TurnError, TurnResponse, TurnEnded
from core.nodes import supervisor_node
from core.state import JarvisState
from interfaces.attachment_picker import AttachmentPicker
from interfaces.live_chat import LiveChatWindow


def image(name='image.png', color='blue'):
    output = io.BytesIO()
    Image.new('RGB', (32, 24), color).save(output, 'PNG')
    return Attachment(name, 'image/png', output.getvalue())


def upload(store, key, attachment, rid='uploaded'):
    store.append(key, 'user', 'Uploaded for this chat.', attachments=(attachment,), request_id=rid)
    store.complete_turn(key, rid, 'Attachment received.')
    return store.attachment_catalog(key)[0]['id']


def test_stored_versions_restart_scope_and_future_cutoff(tmp_path):
    path = tmp_path / 'files.sqlite3'
    store = ConversationStore(path)
    first, other = store.create(), store.create()
    old = Attachment('same.py', 'text/plain', b'MARKER = "OLD"')
    new = Attachment('same.py', 'text/plain', b'MARKER = "NEW"')
    old_id = upload(store, first, old)
    store.append(first, 'user', 'Read the old file', request_id='followup')
    new_id = upload(store, first, new, 'new')
    foreign_id = upload(store, other, image(), 'other')
    store.close()
    store = ConversationStore(path)
    try:
        assert [r['id'] for r in store.attachment_catalog(first, 'followup')] == [old_id]
        assert 'data' not in store.attachment_catalog(first)[0]
        assert store.load_attachments(first, [new_id, old_id]) == (new, old)
        for ids in ([foreign_id], [new_id, foreign_id], [new_id]):
            with pytest.raises(KeyError):
                store.load_attachments(first, ids, 'followup')
        with pytest.raises(KeyError):
            store.attachment_catalog(first, 'other')
        store.delete(first)
        with pytest.raises(KeyError):
            store.load_attachments(first, [old_id])
        assert store.load_attachments(other, [foreign_id])[0].name == 'image.png'
    finally:
        store.close()


def test_catalog_is_bounded_but_keeps_old_named_file(tmp_path):
    store = ConversationStore(tmp_path / 'catalog.sqlite3')
    key = store.create()
    wanted = upload(store, key, Attachment('old_target.py', 'text/plain', b'OLD'))
    for i in range(MAX_CATALOG_ITEMS + 2):
        upload(store, key, Attachment(f'{i}.txt', 'text/plain', b'New'), f'r{i}')
    store.append(key, 'user', 'Read old_target.py', request_id='query')
    catalog, load = providers(store)
    try:
        result = asyncio.run(catalog('chat_' + key, 'query', 'Read old_target.py'))
        assert len(result['files']) == MAX_CATALOG_ITEMS
        assert result['files'][0]['id'] == wanted
        assert result['omitted'] == 3
        assert asyncio.run(load('chat_' + key, 'query', [wanted]))[0].data == b'OLD'
    finally:
        store.close()


def test_shared_text_budget_and_invalid_snapshot_rejected():
    files = tuple(Attachment(f'{i}.txt', 'text/plain', ('x' * 30000 + 'TAIL_SECRET').encode()) for i in range(MAX_FILES))
    parts = model_parts(files)
    assert all('TAIL_SECRET' not in p['text'] and 'truncated' in p['text'] for p in parts)
    excerpts = [p['text'].split('<<<BEGIN_FILE\n', 1)[1].split('\n[File excerpt truncated', 1)[0] for p in parts]
    assert sum(len(excerpt) for excerpt in excerpts) <= MAX_TEXT_CONTEXT
    with pytest.raises(ValueError):
        model_parts(files + files[:1])
    for bad in (Attachment('bad.png', 'image/png', b'wrong'),
                Attachment('bad.txt', 'text/plain', b'\xff'),
                Attachment('bad.pdf', 'application/pdf', b'%PDF')):
        with pytest.raises(ValueError):
            model_parts((bad,))


def test_corrupted_persisted_snapshot_fails_before_provider_access(tmp_path):
    store = ConversationStore(tmp_path / 'corrupt.sqlite3')
    key = store.create()
    id = upload(store, key, image())
    with store.db:
        store.db.execute('UPDATE attachments SET data=? WHERE id=?', (b'corrupt', id))
    try:
        with pytest.raises(ValueError, match='invalid'):
            store.load_attachments(key, [id])
    finally:
        store.close()


def test_actual_supervisor_service_checkpoint_reads_once_and_does_not_duplicate_user(tmp_path, monkeypatch):
    async def scenario():
        store = ConversationStore(tmp_path / 'pipeline.sqlite3')
        key = store.create()
        attachment = Attachment('report.py', 'text/plain', b'ACCESS_LABEL = "Larch-582"')
        id = upload(store, key, attachment)
        store.append(key, 'user', 'What is the price label in report.py?', request_id='follow')
        class Driver:
            seen = []
            def bind(self, **kwargs): return self
            async def ainvoke(self, messages):
                self.seen.append(messages)
                if isinstance(messages[-1].content, str):
                    assert id in messages[-1].content
                    assert 'Larch-582' not in messages[-1].content
                    return AIMessage(content='{"next":"READ_ATTACHMENTS","attachment_ids":["' + id + '"]}')
                assert 'Larch-582' in str(messages[-1].content)
                assert '(saved snapshot ' + id[:8] in str(messages[-1].content)
                return AIMessage(content='{"next":"FINISH","synthesis":"Larch-582, sir."}')
        driver = Driver()
        monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
        builder = StateGraph(JarvisState)
        builder.add_node('supervisor_node', supervisor_node.run_supervisor)
        builder.add_edge(START, 'supervisor_node')
        builder.add_edge('supervisor_node', END)
        compiled = builder.compile(checkpointer=MemorySaver())
        class Graph:
            def astream(self, *args, **kwargs): return compiled.astream(*args, **kwargs)
            def get_state(self, config): return SimpleNamespace(values={})  # No background Chroma side effect.
        service = AgentService(Graph(), 'cli', asyncio.get_running_loop())
        service.attachment_catalog_provider, service.attachment_loader = providers(store)
        queue = service.subscribe()
        try:
            await service._process_turn(TurnRequest('follow', 'What is the price label in report.py?', 'gui', 'chat_' + key))
            delivered = []
            while not queue.empty(): delivered.append(queue.get_nowait())
            replies = [e for e in delivered if isinstance(e, TurnResponse)]
            assert len(replies) == 1 and replies[0].text == 'Larch-582, sir.'
            assert not any(isinstance(e, TurnError) for e in delivered)
            assert len(driver.seen) == 2
            state = compiled.get_state({'configurable': {'thread_id': 'chat_' + key}}).values
            assert len([m for m in state['messages'] if isinstance(m, HumanMessage)]) == 1
            assert state['attachment_accessed'] and not state['requested_attachment_ids']
        finally:
            store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['wrong_id', 'repeat', 'loader_failure', 'too_many'])
def test_invalid_saved_read_fails_without_success_or_action(tmp_path, failure):
    async def scenario():
        store = ConversationStore(tmp_path / f'{failure}.sqlite3')
        key = store.create()
        id = upload(store, key, image())
        store.append(key, 'user', 'Read image', request_id='follow')
        class Graph:
            calls = 0
            async def astream(self, inputs, config):
                self.calls += 1
                ids = ['not-in-catalog'] if failure == 'wrong_id' else [id] * 4 if failure == 'too_many' else [id]
                yield {'supervisor_node': {'next_agent': 'FINISH', 'requested_attachment_ids': ids}}
            def get_state(self, config): return SimpleNamespace(values={})
        graph = Graph()
        service = AgentService(graph, 'cli', asyncio.get_running_loop())
        service.attachment_catalog_provider, service.attachment_loader = providers(store)
        if failure == 'loader_failure':
            async def failed(*args): raise OSError('injected loading failure')
            service.attachment_loader = failed
        queue = service.subscribe()
        try:
            await service._process_turn(TurnRequest('follow', 'Read image', 'gui', 'chat_' + key))
            delivered = []
            while not queue.empty(): delivered.append(queue.get_nowait())
            assert len([e for e in delivered if isinstance(e, TurnError)]) == 1
            assert not any(isinstance(e, TurnResponse) for e in delivered)
            assert graph.calls <= 2
        finally:
            store.close()
    asyncio.run(scenario())


def test_unrelated_request_does_not_load_any_historical_bytes(tmp_path):
    async def scenario():
        store = ConversationStore(tmp_path / 'unrelated.sqlite3')
        key = store.create()
        upload(store, key, image())
        store.append(key, 'user', 'Hello', request_id='hello')
        class Graph:
            async def astream(self, inputs, config):
                assert inputs['attachment_catalog']['files']
                assert inputs['turn_attachments'] == []
                yield {'supervisor_node': {'messages': [AIMessage(content='Hello, sir.')]}}
            def get_state(self, config): return SimpleNamespace(values={})
        service = AgentService(Graph(), 'cli', asyncio.get_running_loop())
        service.attachment_catalog_provider, _ = providers(store)
        async def forbidden(*args): raise AssertionError('Unexpected file load')
        service.attachment_loader = forbidden
        queue = service.subscribe()
        try:
            await service._process_turn(TurnRequest('hello', 'Hello', 'gui', 'chat_' + key))
            assert any(isinstance(queue.get_nowait(), TurnResponse) for _ in range(queue.qsize()))
        finally:
            store.close()
    asyncio.run(scenario())


def test_stop_during_file_loading_has_no_late_reply(tmp_path):
    async def scenario():
        store = ConversationStore(tmp_path / 'cancel.sqlite3')
        key = store.create()
        id = upload(store, key, image())
        store.append(key, 'user', 'Read image', request_id='follow')
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        class Graph:
            async def astream(self, inputs, config):
                yield {'supervisor_node': {'next_agent': 'FINISH', 'requested_attachment_ids': [id]}}
            def get_state(self, config): return SimpleNamespace(values={})
        service = AgentService(Graph(), 'cli', asyncio.get_running_loop())
        service.attachment_catalog_provider, _ = providers(store)
        async def blocked(*args):
            entered.set()
            try: await asyncio.Event().wait()
            finally: cancelled.set()
        service.attachment_loader = blocked
        queue = service.subscribe()
        dispatcher = asyncio.create_task(service.run())
        try:
            service.submit_turn('Read image', 'gui', session_id='chat_' + key, request_id='follow')
            await asyncio.wait_for(entered.wait(), 2)
            service.cancel_turn('follow')
            await asyncio.wait_for(cancelled.wait(), 2)
            for _ in range(100):
                if not service._requests: break
                await asyncio.sleep(.005)
            delivered = []
            while not queue.empty(): delivered.append(queue.get_nowait())
            assert any(isinstance(e, TurnError) and e.interrupted for e in delivered)
            assert sum(isinstance(e, TurnEnded) for e in delivered) == 1
            assert not any(isinstance(e, TurnResponse) for e in delivered)
        finally:
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)
            store.close()
    asyncio.run(scenario())


def test_picker_selects_exact_version_after_restart_and_filters(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / 'picker.sqlite3'
    store = ConversationStore(path)
    key, other = store.create(), store.create()
    old = Attachment('same.py', 'text/plain', b'OLD')
    new = Attachment('same.py', 'text/plain', b'NEW')
    upload(store, key, old)
    upload(store, key, new, 'new')
    upload(store, other, image('foreign.png'), 'foreign')
    store.close()
    store = ConversationStore(path)
    dialog = AttachmentPicker(store, key, slots=1)
    try:
        assert dialog.files.count() == 2
        dialog.files.item(1).setSelected(True)
        assert dialog.use.isEnabled()
        dialog.choose()
        assert dialog.selected_attachments[0].data == old.data
        assert dialog.selected_attachments[0].name.startswith('same.py (saved snapshot ')
        empty = AttachmentPicker(store, other)
        empty.search.setText('same.py')
        assert empty.files.item(0).isHidden()
        empty.close()
    finally:
        dialog.close()
        store.close()


@pytest.mark.parametrize('ids,accessed', [([], False), (['other'], False), (['file'], True), (['file', 'file'], False)])
def test_supervisor_rejects_invalid_native_read_decisions(monkeypatch, ids, accessed):
    import json
    class Driver:
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            return AIMessage(content=json.dumps({'next': 'READ_ATTACHMENTS', 'attachment_ids': ids}))
    monkeypatch.setattr(supervisor_node, 'get_driver', Driver)
    result = asyncio.run(supervisor_node.run_supervisor(dict(goal='Read the file',
        attachment_catalog={'files': [{'id': 'file'}]}, attachment_slots=3,
        attachment_accessed=accessed, completed_subtasks=[])))
    assert result.get('turn_error') and not result.get('requested_attachment_ids')


def test_live_picker_keeps_exact_version_in_draft_and_uploaded_snapshot(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = ConversationStore(tmp_path / 'live-picker.sqlite3')
    key, other = store.create(), store.create()
    old = Attachment('same.py', 'text/plain', b'OLD')
    old_id = upload(store, key, old)
    upload(store, key, Attachment('same.py', 'text/plain', b'NEW'), 'new')
    class Service:
        sent = []
        def subscribe(self): return asyncio.Queue()
        def submit_turn(self, text, source, **kwargs): self.sent.append(kwargs)
    service = Service()
    window = LiveChatWindow(store, service, asyncio.Event())
    window.select_sample(key)
    def choose_old(self):
        self.files.item(1).setSelected(True)
        self.choose()
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(AttachmentPicker, 'exec', choose_old)
    try:
        window.composer.saved_files.click()
        assert window.composer.attachments[0].data == b'OLD'
        assert old_id[:8] in window.composer.attachments[0].name
        window.select_sample(other)
        assert not window.composer.attachments
        window.select_sample(key)
        assert window.composer.attachments[0].data == b'OLD'
        window.submit_sample('Read the selected older version')
        assert service.sent[0]['attachments'][0].data == b'OLD'
        assert service.sent[0]['session_id'] == 'chat_' + key
        assert store.messages(key)[-1]['attachments'][0].data == b'OLD'
        assert old_id[:8] in store.messages(key)[-1]['attachments'][0].name
    finally:
        window.pending.clear()
        window.close()
        store.close()


def test_saved_read_is_never_replayed_after_specialist_action(tmp_path):
    async def scenario():
        store = ConversationStore(tmp_path / 'no-replay.sqlite3')
        key = store.create()
        id = upload(store, key, image())
        store.append(key, 'user', 'Read file after action', request_id='follow')
        class Graph:
            calls = 0
            async def astream(self, inputs, config):
                self.calls += 1
                yield {'os_agent': {'completed_subtasks': [{'agent': 'os_agent', 'summary': 'Action completed'}]}}
                yield {'supervisor_node': {'next_agent': 'FINISH', 'requested_attachment_ids': [id]}}
            def get_state(self, config): return SimpleNamespace(values={})
        graph = Graph()
        service = AgentService(graph, 'cli', asyncio.get_running_loop())
        service.attachment_catalog_provider, service.attachment_loader = providers(store)
        queue = service.subscribe()
        try:
            await service._process_turn(TurnRequest('follow', 'Read file after action', 'gui', 'chat_' + key))
            events = []
            while not queue.empty(): events.append(queue.get_nowait())
            assert graph.calls == 1
            assert any(isinstance(e, TurnError) for e in events)
            assert not any(isinstance(e, TurnResponse) for e in events)
        finally:
            store.close()
    asyncio.run(scenario())
