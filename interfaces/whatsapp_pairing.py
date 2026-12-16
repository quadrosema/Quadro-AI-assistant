"""Manual connection panel. QR data stays here, outside the agent/runtime context."""
import base64
import json
import time
import os
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QUrl, QByteArray
from PySide6.QtGui import QPixmap, QColor, QPainter, QIcon, QFont, QFontDatabase
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QSystemTrayIcon, QMenu)

from core.whatsapp_connection import clean_status, status_reply


class EndpointReader(QThread):
    ready = Signal(int)
    failed = Signal()

    def __init__(self, companion, parent=None):
        super().__init__(parent)
        self.companion = companion

    def run(self):
        try:
            self.ready.emit(self.companion.receive_endpoint())
        except Exception:
            self.failed.emit()


def connection_icon():
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor('#188c56'))
    painter = QPainter(pixmap)
    painter.setPen(QColor('white'))
    painter.setFont(QFont('Segoe UI', 30, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, 'W')
    painter.end()
    return QIcon(pixmap)


class PairingPanel(QWidget):
    def __init__(self, companion, *, autoconnect=True):
        super().__init__()
        self.companion, self.autoconnect = companion, autoconnect
        self.port = None
        self.outstanding = set()
        self.quitting = False
        self.quit_at = None
        self.cleaned = False
        self.allow_qr = False
        self.setWindowTitle('Jarvis · WhatsApp connection')
        font_path = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / 'segoeui.ttf'
        if font_path.is_file():
            font_id = QFontDatabase.addApplicationFont(str(font_path))
            families = QFontDatabase.applicationFontFamilies(font_id)
            if families:
                self.setFont(QFont(families[0], 10))
        self.setMinimumSize(470, 620)
        self.setWindowIcon(connection_icon())
        self.setStyleSheet('QWidget {background:#101922;color:#e5edf4;font-size:14px;} '
                           'QPushButton {padding:10px;background:#1d583e;border-radius:5px;} '
                           'QPushButton:disabled {background:#27313a;color:#7d8a95;}')
        layout = QVBoxLayout(self)
        title = QLabel('WhatsApp · Background connection')
        title.setStyleSheet('font-size:19px;font-weight:bold;')
        layout.addWidget(title)
        self.status_label = QLabel('Starting the local connection service…')
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName('WhatsApp connection status')
        layout.addWidget(self.status_label)
        self.qr_label = QLabel('Waiting for a connection…')
        self.qr_label.setFixedSize(360, 360)
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setStyleSheet('background:white;color:#222;')
        self.qr_label.setAccessibleName('WhatsApp pairing QR code')
        layout.addWidget(self.qr_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        instructions = QLabel('On your phone: WhatsApp → Settings or menu → Linked devices → Link a device.\n'
                              'Scan here. If already linked, the saved session will reconnect.')
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        row = QHBoxLayout()
        self.connect_button = QPushButton('Connect / reconnect')
        self.stop_button = QPushButton('Stop · keep link')
        self.logout_button = QPushButton('Log out linked session')
        for button in (self.connect_button, self.stop_button, self.logout_button):
            row.addWidget(button)
            button.setEnabled(False)
        layout.addLayout(row)
        self.connect_button.clicked.connect(lambda: self.request('POST', '/connect'))
        self.stop_button.clicked.connect(lambda: self.request('POST', '/stop'))
        self.logout_button.clicked.connect(lambda: self.request('POST', '/logout'))
        footer = QLabel('Close hides this panel to its tray icon. Quit stops the connection and keeps the link.\n'
                        'Jarvis can read recent messages and summarize a chat you request. Sending still requires a reviewed draft and an explicit send instruction.')
        footer.setWordWrap(True)
        layout.addWidget(footer)
        bottom = QHBoxLayout()
        hide = QPushButton('Keep in background')
        hide.clicked.connect(self.hide_to_tray)
        quit_button = QPushButton('Quit connection panel')
        quit_button.clicked.connect(self.quit)
        bottom.addWidget(hide)
        bottom.addWidget(quit_button)
        layout.addLayout(bottom)
        self.tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            self.tray.setToolTip('Jarvis WhatsApp · Starting')
            menu = QMenu(self)
            menu.addAction('Show connection panel', self.restore)
            menu.addAction('Stop · keep saved link', lambda: self.request('POST', '/stop'))
            menu.addAction('Quit connection panel', self.quit)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(lambda reason: self.restore() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
            self.tray.show()
        else:
            footer.setText('Minimize this panel to keep the connection running. Quit stops it and keeps the saved link.')
            hide.setText('Minimize')
        self.network = QNetworkAccessManager(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.reader = EndpointReader(companion, self)
        self.reader.ready.connect(self.service_ready)
        self.reader.failed.connect(self.service_failed)
        self.reader.start()
        QTimer.singleShot(15000, self.startup_deadline)

    def startup_deadline(self):
        if self.port is None and not self.quitting:
            self.service_failed()

    def service_ready(self, port):
        if self.quitting or self.cleaned:
            return
        self.port = port
        self.timer.start(1000)
        if self.autoconnect:
            self.request('POST', '/connect')
        self.poll()

    def service_failed(self):
        if self.cleaned:
            return
        self.status_label.setText('The connection service could not start. Quit and reopen this panel. Check the installation if it repeats.')
        self.allow_qr = False
        self.qr_label.clear()
        self.qr_label.setText('Connection unavailable')
        self.timer.stop()
        self.cleanup()

    def request(self, method, path):
        if self.port is None or path in self.outstanding or self.cleaned:
            return
        self.outstanding.add(path)
        request = QNetworkRequest(QUrl(f'http://127.0.0.1:{self.port}{path}'))
        request.setRawHeader(b'Authorization', ('Bearer ' + self.companion.token).encode('ascii'))
        request.setTransferTimeout(2000)
        reply = self.network.get(request) if method == 'GET' else self.network.post(request, QByteArray())
        reply.finished.connect(lambda: self.finished(path, reply))

    def finished(self, path, reply):
        self.outstanding.discard(path)
        try:
            raw = bytes(reply.readAll())
            code = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if code not in (200, 202) or len(raw) > 100000:
                if not self.quitting:
                    self.allow_qr = False
                    self.status_label.setText('Connection check unavailable. Wait, or stop and reconnect.')
                    self.qr_label.clear()
                    self.qr_label.setText('Connection unavailable')
                return
            data = json.loads(raw)
            if path == '/status':
                self.show_status(clean_status(data, self.companion.instance))
            elif path == '/qr':
                if not self.allow_qr or self.quitting:
                    return
                if data.get('instance') != self.companion.instance:
                    raise ValueError('Wrong connection instance')
                png = data.get('png')
                if png:
                    if not isinstance(png, str) or not png.startswith('data:image/png;base64,'):
                        raise ValueError('Invalid QR image')
                    decoded = base64.b64decode(png.split(',', 1)[1], validate=True)
                    image = QPixmap()
                    if len(decoded) > 65536 or not image.loadFromData(decoded, 'PNG') or image.width() > 512 or image.height() > 512:
                        raise ValueError('Invalid QR size')
                    self.qr_label.setPixmap(image)
        except (ValueError, TypeError, KeyError):
            self.allow_qr = False
            self.qr_label.clear()
            self.status_label.setText('The connection service returned an invalid response. Reopen this panel.')
        finally:
            reply.deleteLater()

    def show_status(self, result):
        self.status_label.setText(status_reply(result))
        phase = result['phase']
        self.allow_qr = result['qr_available'] and not self.quitting
        if self.tray:
            self.tray.setToolTip('Jarvis WhatsApp · ' + ('Connected' if result['connected'] else phase))
        self.connect_button.setEnabled(phase in {'stopped', 'logged_out'} and not self.quitting)
        self.stop_button.setEnabled(phase not in {'stopped', 'logged_out', 'stopping'} and not self.quitting)
        self.logout_button.setEnabled(result['connected'] and not self.quitting)
        if result['qr_available'] and not self.quitting:
            self.request('GET', '/qr')
        else:
            self.qr_label.clear()
            self.qr_label.setText('Connected' if result['connected'] else 'Waiting for connection' if phase in {'starting', 'authenticated', 'pairing'} else 'Disconnected')

    def poll(self):
        process = self.companion.process
        if self.quitting:
            if not process or process.poll() is not None or time.monotonic() - self.quit_at > 20:
                self.cleanup()
                QApplication.instance().quit()
            return
        if not process or process.poll() is not None:
            self.service_failed()
            return
        self.request('GET', '/status')

    def hide_to_tray(self):
        self.hide() if self.tray else self.showMinimized()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()  # Only the user's manual Show/open action calls this.

    def closeEvent(self, event):
        if self.quitting:
            event.accept()
        elif self.tray:
            event.ignore()
            self.hide()
        else:
            event.ignore()
            self.quit()

    def quit(self):
        if self.quitting:
            return
        self.quitting, self.quit_at = True, time.monotonic()
        self.allow_qr = False
        self.connect_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.logout_button.setEnabled(False)
        self.status_label.setText('Stopping the connection and keeping the saved link…')
        if self.port and not self.cleaned:
            self.request('POST', '/shutdown')
            self.timer.start(200)
        else:
            self.cleanup()
            QApplication.instance().quit()

    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        self.timer.stop()
        if self.tray:
            self.tray.hide()
        try:
            self.companion.close()
        finally:
            self.reader.wait(3000)
