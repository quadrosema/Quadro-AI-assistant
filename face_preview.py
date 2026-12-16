"""Standalone animation review: no model loading, credentials, or API calls."""
import sys
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QVBoxLayout, QWidget
from interfaces.animated_face import AnimatedFace, SpriteLibrary


def main():
    app = QApplication(sys.argv)
    library = SpriteLibrary()
    window = QWidget()
    window.setWindowTitle("Jarvis — animation review")
    window.setStyleSheet("QWidget { background: #101923; color: #dfebf5; } "
                         "QComboBox { padding: 8px; border: 1px solid #637f96; }")
    layout = QVBoxLayout(window)
    picker = QComboBox()
    for state in library.animations:
        picker.addItem(library.labels[state], state)
    face = AnimatedFace(library)
    detail = QLabel()

    def select(index):
        state = picker.itemData(index)
        face.set_state(state)
        animation = library.get_animation(state)
        detail.setText(f"{len(animation.frames)} frames · {sum(animation.durations_ms)} ms loop")

    picker.currentIndexChanged.connect(select)
    layout.addWidget(picker)
    layout.addWidget(face, 1)
    layout.addWidget(detail)
    index = picker.findData(library.default_state)
    picker.setCurrentIndex(max(index, 0))
    if picker.count():
        select(picker.currentIndex())
    window.resize(560, 630)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
