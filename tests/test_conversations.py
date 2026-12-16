import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import sqlite3
import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QInputDialog
from core.conversation_store import ConversationStore
from interfaces.gui_shell import ShellWindow


def test_persist_isolate_rename_delete(tmp_path):
    path = tmp_path / 'chats.sqlite3'
    store = ConversationStore(path)
    a, b = store.create(), store.create()
    store.append(a, 'user', 'First chat: مرحبا <code>')
    store.append(a, 'assistant', 'Answer A', status='completed')
    store.append(b, 'user', 'Second chat')
    store.rename(a, 'My own title')
    store.set_active(a)
    store.close()
    store = ConversationStore(path)
    assert store.active() == a
    assert store.get(a)['title'] == 'My own title'
    assert [m['content'] for m in store.messages(a)] == ['First chat: مرحبا <code>', 'Answer A']
    assert [m['content'] for m in store.messages(b)] == ['Second chat']
    store.delete(a)
    assert store.db.execute('SELECT COUNT(*) FROM messages WHERE conversation_id=?', (a,)).fetchone()[0] == 0
    assert store.active() == b
    with pytest.raises(KeyError):
        store.append(a, 'user', 'Must not resurrect a deleted chat')
    store.close()


def test_titles_and_atomic_failure(tmp_path):
    store = ConversationStore(tmp_path / 'chats.sqlite3')
    try:
        a = store.create()
        store.rename(a, 'Chosen before first message')
        store.append(a, 'user', 'Auto title must not replace this')
        assert store.get(a)['title'] == 'Chosen before first message'
        with pytest.raises(ValueError):
            store.rename(a, '  ')
        with pytest.raises(ValueError):
            store.append(a, 'user', ' ')
        before = store.get(a)
        store.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON conversations BEGIN SELECT RAISE(ABORT, 'test write failure'); END")
        with pytest.raises(sqlite3.IntegrityError):
            store.append(a, 'user', 'Must roll back')
        assert len(store.messages(a)) == 1
        assert store.get(a) == before
    finally:
        store.close()


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_ui_restart_delete_cancel_and_failure(app, tmp_path, monkeypatch):
    path = tmp_path / 'chats.sqlite3'
    store = ConversationStore(path)
    window = ShellWindow(store)
    window.show()
    app.processEvents()
    try:
        assert window.active_key is None
        assert not window.composer.isEnabled()
        window.new_sample()
        a = window.active_key
        window.composer.editor.setPlainText('Message A')
        window.composer.submit()
        assert store.get(a)['title'] == 'Message A'
        window.composer.editor.setPlainText('Unsent A draft')
        window.new_sample()
        b = window.active_key
        window.composer.editor.setPlainText('Message B')
        window.composer.submit()
        window.select_sample(a)
        assert window.composer.editor.toPlainText() == 'Unsent A draft'
        monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **k: ('Renamed A', True))
        window.rename_conversation()
        assert store.get(a)['title'] == 'Renamed A'
        errors = []
        monkeypatch.setattr(window, 'storage_error', errors.append)
        original = store.append
        def fail(*args, **kwargs):
            raise sqlite3.OperationalError('disk write failed')
        monkeypatch.setattr(store, 'append', fail)
        window.composer.submit()
        assert errors
        assert window.composer.editor.toPlainText() == 'Unsent A draft'
        monkeypatch.setattr(store, 'append', original)
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: QMessageBox.StandardButton.No)
        window.delete_conversation()
        assert store.get(a)
        window.close()
        store.close()
        store = ConversationStore(path)
        window = ShellWindow(store)
        assert window.active_key == a
        assert window.heading.text() == 'Renamed A'
        assert len(store.messages(a)) == 1
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: QMessageBox.StandardButton.Yes)
        window.delete_conversation()
        assert window.active_key == b
        assert len(store.messages(b)) == 1
        window.delete_conversation()
        assert window.active_key is None
        assert store.list_conversations() == []
        assert not window.composer.isEnabled()
    finally:
        window.close()
        store.close()
