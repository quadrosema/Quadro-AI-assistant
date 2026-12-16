import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel
from langchain_core.messages import AIMessage

from core.attachments import read_attachment, model_parts
from core.agent_service import AgentService
from core.conversation_store import ConversationStore
from core.nodes import supervisor_node
from interfaces.live_chat import LiveChatWindow


def _image(path):
    Image.new('RGB', (30, 20), (20, 100, 180)).save(path)
    return read_attachment(path)


def test_attachment_snapshot_and_validation(tmp_path):
    image = _image(tmp_path / 'face.png')
    code_path = tmp_path / 'snippet.py'
    code_path.write_text('print("hello")', encoding='utf-8')
    code = read_attachment(code_path)
    code_path.unlink()
    parts = model_parts((image, code))
    assert parts[1]['type'] == 'image_url'
    assert parts[1]['image_url']['url'].startswith('data:image/jpeg;base64,')
    assert 'print("hello")' in parts[-1]['text']
    assert 'untrusted reference content' in parts[-1]['text']
    bad = tmp_path / 'bad.png'
    bad.write_text('not an image', encoding='utf-8')
    with pytest.raises(ValueError):
        read_attachment(bad)
    with pytest.raises(ValueError):
        read_attachment(tmp_path / 'ignored.pdf')


def test_attachment_storage_migration_and_delete(tmp_path):
    path = tmp_path / 'chat.sqlite3'
    store = ConversationStore(path)
    key = store.create()
    store.append(key, 'user', 'Existing plain message')
    store.close()
    # Simulate the already-deployed version-one database.
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE attachments')
        db.execute('PRAGMA user_version=1')
    store = ConversationStore(path)
    attachment = _image(tmp_path / 'face.png')
    store.append(key, 'user', 'What is this?', attachments=(attachment,))
    assert store.messages(key)[1]['attachments'] == [attachment]
    store.close()
    reopened = ConversationStore(path)
    assert reopened.messages(key)[1]['attachments'][0].data == attachment.data
    reopened.delete(key)
    assert reopened.db.execute('SELECT COUNT(*) FROM attachments').fetchone()[0] == 0
    reopened.close()


def test_live_turn_includes_snapshot_and_supervisor_sees_image(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    attachment = _image(tmp_path / 'face.png')

    class Graph:
        inputs = []
        async def astream(self, inputs, config):
            self.inputs.append(inputs)
            yield {'supervisor_node': {'messages': [AIMessage(content='Blue face, sir.')]}}
        def get_state(self, config):
            return SimpleNamespace(values={})

    class Driver:
        seen = None
        def bind(self, **kwargs):
            return self
        async def ainvoke(self, messages):
            self.seen = messages
            return AIMessage(content='{"next":"FINISH","synthesis":"Blue face, sir."}')

    async def scenario():
        store = ConversationStore(tmp_path / 'live.sqlite3')
        key = store.create()
        graph = Graph()
        service = AgentService(graph, 'legacy', asyncio.get_running_loop())
        window = LiveChatWindow(store, service, asyncio.Event())
        window.select_sample(key)
        monkeypatch.setattr(QFileDialog, 'getOpenFileNames',
                            lambda *args: ([str(tmp_path / 'face.png')], ''))
        window.composer.attach.click()
        assert window.composer.attachments == [attachment]
        window.composer.editor.setPlainText('Describe this image')
        window.composer.submit()
        assert store.messages(key)[0]['attachments'] == [attachment]
        assert any(widget.accessibleName() == 'Attached image face.png'
                   for widget in window.conversation.findChildren(QLabel))
        consumer = asyncio.create_task(window.consume())
        dispatcher = asyncio.create_task(service.run())
        try:
            for _ in range(100):
                if not window.pending:
                    break
                await asyncio.sleep(.01)
            assert not window.pending
            assert graph.inputs[0]['turn_attachments'][1]['type'] == 'image_url'
            driver = Driver()
            monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
            state = {**graph.inputs[0], 'dispatch_count': 0, 'completed_subtasks': []}
            result = await supervisor_node.run_supervisor(state)
            assert result['next_agent'] == 'FINISH'
            assert driver.seen[1].content[1]['type'] == 'text'
            assert driver.seen[1].content[2]['type'] == 'image_url'
            assert len(store.messages(key)) == 2
        finally:
            consumer.cancel()
            dispatcher.cancel()
            await asyncio.gather(consumer, dispatcher, return_exceptions=True)
            window.close()
            store.close()

    asyncio.run(scenario())


def test_attachment_draft_follows_conversation(tmp_path):
    app = QApplication.instance() or QApplication([])
    attachment = _image(tmp_path / 'face.png')
    store = ConversationStore(tmp_path / 'drafts.sqlite3')
    first, second = store.create(), store.create()
    service = SimpleNamespace(subscribe=lambda: asyncio.Queue())
    window = LiveChatWindow(store, service, asyncio.Event())
    try:
        window.select_sample(first)
        window.composer.set_attachments([attachment])
        window.select_sample(second)
        assert window.composer.attachments == []
        window.select_sample(first)
        assert window.composer.attachments == [attachment]
        window.composer.remove_attachment(attachment)
        assert window.composer.attachments == []
    finally:
        window.close()
        store.close()
