import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import asyncio
import threading
from types import SimpleNamespace
from PySide6.QtWidgets import QApplication, QMessageBox
from langchain_core.messages import AIMessage
from core.agent_service import AgentService
from core.conversation_store import ConversationStore
from core.events import TurnResponse, TurnEnded, TurnStarted, TurnPhase
from interfaces.live_chat import LiveChatWindow
from interfaces.gui_voice import GuiVoice
from interfaces.audio_in import Recording


class Input:
    is_recording = False
    def set_callback(self, callback): self.callback = callback
    def start_recording(self):
        self.is_recording = True
        self.session = Recording(context=self.context_provider())
        self.session_callback(self.session, 'listening', '')
        return True
    def stop_recording(self):
        self.is_recording = False
        if self.session_callback:
            self.session_callback(self.session, 'transcribing', '')


class Output:
    def __init__(self):
        self.playback_callback = None
        self.calls = []
        self.active = 0
        self.maximum = 0
        self.release = asyncio.Event()
    def interrupt(self): self.release.set()
    async def speak(self, text):
        self.release.clear()
        self.active += 1
        self.maximum = max(self.maximum, self.active)
        self.calls.append(text)
        try:
            self.playback_callback('speaking', '')
            await self.release.wait()
        finally:
            self.active -= 1
            if self.playback_callback: self.playback_callback('finished', '')


async def pump(app, predicate):
    for _ in range(150):
        app.processEvents()
        if predicate(): return
        await asyncio.sleep(.005)
    assert predicate(), 'GUI condition did not become true'


def test_voice_result_after_chat_switch_and_playback_states(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    notices=[]
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: notices.append(args))
    class Graph:
        seen=[]
        async def astream(self, inputs, config):
            self.seen.append((inputs['goal'],inputs['session_id']))
            yield {'supervisor_node':{'next_agent':'research_agent'}}
            await asyncio.sleep(.02)
            yield {'supervisor_node':{'next_agent':'FINISH','messages':[AIMessage(content='Voice reply')]}}
        def get_state(self,config): return SimpleNamespace(values={})
    async def scenario():
        store=ConversationStore(tmp_path/'voice.sqlite3')
        a,b=store.create(),store.create()
        graph=Graph(); service=AgentService(graph,'legacy',asyncio.get_running_loop())
        window=LiveChatWindow(store,service,asyncio.Event())
        inp,out=Input(),Output()
        voice=GuiVoice(window,inp,out); window.voice=voice
        window.select_sample(a)
        window.composer.editor.setPlainText('Unsent draft')
        consumer=asyncio.create_task(window.consume()); dispatcher=asyncio.create_task(service.run())
        try:
            # Simulate the global hotkey's worker thread; never call widgets there.
            worker=threading.Thread(target=inp.start_recording); worker.start(); worker.join()
            await pump(app,lambda:bool(voice.sessions))
            assert 'Listening' in window.face_stage.status.text()
            window.select_sample(b)
            inp.stop_recording()
            await pump(app,lambda:'Transcribing' in window.face_stage.status.text())
            window.select_sample(a); window.delete_conversation()
            assert store.get(a) and notices
            window.select_sample(b)
            inp.session_callback(inp.session,'result','Hello from voice')
            inp.session_callback(inp.session,'finished','')
            await pump(app,lambda:window.face_stage.face.state=='working')
            assert window.composer.mic.isEnabled()
            await pump(app,lambda:voice.speaking and not window.pending)
            assert window.face_stage.face.state=='speaking'
            assert window.active_key==b
            assert store.messages(b)==[]
            assert [m['content'] for m in store.messages(a)]==['Hello from voice','Voice reply']
            assert graph.seen==[('Hello from voice','chat_'+a)]
            assert window.drafts[a]=='Unsent draft'
            out.release.set()
            await pump(app,lambda:window.face_stage.face.state=='idle')
            assert out.maximum==1
        finally:
            await voice.shutdown()
            consumer.cancel(); dispatcher.cancel()
            await asyncio.gather(consumer,dispatcher,return_exceptions=True)
            window.pending.clear(); window.close(); store.close()
    asyncio.run(scenario())


def test_voice_can_queue_without_losing_origin_and_close_suppresses_late_results(tmp_path):
    app=QApplication.instance() or QApplication([])
    async def scenario():
        store=ConversationStore(tmp_path/'queue.sqlite3'); a,b=store.create(),store.create()
        service=AgentService(None,'legacy',asyncio.get_running_loop())
        window=LiveChatWindow(store,service,asyncio.Event())
        inp,out=Input(),Output(); voice=GuiVoice(window,inp,out); window.voice=voice
        window.select_sample(a)
        try:
            window.submit_voice('First input',a)
            window.select_sample(b)
            window.submit_voice('Second input',b)
            assert list(window.pending.values())==[a,b]
            assert window.composer.mic.isEnabled()
            rid=next(iter(window.pending))
            window.handle_event(TurnResponse(rid,'First response',False))
            window.handle_event(TurnResponse(rid,'Duplicate',False))
            window.handle_event(TurnEnded(rid))
            await pump(app,lambda:len(out.calls)==1)
            voice.enqueue('Next response')
            out.release.set()
            await pump(app,lambda:len(out.calls)==2)
            assert out.maximum==1
            # A reply arriving during recording must not play into the mic.
            inp.start_recording()
            await pump(app,lambda:bool(voice.sessions))
            voice.enqueue('Wait until recording ends')
            for _ in range(4):
                app.processEvents()
                await asyncio.sleep(.01)
            assert len(out.calls)==2
            inp.stop_recording()
            inp.session_callback(inp.session,'finished','')
            await pump(app,lambda:len(out.calls)==3)
            session=Recording(context=a)
            await voice.shutdown()
            voice.on_recording(session,'result','Late transcript')
            assert [m['content'] for m in store.messages(a)]==['First input','First response']
            assert out.active==0
        finally:
            await voice.shutdown()
            window.pending.clear(); window.close(); store.close()
    asyncio.run(scenario())
