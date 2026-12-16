import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import yaml
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from interfaces.animated_face import AnimatedFace, SpriteLibrary


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_approved_assets_and_timings(app):
    library = SpriteLibrary()
    expected = {"idle": (8, 3780), "thinking": (7, 3220),
                "speaking": (7, 880), "working": (9, 1340), "error": (8, 2810)}
    assert set(library.animations) == set(expected)
    for state, (count, total) in expected.items():
        animation = library.get_animation(state)
        assert animation is not library.fallback
        assert len(animation.frames) == count
        assert sum(animation.durations_ms) == total
        assert all(frame.width() == 512 and frame.height() == 512 for frame in animation.frames)


def test_config_only_extra_state_and_invalid_assets(app, tmp_path):
    image = tmp_path / "frame.png"
    SpriteLibrary().get_frames("idle")[0].save(str(image))
    states = {
        "sixth": {"frames": [{"file": "frame.png", "duration_ms": 35}]},
        "missing": {"frames": [{"file": "absent.png", "duration_ms": 35}]},
        "invalid": {"frames": [{"file": "frame.png", "duration_ms": 0}]},
    }
    path = tmp_path / "moods.yaml"
    path.write_text(yaml.safe_dump({"default": "sixth", "states": states}))
    library = SpriteLibrary(path)
    assert library.get_animation("sixth") is not library.fallback
    assert library.get_animation("sixth").durations_ms == (35,)
    for state in ("missing", "invalid", "unknown"):
        assert library.get_animation(state) is library.fallback
    assert SpriteLibrary(tmp_path / "missing.yaml").get_frames("idle")


def test_timer_loop_switch_and_hide(app, tmp_path):
    from interfaces.animated_face import Animation
    library = SpriteLibrary()
    # A short sequence makes an actual Qt event-loop check inexpensive.
    library.animations["quick"] = Animation(tuple(library.get_frames("idle")[:2]), (25, 40))
    face = AnimatedFace(library)
    face.set_state("quick")
    observed = []
    face.timer.timeout.connect(lambda: observed.append(face.frame_index))
    face.show()
    try:
        for _ in range(150):
            QTest.qWait(10)
            if len(observed) >= 4:
                break
        assert observed[:4] == [1, 0, 1, 0]
        face.set_state("thinking")
        assert face.frame_index == 0
        assert face.timer.interval() == 900
        face.set_state("unknown")
        assert len(face.animation.frames) == 1
        assert not face.timer.isActive()
        face.set_state("quick")
        face.hide()
        assert not face.timer.isActive()
    finally:
        face.close()
