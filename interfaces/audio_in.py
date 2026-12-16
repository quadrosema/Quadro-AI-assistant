"""Push-to-talk with isolated recordings and single-owner microphone/inference."""
import os
import queue
import threading
import time
from dataclasses import dataclass, field
import numpy as np


@dataclass
class Recording:
    context: object = None
    stop: threading.Event = field(default_factory=threading.Event)
    frames: list = field(default_factory=list)
    saw_speech: bool = False


class AudioInput:
    def __init__(self, *, model=None, stream_factory=None, vad=None,
                 transcription_timeout=15.0, language=None):
        configured_languages = os.getenv('JARVIS_STT_LANGUAGES', 'en,ar,es,fr')
        self.allowed_languages = tuple(
            code.strip().lower() for code in configured_languages.split(',') if code.strip()
        )
        if not self.allowed_languages:
            raise ValueError('JARVIS_STT_LANGUAGES must contain at least one language code')
        preferred_language = language if language is not None else os.getenv('JARVIS_STT_LANGUAGE', 'auto')
        preferred_language = preferred_language.strip().lower()
        self.language = None if preferred_language in ('', 'auto') else preferred_language
        if self.language is not None and self.language not in self.allowed_languages:
            raise ValueError(f'STT language {self.language!r} is not in {self.allowed_languages}')
        if model is None:
            import torch
            from faster_whisper import WhisperModel
            device = 'cuda' if torch.cuda.is_available() else 'cpu'
            compute_type = 'float16' if device == 'cuda' else 'int8'
            model = WhisperModel('small', device=device, compute_type=compute_type)
            print(f'[AudioIn] Whisper loaded on {device} ({compute_type}).')
        if stream_factory is None:
            import sounddevice as sd
            stream_factory = sd.InputStream
        if vad is None:
            import webrtcvad
            vad = webrtcvad.Vad(2)
        self.model, self.vad = model, vad
        self._stream_factory = stream_factory
        self.sample_rate = 16000
        self.frame_duration_ms = 30
        self.frame_size = 480
        self.accept_recordings = True
        self.callback = None
        self.context_provider = None
        self.session_callback = None
        self.listener = None
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._transcription_failed = threading.Event()
        self._timeout = transcription_timeout
        self._active = None
        self._keys = set()
        self._hotkey_active = False
        self._captures = queue.Queue(maxsize=4)
        self._transcriptions = queue.Queue(maxsize=4)
        self._workers = [
            threading.Thread(target=self._capture_loop, name='jarvis-capture', daemon=True),
            threading.Thread(target=self._transcription_loop, name='jarvis-transcribe', daemon=True),
        ]
        for worker in self._workers:
            worker.start()

    @property
    def is_recording(self):
        with self._lock:
            return self._active is not None

    def set_callback(self, fn):
        with self._lock:
            self.callback = fn

    def _notify(self, session, state, text=""):
        if self.session_callback and not self._shutdown.is_set():
            self.session_callback(session, state, text)

    def start_recording(self):
        with self._lock:
            if not self.accept_recordings or self._shutdown.is_set() or self._active is not None:
                return False
            if self._transcription_failed.is_set():
                print('[AudioIn] Transcription timed out; restart Jarvis before recording again.')
                return False
            session = Recording(context=self.context_provider() if self.context_provider else None)
            try:
                self._captures.put_nowait(session)
            except queue.Full:
                print('[AudioIn] Recording queue is full; please try again.')
                return False
            self._active = session
            self._notify(session, "listening")
            return True

    def stop_recording(self):
        with self._lock:
            if self._active is not None:
                self._notify(self._active, "transcribing")
                self._active.stop.set()
                self._active = None

    def start_listening(self):
        from pynput import keyboard
        with self._lock:
            if self.listener is not None or self._shutdown.is_set():
                return
            controls = {keyboard.Key.ctrl_l, keyboard.Key.ctrl_r}
            shifts = {keyboard.Key.shift_l, keyboard.Key.shift_r}

            def update(key, pressed):
                with self._lock:
                    if self._shutdown.is_set():
                        return
                    if pressed:
                        self._keys.add(key)
                    else:
                        self._keys.discard(key)
                    active = bool(self._keys & controls and self._keys & shifts)
                    if active and not self._hotkey_active:
                        self.start_recording()
                    elif not active and self._hotkey_active:
                        self.stop_recording()
                    self._hotkey_active = active

            self.listener = keyboard.Listener(on_press=lambda key: update(key, True),
                                              on_release=lambda key: update(key, False))
            self.listener.start()

    def _capture_loop(self):
        while not self._shutdown.is_set():
            try:
                session = self._captures.get(timeout=.1)
            except queue.Empty:
                continue
            queued = False
            try:
                with self._lock:
                    skip = session.stop.is_set() or self._shutdown.is_set()
                if skip:
                    continue
                with self._stream_factory(samplerate=self.sample_rate, channels=1, dtype='int16') as stream:
                    while not session.stop.is_set() and not self._shutdown.is_set():
                        frame, _ = stream.read(self.frame_size)
                        data = frame.tobytes()
                        # Keep the original timing and quiet consonants. VAD only
                        # decides whether the recording contains speech at all.
                        session.frames.append(data)
                        if frame.any():
                            if self.vad.is_speech(data, self.sample_rate):
                                session.saw_speech = True
                if session.saw_speech and not self._shutdown.is_set() and not self._transcription_failed.is_set():
                    try:
                        self._transcriptions.put_nowait((b''.join(session.frames), session))
                        queued = True
                    except queue.Full:
                        print('[AudioIn] Transcription queue is full; recording discarded. Please repeat.')
                        self._notify(session, 'error', 'Voice queue is full. Please repeat.')
            except Exception as exc:
                print(f'[AudioIn] Microphone capture failed: {exc}. Release and press Ctrl+Shift to retry.')
                self._notify(session, 'error', f'Microphone failed: {exc}')
            finally:
                with self._lock:
                    if self._active is session:
                        self._active = None
                if not queued:
                    self._notify(session, 'finished')
                self._captures.task_done()

    def _transcription_loop(self):
        while not self._shutdown.is_set():
            try:
                data = self._transcriptions.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                if self._shutdown.is_set() or self._transcription_failed.is_set():
                    if isinstance(data, tuple):
                        self._notify(data[1], 'error', 'Voice input timed out; restart Jarvis.')
                        self._notify(data[1], 'finished')
                    continue
                if isinstance(data, tuple):
                    self._transcribe(*data)
                else:
                    self._transcribe(data)
            finally:
                self._transcriptions.task_done()

    def _transcribe(self, data, session=None):
        audio = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        expired = threading.Event()
        finished = threading.Event()
        def on_timeout():
            with self._lock:
                if finished.is_set() or self._shutdown.is_set():
                    return
                expired.set()
                self._notify(session, 'error', 'Transcription timed out. Restart Jarvis to recover voice input.')
                self._notify(session, 'finished')
                self._transcription_failed.set()
                print('[AudioIn] Transcription exceeded its time limit. Late results are discarded; restart Jarvis to recover voice input.')
        timer = threading.Timer(self._timeout, on_timeout)
        timer.daemon = True
        deadline = time.monotonic() + self._timeout
        timer.start()
        try:
            language = self._select_language(audio)
            if language is None:
                message = 'Could not confidently identify English, Arabic, Spanish, or French. Please repeat.'
                print(f'[AudioIn] {message}')
                self._notify(session, 'error', message)
                return
            segments, _ = self.model.transcribe(audio, language=language, beam_size=5)
            text = ' '.join(segment.text for segment in segments).strip()
            with self._lock:
                if time.monotonic() >= deadline:
                    on_timeout()
                finished.set()
                if not expired.is_set() and not self._shutdown.is_set() and text:
                    print(f'[AudioIn] Transcribed: {text}')
                    if self.session_callback:
                        self._notify(session, 'result', text)
                    elif self.callback:
                        self.callback(text)
        except Exception as exc:
            print(f'[AudioIn] Transcription failed: {exc}')
            self._notify(session, 'error', f'Transcription failed: {exc}')
        finally:
            with self._lock:
                finished.set()
            timer.cancel()
            self._notify(session, 'finished')

    def _select_language(self, audio):
        if self.language is not None:
            return self.language
        detected, top_score, probabilities = self.model.detect_language(audio=audio)
        scores = dict(probabilities)
        selected = max(self.allowed_languages, key=lambda code: scores.get(code, 0.0))
        selected_score = scores.get(selected, 0.0)
        print(f'[AudioIn] Language: detected={detected} ({top_score:.2f}), '
              f'allowed={selected} ({selected_score:.2f})')
        # A weak allowed-language score is not a safe basis for an OS command.
        # When another language dominates, ask for a repeat instead of guessing.
        if selected_score < 0.25 or (
            detected not in self.allowed_languages and selected_score < top_score * 0.5
        ):
            return None
        return selected

    def teardown(self):
        with self._lock:
            self._shutdown.set()
            self.stop_recording()
            self.callback = None
            self.session_callback = None
            self.context_provider = None
            self._keys.clear()
        if self.listener:
            self.listener.stop()
        for pending in (self._captures, self._transcriptions):
            while True:
                try:
                    pending.get_nowait()
                    pending.task_done()
                except queue.Empty:
                    break
        # Native microphone/inference calls cannot safely be killed in a thread.
        # Workers are daemon threads; shutdown never waits indefinitely for them.
        for worker in self._workers:
            if worker is not threading.current_thread():
                worker.join(timeout=.2)
        print('[AudioIn] Shutdown.')
