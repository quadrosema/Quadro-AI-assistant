import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import asyncio
from types import SimpleNamespace
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
from interfaces.live_chat import LiveChatWindow
from interfaces.tray_controller import TrayController
from interfaces.single_instance import SingleInstance
from core.conversation_store import ConversationStore
from core.events import TurnEnded


class FakeTray(QObject):
    activated=Signal(object)
    def __init__(self,parent): super().__init__(parent); self.visible=False
    def setContextMenu(self,menu): self.menu=menu
    def setIcon(self,icon): self.icon=icon
    def setToolTip(self,text): self.tooltip=text
    def show(self): self.visible=True
    def hide(self): self.visible=False


def make_window(tmp_path):
    store=ConversationStore(tmp_path/'tray.sqlite3'); store.create()
    service=SimpleNamespace(subscribe=lambda:asyncio.Queue(), cancel_turn=lambda rid:None)
    return store,LiveChatWindow(store,service,asyncio.Event())


def cleanup(window,store,tray):
    tray.dispose(); window.tray_controller=None
    window.pending.clear(); window.unsaved_replies.clear()
    window.close(); store.close()


def test_hide_restore_animation_and_maximized_geometry(tmp_path):
    app=QApplication.instance() or QApplication([])
    store,window=make_window(tmp_path)
    tray=TrayController(window,tray_factory=FakeTray,available=True)
    try:
        tray.start()
        app.processEvents()
        window.showMaximized(); app.processEvents()
        window.close(); app.processEvents()
        assert not window.isVisible() and not window.close_event.is_set()
        assert not window.face_stage.face.timer.isActive()
        assert tray.timer.isActive() and tray.tray.visible
        index=tray.index; tray.advance()
        assert tray.index==(index+1)%len(tray.icons)
        tray.restore(); app.processEvents()
        assert window.isVisible() and window.isMaximized()
        window.showMinimized(); app.processEvents(); app.processEvents()
        assert not window.isVisible() and not window.close_event.is_set()
        tray.restore(); app.processEvents()
        assert window.isVisible() and window.isMaximized()
    finally: cleanup(window,store,tray)
    assert not tray.timer.isActive() and not tray.tray.visible


def test_hidden_start_and_no_tray_fallback(tmp_path):
    app=QApplication.instance() or QApplication([])
    store,window=make_window(tmp_path)
    tray=TrayController(window,tray_factory=FakeTray,available=True)
    try:
        tray.start(hidden=True); app.processEvents()
        assert not window.isVisible() and tray.tray.visible
    finally: cleanup(window,store,tray)
    store,window=make_window(tmp_path)
    tray=TrayController(window,available=False)
    try:
        tray.start(hidden=True); app.processEvents()
        assert window.isVisible()
        window.close()
        assert window.quitting
        window._finish_quit()
        assert window.close_event.is_set()
    finally: cleanup(window,store,tray)


def test_quit_waits_for_pending_turn_and_cancel_preserves_unsaved(tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    store,window=make_window(tmp_path)
    tray=TrayController(window,tray_factory=FakeTray,available=True)
    flags=[]
    window.voice=SimpleNamespace(begin_quit=lambda:flags.append('stop'),cancel_quit=lambda:flags.append('resume'),interrupt=lambda:None,refresh=lambda:None,sessions={},input=SimpleNamespace(is_recording=False))
    try:
        window.pending['turn']=window.active_key
        tray.request_quit()
        window._finish_quit()
        assert window.quitting and not window.close_event.is_set()
        assert flags==['stop'] and not window.composer.isEnabled()
        window.unsaved_replies['turn']=(window.active_key,'Keep this reply')
        monkeypatch.setattr(QMessageBox,'exec',lambda self:QMessageBox.StandardButton.Cancel)
        window.handle_event(TurnEnded('turn'))
        window._finish_quit()
        assert not window.quitting and not window.close_event.is_set()
        assert flags==['stop','resume'] and window.unsaved_replies
        monkeypatch.setattr(QMessageBox,'exec',lambda self:QMessageBox.StandardButton.Yes)
        tray.request_quit(); window._finish_quit()
        assert window.close_event.is_set()
    finally:
        window.voice=None
        cleanup(window,store,tray)


def test_duplicate_launch_activates_existing_owner(tmp_path):
    app=QApplication.instance() or QApplication([])
    first=SingleInstance(tmp_path)
    second=SingleInstance(tmp_path)
    activations=[]
    first.activated.connect(lambda:activations.append(True))
    try:
        assert first.acquire()
        assert not second.acquire()
        for _ in range(10): app.processEvents()
        assert activations
        first.release()
        assert second.acquire()
    finally:
        first.release(); second.release()


def test_quit_during_recording_preserves_last_turn(tmp_path):
    from core.agent_service import AgentService
    from langchain_core.messages import AIMessage
    from interfaces.gui_voice import GuiVoice
    from tests.test_gui_voice import Input, Output, pump
    app=QApplication.instance() or QApplication([])
    class Graph:
        async def astream(self,inputs,config):
            await asyncio.sleep(.02)
            yield {'supervisor_node':{'messages':[AIMessage(content='Final reply')]}}
        def get_state(self,config): return SimpleNamespace(values={})
    async def scenario():
        store=ConversationStore(tmp_path/'last-turn.sqlite3'); key=store.create()
        service=AgentService(Graph(),'legacy',asyncio.get_running_loop())
        window=LiveChatWindow(store,service,asyncio.Event())
        window.select_sample(key)
        inp,out=Input(),Output(); voice=GuiVoice(window,inp,out); window.voice=voice
        tray=TrayController(window,tray_factory=FakeTray,available=True)
        dispatcher=asyncio.create_task(service.run()); consumer=asyncio.create_task(window.consume())
        try:
            inp.start_recording()
            await pump(app,lambda:bool(voice.sessions))
            tray.request_quit()
            assert not inp.accept_recordings and not inp.is_recording
            window._finish_quit()
            assert not window.close_event.is_set()
            inp.session_callback(inp.session,'result','One final message')
            inp.session_callback(inp.session,'finished','')
            await pump(app,lambda:window.close_event.is_set())
            assert [m['content'] for m in store.messages(key)]==['One final message','Final reply']
            assert out.calls==[]
        finally:
            await voice.shutdown()
            dispatcher.cancel(); consumer.cancel()
            await asyncio.gather(dispatcher,consumer,return_exceptions=True)
            window.voice=None
            cleanup(window,store,tray)
    asyncio.run(scenario())
