"""Themed title bar and Qt-native move/resize operations for the preview window."""
from PySide6.QtCore import Qt, QRect
from PySide6.QtWidgets import QWidget, QHBoxLayout, QPushButton


class TitleBar(QWidget):
    def __init__(self, window):
        super().__init__()
        self.owner = window
        self.setObjectName('Header')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.bar = QHBoxLayout(self)
        self.bar.setContentsMargins(12, 8, 8, 8)

    def add_controls(self):
        self.minimize = QPushButton('_')
        self.maximize = QPushButton('[]')
        self.close_button = QPushButton('X')
        self.close_button.setObjectName('WindowClose')
        for button, text, callback in (
            (self.minimize, 'Minimize', self.owner.showMinimized),
            (self.maximize, 'Maximize or restore', self.toggle_maximized),
            (self.close_button, 'Close preview', self.owner.close),
        ):
            button.setFixedSize(46, 38)
            button.setAccessibleName(text)
            button.setToolTip(text)
            button.clicked.connect(callback)
            self.bar.addWidget(button)

    def toggle_maximized(self):
        if self.owner.isMaximized():
            self.owner.showNormal()
        else:
            self.owner.showMaximized()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.owner.windowHandle():
            self.owner.windowHandle().startSystemMove()
            event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_maximized()
            event.accept()


class ResizeGrip(QWidget):
    def __init__(self, window, edges, cursor):
        super().__init__(window)
        self.edges = edges
        self.setCursor(cursor)
        self.setToolTip('Resize window')

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemResize(self.edges)
            event.accept()


class WindowGrips:
    def __init__(self, window):
        self.window = window
        E, C = Qt.Edge, Qt.CursorShape
        self.grips = [ResizeGrip(window, edges, cursor) for edges, cursor in (
            (E.LeftEdge, C.SizeHorCursor), (E.RightEdge, C.SizeHorCursor),
            (E.TopEdge, C.SizeVerCursor), (E.BottomEdge, C.SizeVerCursor),
            (E.TopEdge | E.LeftEdge, C.SizeFDiagCursor),
            (E.TopEdge | E.RightEdge, C.SizeBDiagCursor),
            (E.BottomEdge | E.LeftEdge, C.SizeBDiagCursor),
            (E.BottomEdge | E.RightEdge, C.SizeFDiagCursor),
        )]

    def update(self):
        w, h, g = self.window.width(), self.window.height(), 6
        rectangles = [(0,g,g,h-2*g),(w-g,g,g,h-2*g),(g,0,w-2*g,g),
                      (g,h-g,w-2*g,g),(0,0,g,g),(w-g,0,g,g),
                      (0,h-g,g,g),(w-g,h-g,g,g)]
        for grip, rect in zip(self.grips, rectangles):
            grip.setGeometry(QRect(*rect))
            grip.setVisible(not self.window.isMaximized())
            grip.raise_()
