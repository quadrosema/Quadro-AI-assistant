"""Launch the isolated visual shell; no cloud, microphone, or persistence."""
import sys
from PySide6.QtWidgets import QApplication
from interfaces.gui_shell import ShellWindow


def main():
    app = QApplication(sys.argv)
    window = ShellWindow()
    window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
