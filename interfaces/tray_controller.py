"""Tray lifetime is independent of the visible chat window and its sprite timer."""
from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QMessageBox
from core.control_policy import policy


class TrayController(QObject):
    def __init__(self, window, *, tray_factory=QSystemTrayIcon, available=None):
        super().__init__(window)
        self.window = window
        self.available = (QSystemTrayIcon.isSystemTrayAvailable()
                          if available is None else available)
        self.tray = None
        self.allow_close = False
        self.disposed = False
        self.was_maximized = window.isMaximized()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.advance)
        window.tray_controller = self
        if not self.available:
            window.title_bar.close_button.setToolTip('Quit Jarvis')
            return
        animation = window.library.get_animation('idle')
        self.icons = tuple(QIcon(frame.scaled(32, 32, Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.FastTransformation))
                           for frame in animation.frames)
        self.durations = animation.durations_ms
        self.index = 0
        self.tray = tray_factory(window)
        self.menu = QMenu(window)
        self.open_action = self.menu.addAction('Open Jarvis')
        self.open_action.triggered.connect(self.restore)
        self.background_action = self.menu.addAction('Background mode (protect active app)')
        self.background_action.setCheckable(True)
        self.background_action.setChecked(policy.enabled)
        self.background_action.triggered.connect(self.change_background)
        self.menu.aboutToShow.connect(self.sync_background)
        self.menu.addSeparator()
        self.quit_action = self.menu.addAction('Quit')
        self.quit_action.triggered.connect(self.request_quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.activated)
        self.tray.setIcon(self.icons[0])
        self.tray.setToolTip('Jarvis · Ready · Ctrl+Shift to talk')
        self.tray.show()
        window.setWindowIcon(self.icons[0])
        window.title_bar.close_button.setToolTip('Hide Jarvis to tray')
        window.title_bar.close_button.setAccessibleName('Hide Jarvis to tray')
        window.title_bar.minimize.setToolTip('Minimize to tray')
        window.installEventFilter(self)
        self.timer.start(max(80, self.durations[0]))

    def advance(self):
        if self.disposed or not self.tray:
            return
        self.index = (self.index + 1) % len(self.icons)
        self.tray.setIcon(self.icons[self.index])
        status = self.window.face_stage.status.text().replace('▪', '').strip()
        mode = 'Background ON' if policy.enabled else 'Background OFF'
        self.tray.setToolTip(('Jarvis · ' + status + ' · ' + mode + ' · Ctrl+Shift to talk')[:127])
        self.timer.start(max(80, self.durations[self.index]))

    def activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore()

    def sync_background(self):
        self.background_action.setChecked(policy.enabled)

    def change_background(self, checked):
        try:
            policy.set_enabled(checked)
        except (OSError, ValueError) as exc:
            self.sync_background()
            QMessageBox.warning(self.window, 'Background mode', f'Could not save background mode: {exc}')

    def restore(self):
        if self.disposed:
            return
        if self.was_maximized:
            self.window.showMaximized()
        else:
            self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def hide(self):
        if self.available and not self.disposed:
            if not self.window.isMinimized():
                self.was_maximized = self.window.isMaximized()
            self.window.hide()

    def start(self, hidden=False):
        if hidden and self.available:
            self.hide()
        else:
            self.restore()

    def request_quit(self):
        self.restore()
        self.window.request_quit()

    def eventFilter(self, watched, event):
        if watched is self.window and not self.disposed:
            if event.type() == QEvent.Type.Close and not self.allow_close:
                event.ignore()
                self.hide()
                return True
            if event.type() == QEvent.Type.WindowStateChange:
                if self.window.isMinimized():
                    self.was_maximized = bool(event.oldState() & Qt.WindowState.WindowMaximized)
                    QTimer.singleShot(0, self._hide_minimized)
                else:
                    self.was_maximized = self.window.isMaximized()
        return super().eventFilter(watched, event)

    def _hide_minimized(self):
        if self.window.isMinimized():
            self.hide()

    def dispose(self):
        self.disposed = True
        self.timer.stop()
        self.window.removeEventFilter(self)
        if self.tray:
            self.tray.hide()

