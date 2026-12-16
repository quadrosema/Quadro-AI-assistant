import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from interfaces.gui_shell import ShellWindow


def test_custom_controls_and_bundled_font():
    app = QApplication.instance() or QApplication([])
    window = ShellWindow()
    window.show()
    app.processEvents()
    try:
        assert window.windowFlags() & Qt.WindowType.FramelessWindowHint
        assert 'Pixelify Sans' in QFontDatabase.families()
        QTest.mouseClick(window.title_bar.maximize, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert window.isMaximized()
        assert all(not grip.isVisible() for grip in window.grips.grips)
        QTest.mouseClick(window.title_bar.maximize, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert not window.isMaximized()
        assert all(grip.isVisible() for grip in window.grips.grips)
        QTest.mouseDClick(window.title_bar, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert window.isMaximized()
        QTest.mouseClick(window.title_bar.minimize, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert window.isMinimized()
        window.showNormal()
        app.processEvents()
        QTest.mouseClick(window.title_bar.close_button, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert not window.isVisible()
        assert not window.face_stage.face.timer.isActive()
    finally:
        window.close()


def test_face_scales_and_grips_cover_window_edges():
    app = QApplication.instance() or QApplication([])
    window = ShellWindow()
    window.show()
    try:
        window.resize(1600, 1100)
        app.processEvents()
        assert window.face_stage.face.width() >= 350
        window.resize(760, 620)
        app.processEvents()
        assert window.face_stage.face.width() == 144
        assert window.size().width() == 760
        for grip in window.grips.grips:
            assert window.rect().contains(grip.geometry())
        assert window.composer.isVisible()
    finally:
        window.close()
