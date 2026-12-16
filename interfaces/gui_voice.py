"""Qt-thread bridge for recording sessions and serialized GUI speech playback."""
import asyncio
from core.reply_presentation import spoken_text
from PySide6.QtCore import QObject, Signal, Qt


class GuiVoice(QObject):
    recording_event = Signal(object, str, str)
    playback_event = Signal(str, str)

    def __init__(self, window, audio_in, audio_out):
        super().__init__(window)
        self.window, self.input, self.output = window, audio_in, audio_out
        self.closed = False
        self.finishing = False
        self.sessions = {}
        self.speaking = False
        self.synthesizing = False
        self.error = ''
        self.phase = 'thinking'
        self.queue = asyncio.Queue()
        self.generation = 0
        self.ready_to_speak = asyncio.Event()
        self.ready_to_speak.set()
        self.recording_event.connect(self.on_recording, Qt.ConnectionType.QueuedConnection)
        self.playback_event.connect(self.on_playback, Qt.ConnectionType.QueuedConnection)
        # Only a plain Python identifier is read by the microphone thread.
        # It never reads Qt widgets or writes conversation storage.
        audio_in.context_provider = lambda: window.active_key
        audio_in.session_callback = self.recording_event.emit
        audio_in.set_callback(None)
        audio_out.playback_callback = self.playback_event.emit
        window.composer.mic.clicked.connect(self.toggle)
        window.composer.mic.setAccessibleName('Start or stop voice recording')
        window.composer.mic.setToolTip('Click to start / stop. Or hold Ctrl+Shift from any application.')
        self.task = asyncio.create_task(self.speak_loop())
        self.refresh()

    def interrupt(self):
        self.generation += 1
        self.output.interrupt()
        while not self.queue.empty():
            self.queue.get_nowait()
        self.speaking = False

    def toggle(self):
        if self.finishing:
            return
        if self.input.is_recording:
            self.input.stop_recording()
        elif not self.input.start_recording():
            self.error = 'Could not start recording. Check the microphone or restart Jarvis.'
            self.refresh()

    def on_recording(self, session, state, text):
        if self.closed or session is None:
            return
        token = id(session)
        if state == 'listening':
            self.error = ''
            self.interrupt()
            self.sessions[token] = (session.context, state)
        elif state == 'transcribing':
            self.sessions[token] = (session.context, state)
        elif state == 'result':
            key = session.context
            if not key:
                self.error = 'Create a conversation before recording.'
            else:
                # Bind both the stored transcript and the graph session to the
                # conversation captured at recording START, not at completion.
                self.window.submit_voice(text, key)
        elif state == 'error':
            self.error = text
        elif state == 'finished':
            self.sessions.pop(token, None)
        self.refresh()

    def on_playback(self, state, detail):
        if self.closed:
            return
        self.speaking = state == 'speaking'
        if state == 'error':
            self.error = 'Speech playback failed: ' + detail
        self.refresh()

    def enqueue(self, text):
        text = spoken_text(text)
        if text and not self.finishing:
            self.queue.put_nowait((self.generation, text))

    async def speak_loop(self):
        while True:
            generation, text = await self.queue.get()
            await self.ready_to_speak.wait()
            if self.closed or generation != self.generation:
                continue
            self.synthesizing = True
            self.refresh()
            try:
                # Never overlap Kokoro calls; interruption does not abandon a
                # still-running native synthesis thread and start another one.
                await self.output.speak(text)
            except Exception as exc:
                self.error = 'Speech playback failed: ' + str(exc)
            finally:
                self.synthesizing = False
                self.speaking = False
                self.refresh()

    def refresh(self):
        if self.closed:
            return
        w = self.window
        if self.sessions:
            self.ready_to_speak.clear()
        else:
            self.ready_to_speak.set()
        listening = any(state == 'listening' for _, state in self.sessions.values())
        if listening:
            face, label = 'idle', 'Listening · click Stop or release Ctrl+Shift'
        elif self.sessions:
            face, label = 'thinking', 'Transcribing…'
        elif self.error:
            face, label = 'error', self.error
        elif self.speaking:
            face, label = 'speaking', 'Speaking'
        elif w.pending:
            face, label = self.phase, ('Working' if self.phase == 'working' else 'Thinking')
        elif self.synthesizing:
            face, label = 'thinking', 'Preparing speech…'
        else:
            face, label = 'idle', 'Ready'
        w.face_stage.face.set_state(face)
        w.face_stage.status.setText('▪  ' + label)
        w.composer.mic.setText('Stop' if listening else 'Mic')
        w.composer.mic.setEnabled(w.active_key is not None or listening)

    def protects(self, key):
        return any(context == key for context, _ in self.sessions.values())

    def begin_quit(self):
        self.finishing = True
        self.input.accept_recordings = False
        if self.input.is_recording:
            self.input.stop_recording()
        self.interrupt()

    def cancel_quit(self):
        self.finishing = False
        self.input.accept_recordings = True
        self.refresh()

    async def shutdown(self):
        self.closed = True
        self.input.accept_recordings = False
        self.input.session_callback = None
        self.input.context_provider = None
        self.input.set_callback(None)
        self.input.stop_recording()
        self.output.playback_callback = None
        self.interrupt()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
