import asyncio
import builtins
import importlib.util
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pytest
from PySide6.QtWidgets import QApplication
from interfaces.voice_startup import load_voice


def resource():
    stopped = threading.Event()
    return SimpleNamespace(teardown=stopped.set, stopped=stopped)


@pytest.mark.asyncio
async def test_voice_loading_keeps_event_loop_alive_and_transfers_resources_once():
    entered, release = threading.Event(), threading.Event()
    output, mic = resource(), resource()
    def factory():
        entered.set(); assert release.wait(3)
        return output, mic
    task = asyncio.create_task(load_voice(timeout=2, factory=factory))
    assert await asyncio.to_thread(entered.wait, 1)
    ticks = []
    for _ in range(3):
        await asyncio.sleep(.005); ticks.append(True)
    assert ticks and not task.done()
    release.set()
    assert await task == (output, mic)
    assert not output.stopped.is_set() and not mic.stopped.is_set()


@pytest.mark.asyncio
async def test_timeout_does_not_wait_for_native_import_and_late_resources_are_disposed():
    release = threading.Event(); output, mic = resource(), resource()
    def factory():
        assert release.wait(3)
        return output, mic
    try:
        assert await asyncio.wait_for(load_voice(timeout=.02, factory=factory), .5) is None
    finally: release.set()
    assert await asyncio.to_thread(output.stopped.wait, 1)
    assert mic.stopped.is_set()


@pytest.mark.asyncio
async def test_cancellation_disposes_late_result_without_hanging_loop_shutdown():
    entered, release = threading.Event(), threading.Event()
    output, mic = resource(), resource()
    def factory():
        entered.set(); assert release.wait(3)
        return output, mic
    task = asyncio.create_task(load_voice(timeout=2, factory=factory))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
    finally: release.set()
    assert await asyncio.to_thread(output.stopped.wait, 1)
    assert mic.stopped.is_set()


@pytest.mark.asyncio
async def test_dependency_failure_is_optional_and_does_not_echo_native_payload(capsys):
    def factory(): raise ImportError('PRIVATE REMOTE TOKEN')
    assert await load_voice(factory=factory) is None
    output = capsys.readouterr().out
    assert 'ImportError' in output and 'text chat remains available' in output and 'PRIVATE' not in output


def test_importing_audio_output_does_not_import_kokoro_spacy_or_torch(monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'interfaces/audio_out.py'
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert name.split('.')[0] not in {'kokoro', 'spacy', 'torch'}, 'Optional voice dependency imported during startup'
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    spec = importlib.util.spec_from_file_location('audio_output_import_check', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.AudioOutput)


@pytest.mark.asyncio
@pytest.mark.parametrize('text_only,voice_result', [(True, None), (False, False), (False, True), (False, 'pending')])
async def test_chat_opens_before_voice_and_text_only_never_starts_loader(monkeypatch, tmp_path, text_only, voice_result):
    import gui_live
    import interfaces.gui_voice
    import interfaces.tray_controller
    from core.conversation_store import ConversationStore
    app = QApplication.instance() or QApplication([])
    order, created = [], []
    class Service:
        def subscribe(self): return asyncio.Queue()
        async def run(self): await asyncio.Event().wait()
    class Runtime:
        def __init__(self, config):
            self.agent_service = Service()
            self.audio_in = SimpleNamespace(start_listening=lambda: order.append('listen'))
            self.audio_out = object()
            created.append(self)
        async def setup(self, **kwargs):
            assert kwargs == {'gui': True, 'text_only': text_only}
            order.append('runtime')
        async def setup_voice(self):
            order.append('voice-load')
            if voice_result == 'pending': await asyncio.Event().wait()
            return voice_result
        async def teardown(self): order.append('teardown')
    class Voice:
        def __init__(self, *args): order.append('voice-connected')
        def refresh(self): pass
        async def shutdown(self): order.append('voice-stopped')
    class Tray:
        def __init__(self, window): self.window = window
        def start(self, **kwargs):
            order.append('chat-open')
            assert self.window.composer.editor.isEnabled()
            assert not self.window.composer.mic.isEnabled()
            assert 'voice-load' not in order
            async def check_and_close():
                for _ in range(10):
                    app.processEvents(); await asyncio.sleep(.005)
                assert self.window.composer.send.isEnabled()
                if voice_result is False:
                    assert 'could not load' in self.window.composer.mic.toolTip()
                self.window.close_event.set()
            self.close_task = asyncio.create_task(check_and_close())
        def dispose(self): self.window.close()
    monkeypatch.setitem(sys.modules, 'main', SimpleNamespace(JarvisRuntime=Runtime, AppConfig=lambda: object()))
    monkeypatch.setattr(gui_live, 'ConversationStore', lambda: ConversationStore(tmp_path / 'chat.sqlite3'))
    monkeypatch.setattr(interfaces.gui_voice, 'GuiVoice', Voice)
    monkeypatch.setattr(interfaces.tray_controller, 'TrayController', Tray)
    await asyncio.wait_for(gui_live.run(text_only=text_only), 2)
    assert order.index('chat-open') < order.index('teardown')
    assert ('voice-load' in order) is not text_only
    if voice_result is True:
        assert order.index('chat-open') < order.index('voice-connected')
        assert 'listen' in order and 'voice-stopped' in order


@pytest.mark.asyncio
async def test_runtime_voice_is_loaded_only_once_and_text_mode_skips_all_audio(monkeypatch):
    import main
    import interfaces.voice_startup
    runtime = main.JarvisRuntime(SimpleNamespace())
    runtime._running = True
    calls = []
    async def unavailable(**kwargs): calls.append(kwargs); return None
    monkeypatch.setattr(interfaces.voice_startup, 'load_voice', unavailable)
    assert not await runtime.setup_voice(timeout=.01)
    assert not await runtime.setup_voice(timeout=.01)
    assert len(calls) == 1 and runtime.audio_out is None and runtime.audio_in is None


@pytest.mark.asyncio
@pytest.mark.parametrize('text_only', [True, False])
async def test_real_gui_runtime_setup_defers_optional_audio_before_chat_creation(monkeypatch, text_only):
    import main
    from core.skill_registry import registry
    from unittest.mock import AsyncMock, MagicMock
    config = SimpleNamespace(validate=lambda: None, credentials_path='synthetic.json', project_id='test-project')
    runtime = main.JarvisRuntime(config)
    voice = AsyncMock(side_effect=AssertionError('Voice must wait until GUI chat is ready'))
    monkeypatch.setattr(runtime, 'setup_voice', voice)
    monkeypatch.setattr(main, 'Observer', lambda: object())
    monkeypatch.setattr(main, 'init_browser', AsyncMock())
    monkeypatch.setattr(main, 'AgentService', lambda *args: SimpleNamespace())
    monkeypatch.setattr(registry, 'scan_skills', lambda *args: None)
    monkeypatch.setattr(registry, 'get_skill_manifest', lambda: [])
    await runtime.setup(gui=True, text_only=text_only)
    assert runtime.audio_in is None and runtime.audio_out is None and runtime.agent_service
    voice.assert_not_called()
