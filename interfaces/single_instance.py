"""Per-user, per-checkout GUI ownership and local window activation."""
import hashlib
from pathlib import Path
from PySide6.QtCore import QObject, Signal, QLockFile, QStandardPaths
from PySide6.QtNetwork import QLocalServer, QLocalSocket


class SingleInstance(QObject):
    activated = Signal()

    def __init__(self, root, parent=None):
        super().__init__(parent)
        identity = str(Path(root).resolve()).casefold() + '|' + str(Path.home())
        self.name = 'jarvis-gui-' + hashlib.sha256(identity.encode()).hexdigest()[:24]
        temp = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.TempLocation))
        self.lock = QLockFile(str(temp / (self.name + '.lock')))
        self.lock.setStaleLockTime(0)  # live long-running instances are never age-expired
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._connected)
        self.owned = False

    def acquire(self, *, activate_existing=True):
        if self.lock.tryLock(0):
            self.owned = True
            # Only the lock owner may remove an endpoint left by a dead process.
            QLocalServer.removeServer(self.name)
            if not self.server.listen(self.name):
                self.release()
                raise RuntimeError('Could not create Jarvis activation endpoint.')
            return True
        if self.lock.error() != QLockFile.LockError.LockFailedError:
            raise RuntimeError('Could not create Jarvis instance lock.')
        if not activate_existing:
            return False
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if socket.waitForConnected(1500):
            socket.write(b'open\n')
            socket.waitForBytesWritten(500)
            socket.disconnectFromServer()
        else:
            print('Jarvis is already starting or running. Wait for its tray icon.')
        return False

    def _connected(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            # Connecting is itself the activation request: no arbitrary commands.
            self.activated.emit()
            socket.abort()
            socket.deleteLater()

    def release(self):
        if self.owned:
            self.server.close()
            self.lock.unlock()
            self.owned = False
