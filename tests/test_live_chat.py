import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import asyncio
from types import SimpleNamespace
from PySide6.QtCore import Qt, QEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from PySide6.QtGui import QDesktopServices
from langchain_core.messages import AIMessage
from core.agent_service import AgentService, TurnRequest
from core.conversation_store import ConversationStore
from core.events import TurnResponse, TurnEnded
from interfaces.live_chat import LiveChatWindow
from interfaces.gui_shell import ConversationView, typing_units
from interfaces.gui_theme import load_theme


def test_live_reply_routes_to_original_chat(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    class Graph:
        seen = []
        async def astream(self, inputs, config):
            self.seen.append((inputs['session_id'], config['configurable']['thread_id']))
            yield {'supervisor_node': {'messages': [AIMessage(content='Reply for A')]}}
        def get_state(self, config):
            return SimpleNamespace(values={})

    async def scenario():
        store = ConversationStore(tmp_path / 'live.sqlite3')
        a, b = store.create(), store.create()
        graph = Graph()
        service = AgentService(graph, 'legacy', asyncio.get_running_loop())
        window = LiveChatWindow(store, service, asyncio.Event())
        window.select_sample(a)
        window.submit_sample('Hello A')
        rid = next(iter(window.pending))
        window.select_sample(b)
        consumer = asyncio.create_task(window.consume())
        dispatcher = asyncio.create_task(service.run())
        try:
            for _ in range(100):
                if not window.pending:
                    break
                await asyncio.sleep(.01)
            assert not window.pending
            assert window.active_key == b
            assert [m['content'] for m in store.messages(a)] == ['Hello A', 'Reply for A']
            assert store.messages(b) == []
            assert graph.seen == [('chat_' + a, 'chat_' + a)]
            # A duplicate/late response cannot insert a second reply.
            window.handle_event(TurnResponse(rid, 'Duplicate', False))
            assert len(store.messages(a)) == 2
            await service._process_turn(TurnRequest('legacy-id', 'Old client', 'terminal'))
            assert graph.seen[-1] == ('legacy', 'legacy')
        finally:
            consumer.cancel()
            dispatcher.cancel()
            await asyncio.gather(consumer, dispatcher, return_exceptions=True)
            window.close()
            store.close()
        reopened = ConversationStore(tmp_path / 'live.sqlite3')
        assert reopened.messages(a)[-1]['content'] == 'Reply for A'
        reopened.close()
    asyncio.run(scenario())


def test_pending_delete_and_graph_error(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    notices = []
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: notices.append(args))
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: notices.append(args))
    class BrokenGraph:
        async def astream(self, *args, **kwargs):
            raise RuntimeError('offline')
            yield
    async def scenario():
        store = ConversationStore(tmp_path / 'error.sqlite3')
        key = store.create()
        service = AgentService(BrokenGraph(), 'legacy', asyncio.get_running_loop())
        window = LiveChatWindow(store, service, asyncio.Event())
        window.select_sample(key)
        window.submit_sample('Hello')
        window.delete_conversation()
        assert store.get(key)
        consumer = asyncio.create_task(window.consume())
        dispatcher = asyncio.create_task(service.run())
        try:
            for _ in range(100):
                if not window.pending:
                    break
                await asyncio.sleep(.01)
            assert not window.pending
            assert window.composer.isEnabled()
            assert len(store.messages(key)) == 1
            assert store.messages(key)[0]['status'] == 'failed'
            assert 'offline' in store.messages(key)[0]['detail']
        finally:
            consumer.cancel()
            dispatcher.cancel()
            await asyncio.gather(consumer, dispatcher, return_exceptions=True)
            window.close()
            store.close()
    asyncio.run(scenario())


def test_reply_view_types_then_click_reveals_and_history_is_instant():
    app = QApplication.instance() or QApplication([])
    view = ConversationView(load_theme(), persistent=True)
    view.append('assistant', 'Hi. The <file> is ready, sir.')
    try:
        assert typing_units('a\u0301') == ['a\u0301']
        answer = 'Hi. The <file> is ready, sir.'
        view.animate_last_reply()
        body = view.typing_body
        assert body is not None and view.typing_timer.isActive()
        assert body.textFormat() == Qt.TextFormat.RichText
        assert 'color:#d8ad66' in body.text()
        view._advance_reply()  # H
        view._advance_reply()  # i
        view._advance_reply()  # .
        assert view.typing_timer.interval() == 110
        class Click:
            def button(self): return Qt.MouseButton.LeftButton
            def accept(self): pass
        body.mousePressEvent(Click())
        assert not view.typing_timer.isActive()
        assert body.textFormat() == Qt.TextFormat.PlainText
        assert body.text() == answer
    finally:
        view.finish_reply()
        view.close()
        view.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_source_buttons_keep_real_urls_through_reveal_copy_and_history(monkeypatch):
    app = QApplication.instance() or QApplication([])
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url.toString()) or True)
    view = ConversationView(load_theme(), persistent=True)
    raw = ('Source pages read; claims not independently confirmed.\n\nA model was released. '
           '[Here](https://example.test/story)\n\nA second finding. [Here](https://example.test/other)')
    try:
        view.append('assistant', raw)
        row = view.stack.itemAt(0).widget()
        body = row.bubble_parts[1]
        assert 'https://' not in body.text() and '[Here]' not in body.text()
        assert [b.text() for b in row.source_buttons] == ['Here', 'Here']
        row.source_buttons[1].click()
        assert opened == ['https://example.test/other']
        view.animate_last_reply(); view._advance_reply(); view.finish_reply()
        assert body.text() == body.full_text and 'https://' not in body.text()
        copy = next(b for b in row.findChildren(QPushButton) if b.text() == 'Copy')
        copy.click()
        assert app.clipboard().text() == raw
        view.display([('assistant', raw)])
        row = view.stack.itemAt(0).widget()
        assert len(row.source_buttons) == 2 and not view.typing_timer.isActive()
        assert row.source_buttons[0].toolTip() == 'https://example.test/story'
    finally:
        view.finish_reply(); view.close(); view.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete); app.processEvents()
