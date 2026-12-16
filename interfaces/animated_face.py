"""Config-driven sprite playback. Construct after QApplication on the GUI thread."""
import logging
from dataclasses import dataclass
from pathlib import Path

import yaml
from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

log = logging.getLogger(__name__)
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "moods.yaml"


@dataclass(frozen=True)
class Animation:
    frames: tuple[QPixmap, ...]
    durations_ms: tuple[int, ...]


class SpriteLibrary:
    def __init__(self, config_path=DEFAULT_CONFIG):
        self.config_path = Path(config_path)
        fallback = QPixmap(64, 64)
        fallback.fill(QColor("#244b70"))
        self.fallback = Animation((fallback,), (1000,))
        self.animations = {}
        self.labels = {}
        self.default_state = "idle"
        try:
            config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
            self.default_state = config.get("default", "idle")
            moods = config["states"]
            if not isinstance(moods, dict):
                raise ValueError("states must be a mapping")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as exc:
            log.warning("Cannot load moods config %s: %s", self.config_path, exc)
            moods = {self.default_state: {}}
        for state, spec in moods.items():
            self.labels[state] = str(spec.get("display", state)) if isinstance(spec, dict) else str(state)
            try:
                frames, durations = [], []
                for entry in spec["frames"]:
                    duration = entry["duration_ms"]
                    if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 2147483647:
                        raise ValueError("duration_ms must be a positive timer-safe integer")
                    path = self.config_path.parent / entry["file"]
                    pixmap = QPixmap(str(path))
                    if pixmap.isNull():
                        raise ValueError(f"Cannot decode frame: {path}")
                    if frames and pixmap.size() != frames[0].size():
                        raise ValueError("Frame dimensions differ")
                    frames.append(pixmap)
                    durations.append(duration)
                if not frames:
                    raise ValueError("Empty animation")
                self.animations[state] = Animation(tuple(frames), tuple(durations))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                log.warning("Sprite state %s uses fallback: %s", state, exc)
                self.animations[state] = self.fallback

    def get_animation(self, state):
        if state not in self.animations:
            log.warning("Unknown sprite state %s; using fallback", state)
        return self.animations.get(state, self.fallback)

    def get_frames(self, state):
        return list(self.get_animation(state).frames)

    def get_fps(self, state):
        """Average FPS for compatibility; playback uses exact per-frame durations."""
        animation = self.get_animation(state)
        return 1000 * len(animation.frames) / sum(animation.durations_ms)


class AnimatedFace(QWidget):
    def __init__(self, library, parent=None):
        super().__init__(parent)
        self.library = library
        self.state = None
        self.frame_index = 0
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self._advance)
        self.setMinimumSize(128, 128)
        self.set_state(library.default_state)

    def sizeHint(self):
        return QSize(512, 512)

    def set_state(self, state):
        if state == self.state:
            return
        self.timer.stop()
        self.state = state
        self.animation = self.library.get_animation(state)
        self.frame_index = 0
        self.update()
        self._schedule()

    def _schedule(self):
        if self.isVisible() and len(self.animation.frames) > 1:
            self.timer.start(self.animation.durations_ms[self.frame_index])

    def _advance(self):
        self.frame_index = (self.frame_index + 1) % len(self.animation.frames)
        self.update()
        self._schedule()

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        frame = self.animation.frames[self.frame_index]
        size = frame.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        target = QRect((self.width() - size.width()) // 2,
                       (self.height() - size.height()) // 2, size.width(), size.height())
        painter.drawPixmap(target, frame)
