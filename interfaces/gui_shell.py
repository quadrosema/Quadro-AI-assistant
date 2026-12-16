"""Stage-one visual shell. Sample conversations are deliberately memory-only.

No imports from main, AgentService, audio, credentials, or the knowledge vault.
Future clients can connect Composer.submitted and supply conversation records.
"""
import html
import sqlite3
import unicodedata
from PySide6.QtCore import Qt, QPoint, QSize, Signal, QTimer, QUrl
from PySide6.QtGui import QColor, QPainter, QPen, QPolygon, QIcon, QPixmap, QShortcut, QKeySequence, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QGridLayout, QWidget, QInputDialog, QMessageBox,
)
from shiboken6 import isValid
from interfaces.animated_face import AnimatedFace, SpriteLibrary
from interfaces.gui_theme import load_theme, stylesheet
from interfaces.window_chrome import TitleBar, WindowGrips
from interfaces.gui_preferences import GuiPreferences, themed_preferences
from core.reply_presentation import reference_parts


def label(text, name=None):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        widget.setObjectName(name)
    return widget


def typing_units(text):
    """Keep combining marks and joined emoji with the character they belong to."""
    units = []
    for char in text:
        joined = (unicodedata.combining(char) or
                  unicodedata.category(char) in ('Mn', 'Mc', 'Me') or
                  char in ('\u200d', '\ufe0e', '\ufe0f') or
                  0x1F3FB <= ord(char) <= 0x1F3FF or
                  (units and units[-1].endswith('\u200d')))
        if units and joined:
            units[-1] += char
        else:
            units.append(char)
    return units


class ReplyLabel(QLabel):
    """A reply can be clicked once to finish its current reveal animation."""
    def __init__(self, text):
        super().__init__(text)
        self.full_text = text
        self.reveal_all = None

    def keyPressEvent(self, event):
        if self.reveal_all and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.reveal_all()
            event.accept()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if self.reveal_all and event.button() == Qt.MouseButton.LeftButton:
            self.reveal_all()
            event.accept()
        else:
            super().mousePressEvent(event)


class PixelWordmark(QWidget):
    """Small original bitmap wordmark: no external font download required."""
    GLYPHS = {
        'J': ['00111','00010','00010','00010','10010','10010','01100'],
        'A': ['01110','10001','10001','11111','10001','10001','10001'],
        'R': ['11110','10001','10001','11110','10100','10010','10001'],
        'V': ['10001','10001','10001','10001','10001','01010','00100'],
        'I': ['11111','00100','00100','00100','00100','00100','11111'],
        'S': ['01111','10000','10000','01110','00001','00001','11110'],
    }

    def __init__(self, color):
        super().__init__()
        self.color = QColor(color)
        self.setFixedSize(150, 28)
        self.setAccessibleName('Jarvis')

    def paintEvent(self, event):
        painter = QPainter(self)
        for i, char in enumerate('JARVIS'):
            for y, row in enumerate(self.GLYPHS[char]):
                for x, value in enumerate(row):
                    if value == '1':
                        painter.fillRect(i * 25 + x * 3, 3 + y * 3, 3, 3, self.color)


class PixelPanel(QWidget):
    """Stepped border rendered sharply; content remains normal accessible widgets."""
    def __init__(self, theme, accent=False, parent=None):
        super().__init__(parent)
        self.theme, self.accent = theme, accent

    def paintEvent(self, event):
        c = self.theme['colors']
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        w, h, step = self.width() - 3, self.height() - 3, 12
        points = [(step,1),(w-step,1),(w-step,4),(w-3,4),(w-3,step),
                  (w,step),(w,h-step),(w-3,h-step),(w-3,h-3),(w-step,h-3),
                  (w-step,h),(step,h),(step,h-3),(4,h-3),(4,h-step),
                  (1,h-step),(1,step),(4,step),(4,4),(step,4)]
        painter.setBrush(QColor(c['panel'] if not self.accent else c['background']))
        painter.setPen(QPen(QColor(c['gold'] if self.accent else c['border']), 2))
        painter.drawPolygon(QPolygon([QPoint(x,y) for x,y in points]))


class Sidebar(QWidget):
    selected = Signal(str)
    new_requested = Signal()
    settings_requested = Signal()
    rename_requested = Signal()
    delete_requested = Signal()

    def __init__(self, theme, persistent=False):
        super().__init__()
        self.setObjectName('Sidebar')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(round(theme['sizes']['sidebar'] * max(1, theme['sizes'].get('text_scale', 1))))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 24, 18, 18)
        layout.setSpacing(theme['sizes']['spacing'])
        layout.addWidget(label('YOUR WORKSPACE', 'Section'))
        new = QPushButton('+  New conversation')
        new.setToolTip('Create a conversation' if persistent else 'Create an empty sample conversation for this preview session')
        new.clicked.connect(self.new_requested.emit)
        layout.addWidget(new)
        self.search = QLineEdit()
        self.search.setObjectName('Search')
        self.search.setPlaceholderText('Search conversations...')
        self.search.setAccessibleName('Search conversation titles')
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        layout.addWidget(label('CONVERSATIONS' if persistent else 'SAMPLE CONVERSATIONS', 'Section'))
        self.items = QListWidget()
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setAccessibleName('Conversations')
        self.items.currentItemChanged.connect(lambda item, _: self.selected.emit(item.data(Qt.ItemDataRole.UserRole)) if item else None)
        layout.addWidget(self.items, 1)
        if persistent:
            actions = QHBoxLayout()
            self.rename_button = QPushButton('Rename')
            self.delete_button = QPushButton('Delete')
            self.rename_button.clicked.connect(self.rename_requested.emit)
            self.delete_button.clicked.connect(self.delete_requested.emit)
            actions.addWidget(self.rename_button)
            actions.addWidget(self.delete_button)
            layout.addLayout(actions)
        note = label('Saved on this device' if persistent else 'Preview only\nNothing is saved yet.', 'Muted')
        layout.addWidget(note)
        settings = QPushButton('Settings')
        settings.clicked.connect(self.settings_requested.emit)
        layout.addWidget(settings)

    def refresh(self, rows, active):
        self.items.blockSignals(True)
        try:
            self.items.clear()
            for row in rows:
                item = QListWidgetItem(row['title'])
                item.setToolTip(row['title'])
                item.setData(Qt.ItemDataRole.UserRole, row['id'])
                self.items.addItem(item)
                if row['id'] == active:
                    self.items.setCurrentItem(item)
        finally:
            self.items.blockSignals(False)
        self._filter(self.search.text())
        self.rename_button.setEnabled(active is not None)
        self.delete_button.setEnabled(active is not None)

    def add(self, key, title):
        item = QListWidgetItem(title)
        item.setData(Qt.ItemDataRole.UserRole, key)
        self.items.addItem(item)
        self.search.clear()
        self.items.setCurrentItem(item)

    def _filter(self, text):
        for i in range(self.items.count()):
            item = self.items.item(i)
            item.setHidden(text.casefold() not in item.text().casefold())


class FaceStage(QWidget):
    def __init__(self, library, theme):
        super().__init__()
        self.theme = theme
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(4)
        self.face = AnimatedFace(library)
        layout.addWidget(self.face, 0, Qt.AlignmentFlag.AlignHCenter)
        self.status = label('▪  Ready', 'Status')
        self.status.setWordWrap(True)
        layout.addWidget(self.status, 0, Qt.AlignmentFlag.AlignHCenter)
        self.set_face_size(theme['sizes']['face_max'])

    def set_face_size(self, size):
        self.face.setFixedSize(size, size)

class ConversationView(QScrollArea):
    retry_requested = Signal(str)

    def __init__(self, theme, persistent=False):
        super().__init__()
        self.theme = theme
        self.persistent = persistent
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content.setStyleSheet('background: transparent;')
        self.stack = QVBoxLayout(self.content)
        self.stack.setContentsMargins(16, 12, 16, 12)
        self.stack.setSpacing(20)
        self.stack.addStretch()
        self.setWidget(self.content)
        self.typing_timer = QTimer(self)
        self.typing_timer.timeout.connect(self._advance_reply)
        self.typing_body = None
        self.typing_units = []
        self.typing_index = 0
        self.typing_text = ''
        self._follow_bottom = False
        self.scroll_timer = QTimer(self)
        self.scroll_timer.setSingleShot(True)
        self.scroll_timer.timeout.connect(self._scroll_to_bottom)
        bar = self.verticalScrollBar()
        bar.rangeChanged.connect(self._range_changed)
        bar.sliderPressed.connect(self._pause_follow)
        bar.actionTriggered.connect(self._pause_follow)

    def _pause_follow(self, *_):
        self._follow_bottom = False
        self.scroll_timer.stop()

    def wheelEvent(self, event):
        self._pause_follow()
        super().wheelEvent(event)

    def keyPressEvent(self, event):
        self._pause_follow()
        super().keyPressEvent(event)

    def _range_changed(self, *_):
        if self._follow_bottom:
            self.scroll_timer.start(0)

    def request_latest(self):
        self._follow_bottom = True
        self.scroll_timer.start(0)

    def _scroll_to_bottom(self):
        if self._follow_bottom:
            self.stack.activate()
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_bubbles()

    def fit_bubbles(self):
        if not hasattr(self, 'stack'):
            return
        available = max(1, self.viewport().width() - 32)
        limit = min(self.theme['sizes'].get('message_max', 780), int(available * 0.85))
        for index in range(self.stack.count() - 1):
            row = self.stack.itemAt(index).widget()
            column, body, title = row.bubble_parts
            body.ensurePolished()
            title.ensurePolished()
            text_width = max((body.fontMetrics().horizontalAdvance(line)
                              for line in getattr(body, 'full_text', body.text()).splitlines()), default=0)
            natural = max(text_width + 48, title.sizeHint().width(),
                          getattr(row, 'attachment_width', 0), getattr(row, 'recovery_width', 0), 100)
            natural = max(natural, getattr(row, 'reference_width', 0))
            column.setFixedWidth(max(1, min(natural, limit)))

    def display(self, messages):
        self.finish_reply()
        while self.stack.count() > 1:
            item = self.stack.takeAt(0)
            item.widget().deleteLater()
        for message in messages:
            self.append(*message)
        self.request_latest()

    def append(self, role, text, attachments=(), status=None, request_id=None, detail=''):
        row = QWidget()
        outer = QHBoxLayout(row)
        outer.setContentsMargins(0,0,0,0)
        column = QWidget()
        column.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(column)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(7)
        name = 'JARVIS' if role == 'assistant' else 'YOU'
        title = label(name if self.persistent else name + '  /  SAMPLE', 'Section')
        layout.addWidget(title)
        panel = PixelPanel(self.theme, accent=role == 'assistant')
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(22,18,22,18)
        visible, references = reference_parts(text) if role == 'assistant' else (text, [])
        body = ReplyLabel(visible) if role == 'assistant' else label(visible)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setTextInteractionFlags(body.textInteractionFlags() | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        body.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        body.setMinimumWidth(0)
        panel_layout.addWidget(body)
        row.source_buttons = []
        if references:
            source_layout = QGridLayout()
            source_layout.setContentsMargins(0, 0, 0, 0)
            source_layout.setSpacing(6)
            for index, url in enumerate(references):
                source = QPushButton('Here')
                source.setObjectName('Quiet')
                source.setToolTip(url)
                source.setAccessibleName(f'Open source {index + 1}: {url}')
                source.clicked.connect(lambda _checked=False, target=url: QDesktopServices.openUrl(QUrl(target)))
                source_layout.addWidget(source, index // 3, index % 3, Qt.AlignmentFlag.AlignLeft)
                row.source_buttons.append(source)
            panel_layout.addLayout(source_layout)
        for item in attachments:
            if item.mime.startswith('image/'):
                preview = QPixmap()
                if preview.loadFromData(item.data):
                    picture = QLabel()
                    picture.setPixmap(preview.scaled(240, 160,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation))
                    picture.setAccessibleName(f'Attached image {item.name}')
                    panel_layout.addWidget(picture)
            file_label = label(('Image: ' if item.mime.startswith('image/') else 'File: ') + item.name, 'Muted')
            file_label.setWordWrap(True)
            panel_layout.addWidget(file_label)
        layout.addWidget(panel)
        if role == 'user' and status in ('failed', 'interrupted'):
            notice = label(('Stopped' if status == 'interrupted' else 'Failed') +
                           (': ' + detail if detail else ''), 'Muted')
            notice.setWordWrap(True)
            notice.setAccessibleName('Message ' + status)
            layout.addWidget(notice)
            if request_id:
                retry = QPushButton('Review & retry')
                retry.setToolTip('Restore this message for review. Sending again may repeat an action.')
                retry.clicked.connect(lambda _checked=False, rid=request_id: self.retry_requested.emit(rid))
                layout.addWidget(retry, 0, Qt.AlignmentFlag.AlignRight)
        if role == 'assistant':
            copy = QPushButton('Copy')
            copy.setObjectName('Quiet')
            copy.setAccessibleName('Copy Jarvis response')
            copy.clicked.connect(lambda: QApplication.clipboard().setText(text))
            layout.addWidget(copy, 0, Qt.AlignmentFlag.AlignLeft)
        if role == 'user':
            outer.addStretch(1)
            outer.addWidget(column)
        else:
            outer.addWidget(column)
            outer.addStretch(1)
        row.bubble_parts = (column, body, title)
        row.role = role
        row.attachment_width = 290 if attachments else 0
        row.recovery_width = 520 if role == 'user' and status in ('failed', 'interrupted') else 0
        row.reference_width = 44 + min(3, len(references)) * 65 if references else 0
        self.stack.insertWidget(self.stack.count()-1, row)
        self.fit_bubbles()

    def animate_last_reply(self):
        """Animate only the newest live assistant bubble; stored history stays full."""
        self.finish_reply()
        if self.stack.count() < 2:
            return
        row = self.stack.itemAt(self.stack.count() - 2).widget()
        if row.role != 'assistant':
            return
        body = row.bubble_parts[1]
        if not body.full_text:
            return
        interval = self.theme['sizes'].get('reply_interval', 22)
        if not interval:
            return
        self.typing_body = body
        self.typing_units = typing_units(body.full_text)
        self.typing_index = 0
        self.typing_text = ''
        body.reveal_all = self.finish_reply
        body.setAccessibleDescription(body.full_text)
        body.setAccessibleName('Jarvis reply. Press Enter or Space to reveal the full reply.')
        self._render_typing_text()
        self.typing_timer.start(interval)

    def _render_typing_text(self):
        body = self.typing_body
        if body is None:
            return
        escaped = html.escape(self.typing_text).replace('\n', '<br>')
        gold = self.theme['colors']['gold']
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setText(f'{escaped}<span style="color:{gold}">▌</span>')

    def _advance_reply(self):
        if self.typing_body is None:
            self.typing_timer.stop()
            return
        scrollbar = self.verticalScrollBar()
        follow = scrollbar.maximum() - scrollbar.value() <= 40
        unit = self.typing_units[self.typing_index]
        self.typing_text += unit
        self.typing_index += 1
        if self.typing_index >= len(self.typing_units):
            self.finish_reply()
            if follow:
                QTimer.singleShot(0, lambda: scrollbar.setValue(scrollbar.maximum()) if isValid(scrollbar) else None)
            return
        self._render_typing_text()
        if follow:
            QTimer.singleShot(0, lambda: scrollbar.setValue(scrollbar.maximum()) if isValid(scrollbar) else None)
        interval = self.theme['sizes'].get('reply_interval', 22)
        self.typing_timer.setInterval(interval * 5 if unit in '.!?;:' else interval)

    def finish_reply(self):
        self.typing_timer.stop()
        body = self.typing_body
        self.typing_body = None
        if body is not None:
            body.reveal_all = None
            body.setTextFormat(Qt.TextFormat.PlainText)
            body.setText(body.full_text)
        self.typing_units = []
        self.typing_index = 0
        self.typing_text = ''


class MessageEditor(QPlainTextEdit):
    send_requested = Signal()
    latest_requested = Signal()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_End and event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            self.latest_requested.emit()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.send_requested.emit()
        else:
            super().keyPressEvent(event)


class Composer(PixelPanel):
    submitted = Signal(str)

    def __init__(self, theme):
        super().__init__(theme, accent=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18,12,18,12)
        layout.setSpacing(6)
        self.editor = MessageEditor()
        self.editor.setTabChangesFocus(True)
        self.editor.setPlaceholderText('Try the layout — type a sample message...')
        self.editor.setAccessibleName('Sample message')
        self.editor.setFixedHeight(max(60, self.editor.fontMetrics().height() * 2 + 16))
        self.editor.send_requested.connect(self.submit)
        layout.addWidget(self.editor)
        self.attachments = []
        self.attachment_scroll = QScrollArea()
        self.attachment_scroll.setWidgetResizable(True)
        self.attachment_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.attachment_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.attachment_scroll.setFixedHeight(60)
        self.attachment_scroll.hide()
        chips = QWidget()
        self.attachment_bar = QHBoxLayout(chips)
        self.attachment_bar.setContentsMargins(0, 0, 0, 0)
        self.attachment_bar.setSpacing(6)
        self.attachment_scroll.setWidget(chips)
        layout.addWidget(self.attachment_scroll)
        controls = QHBoxLayout()
        self.attach = QPushButton('+')
        self.attach.setAccessibleName('Add images, text or code files')
        self.attach.setToolTip('Attach up to 3 images, text, or code files')
        self.attach.setEnabled(False)
        controls.addWidget(self.attach)
        self.saved_files = QPushButton('Chat files')
        self.saved_files.setAccessibleName('Choose saved files from this conversation')
        self.saved_files.setToolTip('Reuse an exact uploaded version from this conversation')
        self.saved_files.hide()
        controls.addWidget(self.saved_files)
        hint = label('Enter to send · Shift + Enter for a new line', 'Muted')
        hint.setWordWrap(True)
        controls.addWidget(hint, 1)
        self.mic = mic = QPushButton('Mic')
        mic.setAccessibleName('Microphone — not connected in this preview')
        mic.setToolTip('Click-to-record and global Ctrl + Shift will share the existing voice pipeline')
        mic.setEnabled(False)
        controls.addWidget(mic)
        self.stop = QPushButton('Stop reply')
        self.stop.setAccessibleName('Stop pending replies')
        self.stop.setToolTip('Stop pending work. Actions already started may still finish.')
        self.stop.hide()
        controls.addWidget(self.stop)
        self.send = QPushButton('Send ↑')
        self.send.setObjectName('Primary')
        self.send.setEnabled(False)
        self.editor.textChanged.connect(self.update_send)
        self.send.clicked.connect(self.submit)
        controls.addWidget(self.send)
        layout.addLayout(controls)

    def submit(self):
        text = self.editor.toPlainText().strip()
        if text or self.attachments:
            self.submitted.emit(text)

    def update_send(self):
        self.send.setEnabled(bool(self.editor.toPlainText().strip() or self.attachments))

    def set_attachments(self, attachments):
        self.attachments = list(attachments)
        self.attachment_scroll.setVisible(bool(self.attachments))
        while self.attachment_bar.count():
            item = self.attachment_bar.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for attached in self.attachments:
            chip = QPushButton(f'× {attached.name}')
            chip.setObjectName('Quiet')
            chip.setToolTip(f'Remove {attached.name}')
            chip.setAccessibleName(f'Remove attachment {attached.name}')
            chip.clicked.connect(lambda _checked=False, value=attached: self.remove_attachment(value))
            self.attachment_bar.addWidget(chip)
        self.attachment_bar.addStretch(1)
        self.update_send()

    def remove_attachment(self, attachment):
        self.set_attachments([item for item in self.attachments if item is not attachment])


class ShellWindow(QMainWindow):
    def __init__(self, store=None, *, preferences=None, start_new=False):
        super().__init__()
        self.store = store
        self.drafts = {}
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.preferences = preferences or GuiPreferences()
        self.base_theme = load_theme()
        self.theme = themed_preferences(self.base_theme, self.preferences)
        self.library = SpriteLibrary()
        self.setWindowTitle('Jarvis · Conversations' if store else 'Jarvis · Design preview')
        self.setWindowIcon(QIcon(self.library.get_frames('idle')[0]))
        self.setStyleSheet(stylesheet(self.theme))
        self.setMinimumSize(860 if self.preferences.text_size == 'Large' else 760, 620)
        self.resize(1240, 900)
        self.samples = {
            'welcome': ('Building Jarvis', [
                ('user', 'Can we make this feel like home?'),
                ('assistant', 'Absolutely, sir. Familiar controls. A little character.\nAnd room to grow.'),
            ]),
            'voice': ('Voice setup', [
                ('user', 'How will I talk to you?'),
                ('assistant', 'Hold Ctrl + Shift from anywhere, or use the microphone button in the window.\nThis is sample text; recording is not connected in this preview.'),
            ]),
            'notes': ('Project notes', [
                ('assistant', 'A space for your ideas, code, and images.\nThese sample conversations are separate in the preview. Persistent history comes next.'),
            ]),
        }
        self.active_key = None if store else 'welcome'
        self.counter = 0
        root = QWidget()
        root.setObjectName('Shell')
        self.setCentralWidget(root)
        vertical = QVBoxLayout(root)
        vertical.setContentsMargins(6,6,6,6)
        vertical.setSpacing(0)
        self.title_bar = TitleBar(self)
        header = self.title_bar
        bar = header.bar
        self.toggle = QPushButton()
        menu_icon = QPixmap(18, 18)
        menu_icon.fill(Qt.GlobalColor.transparent)
        painter = QPainter(menu_icon)
        painter.setPen(QPen(QColor(self.theme['colors']['text']), 2))
        for y in (4, 9, 14):
            painter.drawLine(2, y, 16, y)
        painter.end()
        self.toggle.setIcon(QIcon(menu_icon))
        self.toggle.setIconSize(QSize(18, 18))
        self.toggle.setAccessibleName('Toggle conversation sidebar')
        self.toggle.setToolTip('Show or hide conversations')
        self.toggle.setCheckable(True)
        self.toggle.setChecked(True)
        bar.addWidget(self.toggle)
        bar.addSpacing(12)
        wordmark = PixelWordmark(self.theme['colors']['text'])
        wordmark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bar.addWidget(wordmark)
        bar.addStretch()
        self.preview_badge = label('LOCAL HISTORY' if store else 'DESIGN PREVIEW', 'Muted')
        self.preview_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bar.addWidget(self.preview_badge)
        bar.addSpacing(16)
        header.add_controls()
        vertical.addWidget(header)
        body = QHBoxLayout()
        body.setSpacing(0)
        self.sidebar = Sidebar(self.theme, persistent=store is not None)
        body.addWidget(self.sidebar)
        self.toggle.toggled.connect(self.sidebar.setVisible)
        main = QWidget()
        main_layout = QVBoxLayout(main)
        main_layout.setContentsMargins(24,12,24,18)
        main_layout.setSpacing(8)
        self.heading = label('Building Jarvis', 'Muted')
        main_layout.addWidget(self.heading)
        self.face_stage = FaceStage(self.library, self.theme)
        main_layout.addWidget(self.face_stage)
        self.conversation = ConversationView(self.theme, persistent=store is not None)
        main_layout.addWidget(self.conversation, 1)
        self.composer = Composer(self.theme)
        self.composer.editor.latest_requested.connect(self.conversation.request_latest)
        if store:
            self.composer.editor.setPlaceholderText('Write a message to save in this conversation...')
            self.composer.editor.setAccessibleName('Conversation message')
            self.composer.send.setText('Save')
            self.composer.send.setToolTip('Save locally; Jarvis replies are not connected yet')
        self.composer.submitted.connect(self.submit_sample)
        main_layout.addWidget(self.composer)
        footer = label('Messages are saved locally. Live replies come next.' if store else 'Sample messages stay in this preview session only.', 'Muted')
        footer.setWordWrap(True)
        main_layout.addWidget(footer)
        body.addWidget(main, 1)
        vertical.addLayout(body, 1)
        self.sidebar.selected.connect(self.select_sample)
        self.sidebar.new_requested.connect(self.new_sample)
        self.sidebar.settings_requested.connect(self.show_settings)
        if store:
            self.sidebar.rename_requested.connect(self.rename_conversation)
            self.sidebar.delete_requested.connect(self.delete_conversation)
            self.select_sample(store.create() if start_new else store.active())
        else:
            for key, (title, _) in self.samples.items():
                self.sidebar.add(key, title)
            self.sidebar.items.setCurrentRow(0)
        self.grips = WindowGrips(self)
        self.shortcuts = []
        for sequence, action in (('Ctrl+N', self.new_sample),
                                 ('Ctrl+L', self.composer.editor.setFocus),
                                 ('Ctrl+B', self.toggle.click),
                                 ('Ctrl+End', self.conversation.request_latest)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(action)
            self.shortcuts.append(shortcut)
        self.composer.editor.setFocus()

    def apply_preferences(self, preferences):
        self.conversation.finish_reply()
        self.preferences = preferences
        self.theme.clear()
        self.theme.update(themed_preferences(self.base_theme, preferences))
        self.setStyleSheet(stylesheet(self.theme))
        self.setMinimumSize(860 if preferences.text_size == 'Large' else 760, 620)
        self.sidebar.setFixedWidth(round(self.theme['sizes']['sidebar'] * max(1, self.theme['sizes']['text_scale'])))
        self.composer.editor.setFixedHeight(max(60, self.composer.editor.fontMetrics().height() * 2 + 16))
        QTimer.singleShot(0, self.conversation.fit_bubbles)

    def select_sample(self, key):
        if self.store:
            try:
                chat = self.store.get(key) if key else None
                messages = self.store.messages(key) if key else []
                if key:
                    self.store.set_active(key)
                if self.active_key:
                    self.drafts[self.active_key] = self.composer.editor.toPlainText()
                self.active_key = key
                self.heading.setText(chat['title'] if chat else 'Create a conversation to get started')
                self.composer.setEnabled(key is not None)
                self.composer.editor.setPlainText(self.drafts.get(key, ''))
                self.conversation.display([(m['role'], m['content'], m['attachments'],
                                            m['status'], m['request_id'], m['detail']) for m in messages])
                self.sidebar.refresh(self.store.list_conversations(), key)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.storage_error(exc)
            return
        self.active_key = key
        title, messages = self.samples[key]
        self.heading.setText(title)
        self.conversation.display(messages)

    def new_sample(self):
        if self.store:
            try:
                key = self.store.create()
                self.sidebar.search.clear()
                self.select_sample(key)
                self.composer.editor.setFocus()
            except (OSError, sqlite3.Error) as exc:
                self.storage_error(exc)
            return
        self.counter += 1
        key = f'sample-{self.counter}'
        self.samples[key] = (f'New conversation {self.counter}', [])
        self.sidebar.add(key, self.samples[key][0])
        self.composer.editor.setFocus()

    def submit_sample(self, text):
        if self.store:
            if not self.active_key:
                return
            try:
                self.store.append(self.active_key, 'user', text)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.storage_error(exc)
                return  # Keep the draft intact when saving failed.
            self.composer.editor.clear()
            self.drafts.pop(self.active_key, None)
            self.select_sample(self.active_key)
            return
        self.samples[self.active_key][1].append(('user', text))
        self.composer.editor.clear()
        self.conversation.append('user', text)
        # This stage deliberately never fabricates an assistant response.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: self.conversation.verticalScrollBar().setValue(self.conversation.verticalScrollBar().maximum()))

    def storage_error(self, exc):
        QMessageBox.critical(self, 'Conversation storage', f'Could not complete this operation.\n{exc}\n\nYour typed message has not been discarded.')

    def rename_conversation(self):
        if not self.active_key:
            return
        key = self.active_key
        try:
            title, accepted = QInputDialog.getText(self, 'Rename conversation', 'Conversation title:', text=self.store.get(key)['title'])
            if accepted:
                self.store.rename(key, title)
                self.select_sample(key)
        except (ValueError, KeyError, sqlite3.Error) as exc:
            self.storage_error(exc)

    def delete_conversation(self):
        if not self.active_key:
            return
        key = self.active_key
        answer = QMessageBox.question(self, 'Delete conversation?',
            'Delete this conversation and its saved messages?\nThis cannot be undone. Shared vault knowledge is kept.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.delete(key)
            self.drafts.pop(key, None)
            self.active_key = None
            self.select_sample(self.store.active())
        except (KeyError, sqlite3.Error) as exc:
            self.storage_error(exc)

    def show_settings(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Design preview settings')
        layout = QVBoxLayout(dialog)
        text = label('The palette, fonts, spacing, and face sizes are defined in config/gui_theme.json.\n\nAnimation speed, startup, and voice settings will be connected in later stages.\n\nThis preview closes normally; tray behavior comes later.')
        text.setWordWrap(True)
        layout.addWidget(text)
        close = QPushButton('Done')
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.resize(480,240)
        dialog.exec()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'face_stage'):
            sizes = self.theme['sizes']
            # Grow prominently on large displays, preserve chat space on short ones.
            size = max(sizes['face_min'], min(sizes['face_max'],
                int(self.height() * sizes['face_height_ratio']), self.height() - 480))
            self.face_stage.set_face_size(size)
        if hasattr(self, 'grips'):
            self.grips.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        from PySide6.QtCore import QEvent
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, 'grips'):
            self.grips.update()
            self.title_bar.maximize.setText('><' if self.isMaximized() else '[]')

