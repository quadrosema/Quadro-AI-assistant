import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import asyncio
import sqlite3
from types import SimpleNamespace
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QFont, QTextLayout
from PySide6.QtWidgets import QApplication, QMessageBox, QAbstractSlider, QDialog
from core.attachments import Attachment
from core.conversation_store import ConversationStore
from interfaces.live_chat import LiveChatWindow
from interfaces.gui_preferences import GuiPreferences, load_preferences, save_preferences, hidden_launch
from interfaces.gui_settings import GuiSettingsDialog


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def window_for(store):
    return LiveChatWindow(store, SimpleNamespace(subscribe=lambda: asyncio.Queue()), asyncio.Event())


def settle(app):
    for _ in range(8):
        app.processEvents()
        QTest.qWait(2)


def test_each_launch_is_fresh_and_keeps_old_history(app, tmp_path):
    path = tmp_path / 'launch.sqlite3'
    store = ConversationStore(path)
    old = store.create()
    store.append(old, 'user', 'Keep this original conversation')
    first = window_for(store)
    fresh = first.active_key
    assert fresh != old and store.messages(fresh) == []
    assert first.composer.isEnabled()
    first.select_sample(old)
    first.close()
    store.close()
    store = ConversationStore(path)
    second = window_for(store)
    try:
        assert second.active_key not in (old, fresh)
        assert store.messages(second.active_key) == []
        assert store.messages(old)[0]['content'] == 'Keep this original conversation'
        second.select_sample(old)
        assert second.heading.text() == 'Keep this original conversation'
    finally:
        second.close()
        store.close()


def test_opening_long_chat_lands_at_end_and_user_can_read_history(app, tmp_path):
    store = ConversationStore(tmp_path / 'scroll.sqlite3')
    old = store.create()
    for i in range(35):
        store.append(old, 'assistant', f'Message {i}: مرحبا señor élève\n' + 'A longer line to wrap. ' * 15, status='completed')
    window = window_for(store)
    fresh = window.active_key
    window.show()
    window.resize(980, 780)
    try:
        window.select_sample(old)
        settle(app)
        bar = window.conversation.verticalScrollBar()
        assert bar.maximum() > 0 and bar.value() == bar.maximum()
        window.resize(1200, 950)
        settle(app)
        assert bar.value() == bar.maximum()
        bar.triggerAction(QAbstractSlider.SliderAction.SliderToMinimum)
        window.conversation.append('assistant', 'A later layout update must not pull the reader away.')
        settle(app)
        assert bar.value() == 0
        window.composer.editor.setFocus()
        QTest.keyClick(window.composer.editor, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        settle(app)
        assert bar.value() == bar.maximum()
        window.select_sample(fresh)
        window.select_sample(old)
        settle(app)
        assert bar.value() == bar.maximum()
        assert not window.conversation.typing_timer.isActive()
        assert window.conversation.stack.itemAt(34).widget().bubble_parts[1].text().startswith('Message 34:')
    finally:
        window.close()
        store.close()


class Registration:
    def status(self): return 'disabled'
    def set_enabled(self, checked): pass


def test_settings_save_changes_real_render_and_persists_after_reopen(app, tmp_path):
    path = tmp_path / 'settings.sqlite3'
    store = ConversationStore(path)
    window = window_for(store)
    window.show()
    settle(app)
    old_font = window.composer.editor.fontMetrics().height()
    dialog = GuiSettingsDialog(window, Registration())
    dialog.text_size.setCurrentText('Large')
    dialog.reply_speed.setCurrentText('Off')
    dialog.launch_in_tray.setChecked(True)
    dialog.save_button.click()
    settle(app)
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert window.composer.editor.fontMetrics().height() > old_font
    assert window.preferences == GuiPreferences('Large', 'Off', True)
    from interfaces.attachment_picker import AttachmentPicker
    picker = AttachmentPicker(store, window.active_key, parent=window)
    assert 'font-size: 22px' in picker.styleSheet()
    picker.close()
    window.conversation.append('assistant', 'Instant reply')
    window.conversation.animate_last_reply()
    assert not window.conversation.typing_timer.isActive()
    window.close()
    store.close()
    store = ConversationStore(path)
    reopened = window_for(store)
    try:
        assert reopened.preferences == GuiPreferences('Large', 'Off', True)
        assert hidden_launch(False, reopened.preferences)
        assert not hidden_launch(False, reopened.preferences, activation_requested=True)
    finally:
        reopened.close()
        store.close()


def test_cancel_and_failed_save_keep_previous_settings(app, tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / 'failure.sqlite3')
    before = GuiPreferences('Small', 'Slow', False)
    save_preferences(store, before)
    window = window_for(store)
    dialog = GuiSettingsDialog(window, Registration())
    dialog.text_size.setCurrentText('Large')
    dialog.reject()
    assert load_preferences(store) == before and window.preferences == before
    dialog = GuiSettingsDialog(window, Registration())
    dialog.reply_speed.setCurrentText('Fast')
    store.db.execute("CREATE TRIGGER fail_settings BEFORE UPDATE ON preferences BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
    notices = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: notices.append(args))
    try:
        dialog.save()
        assert notices and dialog.result() != QDialog.DialogCode.Accepted
        assert load_preferences(store) == before and window.preferences == before
    finally:
        dialog.close()
        window.close()
        store.close()


def test_invalid_settings_warn_and_do_not_rewrite_without_save(app, tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / 'invalid.sqlite3')
    store.set_preference('gui_settings_v1', '{broken')
    notices = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: notices.append(args))
    window = window_for(store)
    try:
        settle(app)
        assert window.preferences == GuiPreferences() and notices
        assert store.preference('gui_settings_v1') == '{broken'
        assert hidden_launch(True, GuiPreferences())
        assert not hidden_launch(False, GuiPreferences())
        with pytest.raises(ValueError):
            save_preferences(store, GuiPreferences(reply_speed='unknown'))
    finally:
        window.close()
        store.close()


def test_keyboard_navigation_multilingual_reply_reveal_and_new_chat(app, tmp_path):
    store = ConversationStore(tmp_path / 'keys.sqlite3')
    window = window_for(store)
    window.show()
    window.activateWindow()
    settle(app)
    try:
        editor = window.composer.editor
        editor.setFocus()
        QTest.keyClick(editor, Qt.Key.Key_Tab)
        assert not editor.hasFocus()
        QTest.keyClick(window.focusWidget(), Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
        assert editor.hasFocus()
        QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        assert editor.toPlainText() == '\n'
        old = window.active_key
        QTest.keyClick(editor, Qt.Key.Key_N, Qt.KeyboardModifier.ControlModifier)
        assert window.active_key != old and editor.hasFocus()
        text = 'مرحبا بالعالم. Señor, élève! a\u0301 👩\u200d💻 <script>'
        window.conversation.append('assistant', text)
        window.conversation.animate_last_reply()
        body = window.conversation.typing_body
        body.setFocus()
        QTest.keyClick(body, Qt.Key.Key_Space)
        assert body.text() == text and not window.conversation.typing_timer.isActive()
        row = window.conversation.stack.itemAt(0).widget()
        copy = next(b for b in row.findChildren(type(window.composer.send)) if b.text() == 'Copy')
        copy.click()
        assert app.clipboard().text() == text
    finally:
        window.close()
        store.close()


@pytest.mark.parametrize('size,width', [('Normal', 760), ('Large', 860)])
def test_narrow_resize_keeps_composer_and_long_file_names_accessible(app, tmp_path, size, width):
    store = ConversationStore(tmp_path / f'resize-{size}.sqlite3')
    save_preferences(store, GuiPreferences(text_size=size))
    window = window_for(store)
    window.show()
    window.resize(width, 700)
    names = [('very-long-file-name-' * 8) + str(i) + '.py' for i in range(3)]
    window.composer.set_attachments([Attachment(name, 'text/plain', b'print(1)') for name in names])
    settle(app)
    try:
        assert window.width() == width
        assert window.composer.isVisible()
        assert window.composer.send.isVisible()
        assert window.composer.rect().contains(window.composer.send.geometry())
        assert window.composer.attachment_scroll.horizontalScrollBar().maximum() > 0
        assert all(window.rect().contains(grip.geometry()) for grip in window.grips.grips)
    finally:
        window.close()
        store.close()


def test_startup_failure_is_visible_and_does_not_save_gui_changes(app, tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / 'startup-failure.sqlite3')
    window = window_for(store)
    class Broken(Registration):
        def set_enabled(self, checked): raise OSError('Unavailable registry')
    dialog = GuiSettingsDialog(window, Broken())
    notices = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: notices.append(args))
    try:
        dialog.startup.setChecked(True)
        assert not dialog.startup.isChecked() and notices
        assert store.preference('gui_settings_v1') is None
    finally:
        dialog.close()
        window.close()
        store.close()


def test_multilingual_glyphs_are_rendered_and_latin_remains_pixelated(app):
    from interfaces.gui_theme import load_theme
    theme = load_theme()
    layout = QTextLayout('Jarvis مرحبا بالعالم ▪ 👩', QFont(theme['fonts']['body'], 19))
    layout.beginLayout()
    line = layout.createLine()
    line.setLineWidth(1000)
    layout.endLayout()
    runs = layout.glyphRuns()
    assert runs and all(index != 0 for run in runs for index in run.glyphIndexes())
    assert any(run.rawFont().familyName() == 'Pixelify Sans' for run in runs)
    assert any(run.rawFont().familyName() != 'Pixelify Sans' for run in runs)
