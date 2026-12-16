import asyncio
import threading
from types import SimpleNamespace
import numpy as np
from interfaces.audio_in import AudioInput
from tests.test_audio_input import wait_for


def test_recording_context_survives_transcription_and_reports_completion():
    opened, release, infer, finish = [threading.Event() for _ in range(4)]
    events=[]; current=['chat-a']
    class Stream:
        def __enter__(self): opened.set(); return self
        def read(self,n):
            assert release.wait(2)
            return np.ones(n,dtype=np.int16),False
        def __exit__(self,*_): pass
    def transcribe(*args,**kwargs):
        infer.set(); assert finish.wait(2)
        return [SimpleNamespace(text='Hello')],None
    audio=AudioInput(model=SimpleNamespace(transcribe=transcribe),stream_factory=lambda **_:Stream(),vad=SimpleNamespace(is_speech=lambda *_:True),language='en')
    audio.context_provider=lambda:current[0]
    audio.session_callback=lambda session,state,text:events.append((session.context,state,text))
    try:
        audio.start_recording(); assert opened.wait(1)
        audio.stop_recording(); release.set(); assert infer.wait(1)
        current[0]='chat-b'; finish.set()
        wait_for(lambda:any(e[1]=='finished' for e in events))
        assert [e[1] for e in events]==['listening','transcribing','result','finished']
        assert all(e[0]=='chat-a' for e in events)
        assert events[2][2]=='Hello'
    finally:
        release.set(); finish.set(); audio.teardown()


def test_capture_error_reaches_gui_and_finishes_session():
    events=[]
    def broken(**kwargs): raise OSError('No microphone')
    audio=AudioInput(model=object(),stream_factory=broken,vad=object())
    audio.session_callback=lambda session,state,text:events.append((state,text))
    try:
        audio.start_recording()
        wait_for(lambda:any(e[0]=='finished' for e in events))
        assert events[0][0]=='listening'
        assert any(state=='error' and 'No microphone' in text for state,text in events)
        assert not audio.is_recording
    finally: audio.teardown()


def test_playback_notifications_follow_actual_audio(monkeypatch):
    from interfaces import audio_out as module
    audio=module.AudioOutput.__new__(module.AudioOutput)
    audio.pipeline=lambda *args,**kwargs:iter([('','',np.ones(20,dtype=np.float32))])
    audio.blended_voice=None; audio.speed=1; audio.sample_rate=24000
    audio._is_interrupted=False
    events=[]
    audio.playback_callback=lambda state,text:events.append(state)
    monkeypatch.setattr(module.sd,'play',lambda *args,**kwargs:events.append('audio-start'))
    monkeypatch.setattr(module.sd,'get_stream',lambda:SimpleNamespace(active=False))
    asyncio.run(audio.speak('Hello'))
    assert events==['audio-start','speaking','finished']
    def fail(*args,**kwargs): raise OSError('Speaker unavailable')
    monkeypatch.setattr(module.sd,'play',fail)
    events.clear()
    asyncio.run(audio.speak('Hello'))
    assert events==['error','finished']


def test_actual_synthesizer_never_receives_source_urls_or_duplicated_reference_lists(monkeypatch):
    from interfaces import audio_out as module
    audio=module.AudioOutput.__new__(module.AudioOutput)
    seen=[]
    def pipeline(text, **kwargs):
        seen.append(text)
        return iter([('','',np.ones(20,dtype=np.float32))])
    audio.pipeline=pipeline; audio.blended_voice=None; audio.speed=1; audio.sample_rate=24000
    audio._is_interrupted=False; audio.playback_callback=None
    monkeypatch.setattr(module.sd,'play',lambda *args,**kwargs:None)
    monkeypatch.setattr(module.sd,'get_stream',lambda:SimpleNamespace(active=False))
    asyncio.run(audio.speak('Unverified preview: a model was announced. [Here](https://example.test/story)\n\nI opened Notepad.'))
    assert seen == ['Unverified preview: a model was announced. I opened Notepad.']
