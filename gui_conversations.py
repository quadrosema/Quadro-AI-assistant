"""Persistent local conversations; live model wiring is the next stage."""
import sys
from PySide6.QtWidgets import QApplication, QMessageBox
from core.conversation_store import ConversationStore
from interfaces.gui_shell import ShellWindow


def main():
    app = QApplication(sys.argv)
    try:
        store = ConversationStore()
    except Exception as exc:
        QMessageBox.critical(None, 'Conversation storage unavailable',
                             f'Could not open saved conversations.\n{exc}')
        return 1
    try:
        window = ShellWindow(store=store)
        window.show()
        return app.exec()
    finally:
        store.close()


if __name__ == '__main__':
    sys.exit(main())
