import threading
import time
import sys
from types import SimpleNamespace
import numpy as np
from interfaces.audio_in import AudioInput


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline, 'worker did not reach expected state'
        time.sleep(.005)


def make_audio(model, factory, **kwargs):
    return AudioInput(model=model, stream_factory=factory,
                      vad=SimpleNamespace(is_speech=lambda *_: True),
                      language='en', **kwargs)


def test_rapid_release_repress_keeps_frames_separate():
    opened = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    active = []
    observed = []
    delivered = []
    class Stream:
        def __init__(self, index):
            self.index = index
        def __enter__(self):
            assert not active, 'two streams opened concurrently'
            active.append(self.index)
            opened[self.index].set()
            return self
        def read(self, n):
            assert release[self.index].wait(2)
            return np.full(n, self.index + 1, dtype=np.int16), False
        def __exit__(self, *_):
            active.clear()
    created = []
    def factory(**kwargs):
        index = len(created)
        created.append(index)
        return Stream(index)
    def transcribe(samples, **kwargs):
        observed.append(set(np.round(samples * 32768).astype(int)))
        return [SimpleNamespace(text=str(len(observed)))], None
    audio = make_audio(SimpleNamespace(transcribe=transcribe), factory)
    audio.set_callback(delivered.append)
    try:
        assert audio.start_recording()
        assert opened[0].wait(1)
        audio.stop_recording()
        assert audio.start_recording()
        release[0].set()
        assert opened[1].wait(1)
        audio.stop_recording()
        release[1].set()
        wait_for(lambda: len(delivered) == 2)
        assert observed == [{1}, {2}]
        assert delivered == ['1', '2']
    finally:
        for event in release:
            event.set()
        audio.teardown()


def test_timeout_does_not_start_overlapping_inference_or_deliver_late_result():
    entered, release = threading.Event(), threading.Event()
    calls, delivered = [], []
    def transcribe(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return [SimpleNamespace(text='late')], None
    audio = make_audio(SimpleNamespace(transcribe=transcribe), lambda **_: None,
                       transcription_timeout=.03)
    audio.set_callback(delivered.append)
    try:
        audio._transcriptions.put(b'\x01\x00' * 480)
        assert entered.wait(1)
        audio._transcriptions.put(b'\x02\x00' * 480)
        wait_for(audio._transcription_failed.is_set)
        assert not audio.start_recording()
        release.set()
        wait_for(lambda: audio._transcriptions.unfinished_tasks == 0)
        assert calls == [1]
        assert not delivered
    finally:
        release.set()
        audio.teardown()


def test_shutdown_suppresses_inflight_callback_and_stops_new_recording():
    entered, release = threading.Event(), threading.Event()
    delivered = []
    def transcribe(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return [SimpleNamespace(text='after shutdown')], None
    audio = make_audio(SimpleNamespace(transcribe=transcribe), lambda **_: None)
    audio.set_callback(delivered.append)
    try:
        audio._transcriptions.put(b'\x01\x00' * 480)
        assert entered.wait(1)
        audio.teardown()
        assert not audio.start_recording()
        release.set()
        wait_for(lambda: not audio._workers[1].is_alive())
        assert not delivered
    finally:
        release.set()
        audio.teardown()


def test_microphone_failure_does_not_leave_recording_active():
    calls = []
    def factory(**kwargs):
        calls.append(1)
        raise OSError('device disconnected')
    audio = make_audio(object(), factory)
    try:
        assert audio.start_recording()
        wait_for(lambda: len(calls) == 1 and not audio.is_recording)
        assert audio.start_recording()
        wait_for(lambda: len(calls) == 2 and not audio.is_recording)
    finally:
        audio.teardown()


def test_modifier_sides_and_repeat_do_not_split_recording(monkeypatch):
    class Listener:
        def __init__(self, on_press, on_release):
            self.press, self.release = on_press, on_release
        def start(self):
            pass
        def stop(self):
            pass
    key = SimpleNamespace(ctrl_l='cl', ctrl_r='cr', shift_l='sl', shift_r='sr')
    monkeypatch.setitem(sys.modules, 'pynput', SimpleNamespace(keyboard=SimpleNamespace(Key=key, Listener=Listener)))
    audio = make_audio(object(), lambda **_: None)
    starts, stops = [], []
    monkeypatch.setattr(audio, 'start_recording', lambda: starts.append(1))
    monkeypatch.setattr(audio, 'stop_recording', lambda: stops.append(1))
    try:
        audio.start_listening()
        listener = audio.listener
        for pressed in ['cl', 'sl', 'sl', 'cr']:
            listener.press(pressed)
        listener.release('cl')
        assert starts == [1] and not stops
        listener.release('cr')
        assert stops == [1]
    finally:
        audio.teardown()


def test_capture_preserves_quiet_frames_and_timing():
    third_read, release = threading.Event(), threading.Event()
    observed = []

    class Stream:
        count = 0

        def __enter__(self):
            return self

        def read(self, n):
            self.count += 1
            if self.count == 3:
                third_read.set()
            if self.count > 3:
                assert release.wait(2)
            value = {1: 1, 2: 2}.get(self.count, 0)
            return np.full(n, value, dtype=np.int16), False

        def __exit__(self, *_):
            pass

    def transcribe(samples, **kwargs):
        observed.append(np.round(samples[:1440] * 32768).astype(int).tolist())
        return [SimpleNamespace(text='heard')], None

    audio = AudioInput(
        model=SimpleNamespace(transcribe=transcribe),
        stream_factory=lambda **_: Stream(),
        vad=SimpleNamespace(is_speech=lambda data, _: data[0] == 2),
        language='en',
    )
    try:
        assert audio.start_recording()
        assert third_read.wait(1)
        audio.stop_recording()
        release.set()
        wait_for(lambda: bool(observed))
        assert observed[0] == [1] * 480 + [2] * 480 + [0] * 480
    finally:
        release.set()
        audio.teardown()


def test_language_auto_detection_and_preference(monkeypatch):
    seen, detections = [], []

    def detect_language(*, audio):
        detections.append(len(audio))
        return 'sv', .50, [('sv', .50), ('en', .35), ('ar', .10), ('es', .03), ('fr', .02)]

    def transcribe(samples, **kwargs):
        seen.append(kwargs['language'])
        return [SimpleNamespace(text='مرحبا')], None

    monkeypatch.setenv('JARVIS_STT_LANGUAGE', 'auto')
    auto = AudioInput(model=SimpleNamespace(transcribe=transcribe, detect_language=detect_language),
                      stream_factory=lambda **_: None, vad=object())
    monkeypatch.setenv('JARVIS_STT_LANGUAGE', 'ar')
    arabic = AudioInput(model=SimpleNamespace(transcribe=transcribe, detect_language=detect_language),
                        stream_factory=lambda **_: None, vad=object())
    try:
        auto._transcribe(b'\x01\x00' * 480)
        arabic._transcribe(b'\x01\x00' * 480)
        assert seen == ['en', 'ar']
        assert detections == [480]
    finally:
        auto.teardown()
        arabic.teardown()


def test_low_confidence_language_is_not_sent_to_jarvis(monkeypatch):
    monkeypatch.setenv('JARVIS_STT_LANGUAGE', 'auto')
    calls, events = [], []
    model = SimpleNamespace(
        detect_language=lambda **_: ('ko', .90, [('ko', .90), ('en', .04), ('ar', .03),
                                                 ('es', .02), ('fr', .01)]),
        transcribe=lambda *args, **kwargs: calls.append(1),
    )
    audio = AudioInput(model=model, stream_factory=lambda **_: None, vad=object())
    audio.session_callback = lambda session, state, text: events.append((state, text))
    try:
        audio._transcribe(b'\x01\x00' * 480, object())
        assert not calls
        assert [state for state, _ in events] == ['error', 'finished']
        assert 'Please repeat' in events[0][1]
    finally:
        audio.teardown()


def test_four_allowed_languages(monkeypatch):
    monkeypatch.setenv('JARVIS_STT_LANGUAGE', 'auto')
    for code in ('en', 'ar', 'es', 'fr'):
        seen = []
        model = SimpleNamespace(
            detect_language=lambda *, code=code, **_: (code, .85, [(code, .85)]),
            transcribe=lambda *_, **kwargs: (seen.append(kwargs['language']) or
                                              [SimpleNamespace(text='ok')], None),
        )
        audio = AudioInput(model=model, stream_factory=lambda **_: None, vad=object())
        try:
            audio._transcribe(b'\x01\x00' * 480)
            assert seen == [code]
        finally:
            audio.teardown()
