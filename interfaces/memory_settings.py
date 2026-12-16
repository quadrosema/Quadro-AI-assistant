"""Reviewable shared-memory changes; never edits conversation transcripts."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QLineEdit, QPlainTextEdit, QPushButton,
    QComboBox, QMessageBox)
from core.shared_memory import SharedMemory
from interfaces.gui_theme import dialog_theme, stylesheet


class MemoryDialog(QDialog):
    def __init__(self, parent=None, memory=None):
        super().__init__(parent)
        self.memory = memory or SharedMemory()
        self.current = None
        self.original = None
        self.setWindowTitle('Shared memory')
        self.resize(880, 620)
        theme = dialog_theme(parent)
        self.setStyleSheet(stylesheet(theme) + f"""
            QPlainTextEdit {{ background: {theme['colors']['sidebar']}; border: 1px solid {theme['colors']['border']}; }}
            QComboBox {{ background: {theme['colors']['sidebar']}; border: 1px solid {theme['colors']['border']}; padding: 8px; }}
            QComboBox QAbstractItemView {{ background: {theme['colors']['sidebar']}; color: {theme['colors']['text']}; }}
        """)
        layout = QVBoxLayout(self)
        intro = QLabel('Saved facts apply across chats. Chat history stays local to each conversation.\n'
            'Forget removes current knowledge from retrieval; recovery copies remain on this device.\n'
            'Old transcripts can still be recalled as history. Duplicate statements in legacy notes need separate review.')
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(intro)
        row = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItems(['Saved facts', 'Vault notes', 'Forgotten items'])
        self.mode.setAccessibleName('Memory category')
        self.search = QLineEdit()
        self.search.setPlaceholderText('Search names and values...')
        self.search.setAccessibleName('Search shared memory')
        self.search.setObjectName('Search')
        row.addWidget(self.mode)
        row.addWidget(self.search, 1)
        layout.addLayout(row)
        body = QHBoxLayout()
        self.items = QListWidget()
        self.items.setAccessibleName('Shared memory entries')
        body.addWidget(self.items, 1)
        editor = QVBoxLayout()
        self.source = QLabel('Select an item, or add a saved fact.')
        self.source.setTextFormat(Qt.TextFormat.PlainText)
        self.source.setWordWrap(True)
        self.name = QLineEdit()
        self.name.setPlaceholderText('Fact name (for example: Preferred language)')
        self.name.setAccessibleName('Saved fact name')
        self.name.setMaxLength(80)
        self.value = QPlainTextEdit()
        self.value.setAccessibleName('Shared memory value')
        editor.addWidget(self.source)
        editor.addWidget(self.name)
        editor.addWidget(self.value, 1)
        buttons = QHBoxLayout()
        self.save = QPushButton('Save changes')
        self.save.setObjectName('Primary')
        self.forget = QPushButton('Forget')
        self.restore = QPushButton('Restore')
        for button in (self.save, self.forget, self.restore):
            buttons.addWidget(button)
        editor.addLayout(buttons)
        body.addLayout(editor, 2)
        layout.addLayout(body, 1)
        footer = QHBoxLayout()
        self.new = QPushButton('+ Add fact')
        self.reload = QPushButton('Reload')
        close = QPushButton('Done')
        footer.addWidget(self.new)
        footer.addWidget(self.reload)
        footer.addStretch()
        footer.addWidget(close)
        layout.addLayout(footer)
        self.notice = QLabel('Changes are saved only when you click Save, Forget, or Restore.')
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        self.mode.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.filter_items)
        self.items.currentItemChanged.connect(self.select_item)
        self.save.clicked.connect(self.save_current)
        self.forget.clicked.connect(self.forget_current)
        self.restore.clicked.connect(self.restore_current)
        self.new.clicked.connect(self.add_fact)
        self.reload.clicked.connect(self.refresh)
        close.clicked.connect(self.accept)
        self.name.textChanged.connect(self.mark_dirty)
        self.value.textChanged.connect(self.mark_dirty)
        self.dirty = False
        self.loaded_mode = 0
        self.refresh()

    def mark_dirty(self):
        self.dirty = True

    def discard_draft(self):
        if not self.dirty:
            return True
        return QMessageBox.question(self, 'Unsaved memory edit', 'Discard the unsaved edit?',
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Discard

    def filter_items(self, text):
        text = text.casefold()
        for i in range(self.items.count()):
            item = self.items.item(i)
            row = item.data(Qt.ItemDataRole.UserRole)
            item.setHidden(text not in (item.text() + ' ' + row.get('value', '')).casefold())

    def refresh(self, *_):
        if not self.discard_draft():
            self.mode.blockSignals(True)
            self.mode.setCurrentIndex(self.loaded_mode)
            self.mode.blockSignals(False)
            return
        self.dirty = False
        self.items.blockSignals(True)
        self.items.clear()
        try:
            mode = self.mode.currentIndex()
            self.loaded_mode = mode
            facts = [dict(kind='fact', **row) for row in self.memory.facts(True)]
            notes = [dict(kind='note', **row) for row in self.memory.note_entries()]
            rows = ([r for r in facts if not r['forgotten']] if mode == 0 else
                    [r for r in notes if not r['forgotten']] if mode == 1 else
                    [r for r in facts + notes if r['forgotten']])
            for row in rows:
                item = QListWidgetItem(row.get('label', row.get('path', '')))
                item.setData(Qt.ItemDataRole.UserRole, row)
                self.items.addItem(item)
        except (OSError, ValueError, KeyError) as exc:
            self.error(exc)
        finally:
            self.items.blockSignals(False)
        self.select_item(None)
        self.filter_items(self.search.text())
        self.new.setEnabled(self.mode.currentIndex() == 0)

    def select_item(self, item, previous=None):
        if not self.discard_draft():
            self.items.blockSignals(True)
            self.items.setCurrentItem(previous)
            self.items.blockSignals(False)
            return
        self.current = item.data(Qt.ItemDataRole.UserRole) if item else None
        self.original = None
        self.name.blockSignals(True)
        self.value.blockSignals(True)
        self.name.clear()
        self.value.clear()
        row = self.current
        try:
            if row and row['kind'] == 'fact':
                self.name.setText(row['label'])
                self.value.setPlainText(row['value'])
                self.source.setText(f"Shared fact · {row['key']} · revision {row['revision']}" +
                    ('\nForgotten: enter a reviewed value to restore.' if row['forgotten'] else ''))
            elif row:
                text, self.original = self.memory.read_note(row['path'])
                self.value.setPlainText(text)
                self.source.setText('Vault source: ' + row['path'] +
                    ('\nExcluded from Jarvis retrieval. The file is retained for recovery.' if row['forgotten'] else
                     '\nEdit only the facts you intend to change; preserve unrelated text.'))
            else:
                self.source.setText('Select an item, or add a saved fact.')
        except (OSError, ValueError, KeyError) as exc:
            self.current = None
            self.error(exc)
        finally:
            self.name.blockSignals(False)
            self.value.blockSignals(False)
        self.dirty = False
        row = self.current
        self.name.setVisible(bool(row and row['kind'] == 'fact'))
        self.name.setReadOnly(bool(row and row['forgotten']))
        self.value.setReadOnly(not row or (row['kind'] == 'note' and row['forgotten']))
        self.save.setEnabled(bool(row and not row['forgotten']))
        self.forget.setEnabled(bool(row and not row['forgotten'] and not row.get('new')))
        self.restore.setVisible(bool(row and row['forgotten']))

    def add_fact(self):
        if not self.discard_draft():
            return
        self.dirty = False
        self.items.setCurrentItem(None)
        self.current = {'kind': 'fact', 'new': True, 'forgotten': False}
        self.name.setVisible(True)
        self.name.setReadOnly(False)
        self.name.clear()
        self.value.clear()
        self.source.setText('New shared fact · use one name per subject')
        self.value.setReadOnly(False)
        self.save.setEnabled(True)
        self.forget.setEnabled(False)
        self.restore.setVisible(False)
        self.name.setFocus()
        self.dirty = False

    def error(self, exc):
        self.notice.setText('Not saved: ' + str(exc))
        QMessageBox.warning(self, 'Shared memory', str(exc))

    def save_current(self):
        row = self.current
        if not row:
            return
        try:
            if row['kind'] == 'fact':
                self.memory.save(self.name.text(), self.value.toPlainText(),
                    key=row.get('key'), expected_revision=row.get('revision', 0))
            else:
                self.memory.edit_note(row['path'], self.value.toPlainText(), self.original)
        except (OSError, ValueError, KeyError) as exc:
            self.error(exc)
            return
        self.dirty = False
        self.refresh()
        self.notice.setText('Saved and verified. Updated knowledge is available on the next turn.')

    def forget_current(self):
        row = self.current
        if not row:
            return
        name = row.get('label', row.get('path'))
        if QMessageBox.question(self, 'Forget shared knowledge?',
                f'Forget {name}?\nChat transcripts and recovery copies remain. '
                'Duplicate facts in other legacy notes are separate items.',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
            return
        try:
            if row['kind'] == 'fact':
                self.memory.forget(row['key'], expected_revision=row['revision'])
            else:
                self.memory.forget_note(row['path'], self.original)
        except (OSError, ValueError, KeyError) as exc:
            self.error(exc)
            return
        self.dirty = False
        self.refresh()
        self.notice.setText('Forgotten for current shared knowledge. Recovery copies remain on this device.')

    def restore_current(self):
        row = self.current
        if not row:
            return
        if QMessageBox.question(self, 'Restore shared knowledge?',
                'Restore this reviewed item to current shared knowledge?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
            return
        try:
            if row['kind'] == 'fact':
                self.memory.restore_fact(row['key'], self.value.toPlainText(), expected_revision=row['revision'])
            else:
                self.memory.restore_note(row['path'], expected_bytes=self.original)
        except (OSError, ValueError, KeyError) as exc:
            self.error(exc)
            return
        self.dirty = False
        self.refresh()
        self.notice.setText('Restored and verified.')

    def accept(self):
        if self.discard_draft():
            super().accept()

    def reject(self):
        if self.discard_draft():
            super().reject()
