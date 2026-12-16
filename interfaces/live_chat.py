"""Live conversation shell. Request IDs retain the originating conversation."""
import asyncio
import sqlite3
from uuid import uuid4
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox, QLabel, QDialog, QFileDialog
from interfaces.gui_shell import ShellWindow
from core.events import TurnResponse, TurnError, TurnEnded, TurnStarted, TurnPhase
from core.attachments import read_attachment, MAX_FILES


class LiveChatWindow(ShellWindow):
    def __init__(self, store, service, close_event):
        self.voice = None
        self.quitting = False
        self.tray_controller = None
        self.service = service
        self.close_event = close_event
        self.pending = {}
        self.received = set()
        self.unsaved_replies = {}
        self.attachment_drafts = {}
        self.stopping = set()
        self.events = service.subscribe()
        from interfaces.gui_preferences import load_preferences, GuiPreferences
        settings_error = None
        try:
            preferences = load_preferences(store)
        except (OSError, ValueError, sqlite3.Error) as exc:
            preferences, settings_error = GuiPreferences(), str(exc)
        super().__init__(store, preferences=preferences, start_new=True)
        if settings_error:
            QTimer.singleShot(0, lambda: QMessageBox.warning(self, 'GUI settings', settings_error))
        self.quit_timer = QTimer(self)
        self.quit_timer.setInterval(100)
        self.quit_timer.timeout.connect(self._finish_quit)
        self.preview_badge.setText('ONLINE')
        self.composer.send.setText('Send')
        self.composer.send.setToolTip('Send to Jarvis')
        self.composer.editor.setPlaceholderText('Message Jarvis...')
        self.composer.attach.setEnabled(True)
        self.composer.attach.clicked.connect(self.pick_attachments)
        self.composer.saved_files.show()
        self.composer.saved_files.clicked.connect(self.pick_saved_attachments)
        self.composer.stop.clicked.connect(self.stop_pending)
        self.conversation.retry_requested.connect(self.review_retry)
        for widget in self.findChildren(QLabel):
            if widget.text() == 'Messages are saved locally. Live replies come next.':
                widget.setText('Chat · History saved locally · Hold Ctrl+Shift to talk')

    def submit_sample(self, text):
        if self.pending:
            return
        attachments = tuple(self.composer.attachments)
        if not text and attachments:
            text = 'Please examine the attached files.'
        self._submit(text, self.active_key, 'gui', clear_draft=True, attachments=attachments)

    def submit_voice(self, text, key):
        self._submit(text, key, 'user_audio', clear_draft=False)

    def _submit(self, text, key, source, clear_draft, attachments=()):
        if not key or self.close_event.is_set() or (self.quitting and source != "user_audio"):
            return
        if self.voice:
            self.voice.error = ''
            self.voice.interrupt()
        rid = uuid4().hex
        try:
            self.store.append(key, 'user', text, attachments=attachments, request_id=rid)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            self.storage_error(exc)
            return
        try:
            self.service.submit_turn(text, source, session_id='chat_' + key,
                                     attachments=attachments, request_id=rid)
        except Exception as exc:
            try:
                self.store.set_turn_status(key, rid, 'failed', str(exc))
            except (OSError, ValueError, KeyError, sqlite3.Error):
                pass
            QMessageBox.warning(self, 'Could not send', f'Your message was saved, but was not sent.\n{exc}')
            if self.active_key == key:
                self.select_sample(key)
            return
        self.pending[rid] = key
        if clear_draft:
            self.composer.editor.clear()
            self.drafts.pop(key, None)
            self.composer.set_attachments([])
            self.attachment_drafts.pop(key, None)
        if self.active_key == key:
            self.select_sample(key)
        else:
            self.sidebar.refresh(self.store.list_conversations(), self.active_key)
        self.update_controls()
        self.preview_badge.setText('PROCESSING')
        self.scroll_latest()

    def scroll_latest(self):
        self.conversation.request_latest()

    def stop_pending(self):
        if self.voice:
            self.voice.interrupt()
        for rid in list(self.pending):
            if rid not in self.stopping:
                self.stopping.add(rid)
                self.service.cancel_turn(rid)
        self.preview_badge.setText('STOPPING')
        self.update_controls()

    def review_retry(self, request_id):
        if self.pending or self.quitting or not self.active_key:
            return
        try:
            messages = self.store.messages(self.active_key)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            self.storage_error(exc)
            return
        message = next((m for m in messages if m['request_id'] == request_id and m['role'] == 'user'), None)
        if not message or message['status'] not in ('failed', 'interrupted'):
            return
        if self.composer.editor.toPlainText().strip() or self.composer.attachments:
            answer = QMessageBox.question(self, 'Replace draft?',
                'Replace your current draft with this message for review?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.composer.editor.setPlainText(message['content'])
        self.composer.set_attachments(message['attachments'])
        self.composer.editor.setFocus()
        self.update_controls()

    def select_sample(self, key):
        if hasattr(self, 'composer') and self.active_key:
            self.attachment_drafts[self.active_key] = list(self.composer.attachments)
        super().select_sample(key)
        if hasattr(self, 'composer'):
            self.composer.set_attachments(self.attachment_drafts.get(key, []))
        self.update_controls()

    def pick_attachments(self):
        if not self.active_key or self.pending or self.quitting:
            return
        key = self.active_key
        paths, _ = QFileDialog.getOpenFileNames(self, 'Attach files', '',
            'Images and text/code (*.png *.jpg *.jpeg *.webp *.txt *.md *.py *.js *.jsx *.ts *.tsx *.json *.yaml *.yml *.toml *.css *.html *.sql *.sh *.ps1 *.c *.h *.cpp *.java *.rs *.go *.cs *.xml *.csv *.log)')
        if not paths:
            return
        if self.active_key != key or self.pending or self.quitting:
            QMessageBox.information(self, 'Conversation changed', 'Choose files again after the current reply finishes.')
            return
        if len(paths) + len(self.composer.attachments) > MAX_FILES:
            QMessageBox.warning(self, 'Attachments', f'Choose at most {MAX_FILES} files per message.')
            return
        try:
            additions = [read_attachment(path) for path in paths]
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, 'Attachments', str(exc))
            return
        self.composer.set_attachments([*self.composer.attachments, *additions])
        self.update_controls()

    def update_controls(self):
        enabled = self.active_key is not None and not self.quitting
        self.composer.setEnabled(enabled)
        self.composer.editor.setEnabled(enabled and not self.pending)
        self.composer.send.setEnabled(enabled and not self.pending)
        self.composer.attach.setEnabled(enabled and not self.pending)
        self.composer.saved_files.setEnabled(enabled and not self.pending)
        self.composer.mic.setEnabled(enabled and self.voice is not None)
        self.composer.stop.setVisible(bool(self.pending))
        self.composer.stop.setEnabled(bool(set(self.pending) - self.stopping))
        if self.voice:
            self.voice.refresh()

    def pick_saved_attachments(self):
        if not self.active_key or self.pending:
            return
        slots = MAX_FILES - len(self.composer.attachments)
        if slots <= 0:
            QMessageBox.information(self, 'Attachments', f'Remove a draft file first; at most {MAX_FILES} files per reply.')
            return
        key = self.active_key
        try:
            from interfaces.attachment_picker import AttachmentPicker
            picker = AttachmentPicker(self.store, key, slots, self)
            if picker.exec() == QDialog.DialogCode.Accepted:
                # Global voice input can run while a modal picker is open.
                if self.pending or self.active_key != key or self.quitting:
                    QMessageBox.information(self, 'Conversation changed', 'Choose saved files again after the current reply finishes.')
                    return
                self.composer.set_attachments([*self.composer.attachments, *picker.selected_attachments])
                self.update_controls()
                self.composer.editor.setFocus()
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            self.storage_error(exc)

    def delete_conversation(self):
        if self.active_key in self.pending.values() or (self.voice and self.voice.protects(self.active_key)):
            QMessageBox.information(self, 'Reply in progress', 'Wait for this reply before deleting its conversation.')
            return
        key = self.active_key
        super().delete_conversation()
        if key != self.active_key:
            self.attachment_drafts.pop(key, None)

    def handle_event(self, event):
        rid = event.request_id
        key = self.pending.get(rid)
        if key is None:
            return
        if self.voice and isinstance(event, TurnStarted):
            self.voice.phase = 'thinking'
            self.voice.error = ''
            self.voice.interrupt()
        elif self.voice and isinstance(event, TurnPhase):
            self.voice.phase = event.phase
        if isinstance(event, TurnResponse) and rid not in self.received:
            self.received.add(rid)
            if event.is_tool_call:
                try:
                    self.store.set_turn_status(key, rid, 'failed', 'Invalid internal tool call')
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    self.storage_error(exc)
                QMessageBox.warning(self, 'Reply unavailable', 'Jarvis returned an internal tool call instead of a reply.')
            elif event.text:
                if self.voice:
                    self.voice.enqueue(event.text)
                try:
                    self.store.complete_turn(key, rid, event.text)
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    self.unsaved_replies[rid] = (key, event.text)
                    dialog = QMessageBox(self)
                    dialog.setWindowTitle('Reply could not be saved')
                    dialog.setText(f'The reply is retained until you close this window. Copy it from Show Details.\n{exc}')
                    dialog.setDetailedText(event.text)
                    dialog.exec()
                else:
                    if self.active_key == key:
                        self.select_sample(key)
                        self.conversation.animate_last_reply()
                        self.scroll_latest()
                    else:
                        self.sidebar.refresh(self.store.list_conversations(), self.active_key)
            else:
                try:
                    self.store.set_turn_status(key, rid, 'completed')
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    self.storage_error(exc)
        elif isinstance(event, TurnError) and rid not in self.received:
            self.received.add(rid)
            try:
                self.store.set_turn_status(key, rid, 'interrupted' if event.interrupted else 'failed', event.error)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.storage_error(exc)
            if self.voice:
                self.voice.error = event.error
            if self.active_key == key:
                self.select_sample(key)
                self.scroll_latest()
        elif isinstance(event, TurnEnded):
            self.pending.pop(rid, None)
            self.stopping.discard(rid)
            self.received.discard(rid)
            self.preview_badge.setText('FINISHING' if self.quitting else ('PROCESSING' if self.pending else 'ONLINE'))
            self.update_controls()
        if self.voice:
            self.voice.refresh()

    async def consume(self):
        while True:
            self.handle_event(await self.events.get())

    def show_settings(self):
        from startup_registration import StartupRegistration
        from interfaces.gui_settings import GuiSettingsDialog
        GuiSettingsDialog(self, StartupRegistration()).exec()

    def request_quit(self):
        if self.quitting or self.close_event.is_set():
            return
        self.quitting = True
        if self.voice:
            self.voice.begin_quit()
        if self.pending:
            self.stop_pending()
        self.preview_badge.setText('FINISHING')
        self.update_controls()
        self.quit_timer.start()

    def _finish_quit(self):
        if self.pending or (self.voice and (self.voice.sessions or self.voice.input.is_recording)):
            return
        self.quit_timer.stop()
        if self.tray_controller:
            self.tray_controller.allow_close = True
        try:
            self.close()
        finally:
            if self.tray_controller:
                self.tray_controller.allow_close = False
        if not self.close_event.is_set():
            self.quitting = False
            if self.voice:
                self.voice.cancel_quit()
            self.preview_badge.setText('ONLINE')
            self.update_controls()

    def closeEvent(self, event):
        # Without a tray, X uses the same graceful quit path instead of hiding.
        if self.tray_controller and not self.quitting:
            event.ignore()
            self.request_quit()
            return
        if self.pending:
            QMessageBox.information(self, 'Finish before closing',
                'Wait for the current reply before closing.')
            event.ignore()
            return
        if self.unsaved_replies:
            dialog = QMessageBox(self)
            dialog.setWindowTitle('Unsaved replies')
            dialog.setText('Some replies could not be saved. Copy them from Show Details. Close and discard these unsaved copies?')
            dialog.setDetailedText('\n\n'.join(text for _, text in self.unsaved_replies.values()))
            dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
            dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if dialog.exec() != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.close_event.set()
        event.accept()
