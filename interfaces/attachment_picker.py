"""Select exact saved file versions from this conversation without reopening originals."""
from datetime import datetime
import sqlite3
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QAbstractItemView, QMessageBox)
from core.attachments import MAX_FILES, Attachment
from interfaces.gui_theme import dialog_theme, stylesheet


class AttachmentPicker(QDialog):
    def __init__(self, store, key, slots=MAX_FILES, parent=None):
        super().__init__(parent)
        self.store, self.key, self.slots = store, key, slots
        self.selected_attachments = ()
        self.setWindowTitle('Files in this conversation')
        self.setStyleSheet(stylesheet(dialog_theme(parent)))
        self.resize(780, 490)
        layout = QVBoxLayout(self)
        intro = QLabel(f'Choose up to {slots} saved snapshots. Repeated names are separate uploaded versions.\n'
                       'Files stay in this conversation and survive restart; original files need not exist.')
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.search = QLineEdit()
        self.search.setObjectName('Search')
        self.search.setPlaceholderText('Search filenames or upload messages...')
        self.search.setAccessibleName('Search conversation files')
        layout.addWidget(self.search)
        self.files = QListWidget()
        self.files.setAccessibleName('Saved attachment versions')
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for row in store.attachment_catalog(key):
            date = datetime.fromisoformat(row['created_at']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
            item = QListWidgetItem(f"{row['name']} · {date} · #{row['sequence']} · {row['id'][:8]}")
            item.setData(Qt.ItemDataRole.UserRole, row)
            item.setToolTip(f"{row['name']}\nUploaded {date} · #{row['sequence']} · {row['id'][:8]}\n"
                            f"{row['mime']} · {row['bytes']} bytes\nFrom message: {row['message']}\nUpload status: {row['status']}")
            self.files.addItem(item)
        layout.addWidget(self.files, 1)
        self.notice = QLabel('No saved files yet. Upload an image or text/code file using +.' if not self.files.count()
                            else 'Select an item. Use Ctrl+click to select more than one.')
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('Cancel')
        self.use = QPushButton('Use selected files')
        self.use.setObjectName('Primary')
        self.use.setEnabled(False)
        buttons.addWidget(cancel)
        buttons.addWidget(self.use)
        layout.addLayout(buttons)
        self.search.textChanged.connect(self.filter_files)
        self.files.itemSelectionChanged.connect(self.selection_changed)
        self.use.clicked.connect(self.choose)
        cancel.clicked.connect(self.reject)

    def filter_files(self, text):
        for i in range(self.files.count()):
            item = self.files.item(i)
            row = item.data(Qt.ItemDataRole.UserRole)
            hidden = text.casefold() not in (row['name'] + ' ' + row['message']).casefold()
            if hidden:
                item.setSelected(False)
            item.setHidden(hidden)

    def selection_changed(self):
        selected = self.files.selectedItems()
        self.use.setEnabled(0 < len(selected) <= self.slots)
        if selected:
            row = selected[0].data(Qt.ItemDataRole.UserRole)
            self.notice.setText(f"{len(selected)} selected · {row['bytes']} bytes for first file\nFrom message: {row['message']}" +
                               (f'\nChoose at most {self.slots} files.' if len(selected) > self.slots else ''))

    def choose(self):
        selected = self.files.selectedItems()
        if not selected or len(selected) > self.slots:
            return
        try:
            ids = [item.data(Qt.ItemDataRole.UserRole)['id'] for item in selected]
            snapshots = self.store.load_attachments(self.key, ids)
            self.selected_attachments = tuple(Attachment(f'{a.name} (saved snapshot {id[:8]})', a.mime, a.data)
                                              for id, a in zip(ids, snapshots))
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            QMessageBox.warning(self, 'Saved files unavailable', str(exc))
            return
        self.accept()
