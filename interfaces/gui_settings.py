"""User-facing presentation controls with explicit, durable Save behavior."""
import sqlite3
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QCheckBox, QPushButton, QComboBox, QMessageBox)
from interfaces.gui_preferences import GuiPreferences, TEXT_SIZES, REVEAL_INTERVALS, save_preferences
from core.control_policy import policy


class GuiSettingsDialog(QDialog):
    def __init__(self, window, registration):
        super().__init__(window)
        self.window, self.registration = window, registration
        self.setWindowTitle('Jarvis settings')
        layout = QVBoxLayout(self)
        intro = QLabel('Voice: hold Ctrl+Shift anywhere, or click Mic to record.\n'
                       'Ctrl+N: new chat · Ctrl+L: message box · Ctrl+B: sidebar · Ctrl+End: latest message')
        intro.setWordWrap(True)
        layout.addWidget(intro)
        tray = window.tray_controller
        info = QLabel('Minimize or X hides Jarvis. Use the tray icon to reopen or quit.'
                      if tray and tray.available else 'X quits Jarvis when no system tray is available.')
        info.setWordWrap(True)
        layout.addWidget(info)

        self.background_mode = QCheckBox('Background mode — protect my active app')
        self.background_mode.setObjectName('BackgroundMode')
        self.background_mode.setAccessibleName(self.background_mode.text())
        self.background_mode.setChecked(policy.enabled)
        self.background_mode.toggled.connect(self.change_background)
        layout.addWidget(self.background_mode)
        background_note = QLabel('Applies immediately and is remembered. Blocks app launches, window/process changes '
                                 'and skills. Direct file tasks still work. Already-started actions may finish.')
        background_note.setWordWrap(True)
        layout.addWidget(background_note)

        self.startup = QCheckBox('Launch Jarvis when I sign in to Windows')
        self.startup.setAccessibleName(self.startup.text())
        self.startup.setObjectName('WindowsStartup')
        try:
            status = registration.status()
        except OSError:
            status = 'unavailable'
        self.startup.setChecked(status == 'enabled')
        self.startup.setEnabled(status not in ('unavailable', 'another-installation'))
        self.startup.toggled.connect(self.change_startup)
        layout.addWidget(self.startup)
        startup_note = QLabel('Windows sign-in startup opens in the tray. This switch applies immediately.'
                             if status not in ('unavailable', 'another-installation') else
                             ('Another Jarvis installation owns the startup entry.' if status == 'another-installation'
                              else 'Windows startup settings are unavailable.'))
        startup_note.setWordWrap(True)
        layout.addWidget(startup_note)

        form = QFormLayout()
        self.text_size = QComboBox()
        self.text_size.addItems(list(TEXT_SIZES))
        self.text_size.setCurrentText(window.preferences.text_size)
        self.text_size.setAccessibleName('Text size')
        form.addRow('Text size', self.text_size)
        self.reply_speed = QComboBox()
        self.reply_speed.addItems(list(REVEAL_INTERVALS))
        self.reply_speed.setCurrentText(window.preferences.reply_speed)
        self.reply_speed.setAccessibleName('Reply animation speed')
        form.addRow('Reply animation', self.reply_speed)
        layout.addLayout(form)
        self.launch_in_tray = QCheckBox('Start in the tray when I open Jarvis manually')
        self.launch_in_tray.setChecked(window.preferences.launch_in_tray)
        self.launch_in_tray.setAccessibleName(self.launch_in_tray.text())
        layout.addWidget(self.launch_in_tray)
        note = QLabel('Every new launch starts a fresh conversation. Opening a saved chat shows its latest messages.\n'
                      'Text size and animation apply when saved; the manual tray option applies on the next launch.')
        note.setWordWrap(True)
        layout.addWidget(note)
        memory = QPushButton('Manage shared memory')
        memory.clicked.connect(self.manage_memory)
        layout.addWidget(memory)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(self.reject)
        self.save_button = QPushButton('Save settings')
        self.save_button.setObjectName('Primary')
        self.save_button.clicked.connect(self.save)
        actions.addWidget(cancel)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)
        self.resize(700, 540)

    def change_startup(self, checked):
        try:
            self.registration.set_enabled(checked)
        except (OSError, ValueError) as exc:
            self.startup.blockSignals(True)
            try:
                self.startup.setChecked(self.registration.status() == 'enabled')
            except OSError:
                self.startup.setChecked(False)
                self.startup.setEnabled(False)
            finally:
                self.startup.blockSignals(False)
            QMessageBox.warning(self, 'Windows startup', str(exc))

    def change_background(self, checked):
        try:
            policy.set_enabled(checked)
        except (OSError, ValueError) as exc:
            self.background_mode.blockSignals(True)
            self.background_mode.setChecked(policy.enabled)
            self.background_mode.blockSignals(False)
            QMessageBox.warning(self, 'Background mode', f'Could not save background mode: {exc}')

    def manage_memory(self):
        if self.window.pending or (self.window.voice and self.window.voice.sessions):
            QMessageBox.information(self, 'Reply in progress', 'Finish or stop the current reply before editing shared memory.')
            return
        from interfaces.memory_settings import MemoryDialog
        MemoryDialog(self).exec()

    def save(self):
        preferences = GuiPreferences(self.text_size.currentText(), self.reply_speed.currentText(),
                                     self.launch_in_tray.isChecked())
        try:
            save_preferences(self.window.store, preferences)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, 'Settings could not be saved', str(exc))
            return
        self.window.apply_preferences(preferences)
        self.accept()
