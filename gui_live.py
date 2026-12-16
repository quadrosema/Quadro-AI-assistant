"""Live voice/chat window with an optional hidden launch and tray lifecycle."""
import asyncio
import sys
import argparse
from pathlib import Path
import qasync
from PySide6.QtWidgets import QApplication
from core.conversation_store import ConversationStore
from core.conversation_context import context_for_turn
from interfaces.live_chat import LiveChatWindow


async def run(*, hidden=False, instance=None, text_only=False):
    from main import JarvisRuntime, AppConfig
    runtime = JarvisRuntime(AppConfig())
    store = ConversationStore()
    store.recover_interrupted()
    consumer = None
    voice = None
    voice_task = None
    tray = None
    activation_requested = False

    def activate():
        nonlocal activation_requested
        activation_requested = True
        if tray:
            tray.restore()

    if instance:
        instance.activated.connect(activate)
    try:
        await runtime.setup(gui=True, text_only=text_only)
        async def load_conversation_context(session_id, request_id, goal):
            if not session_id.startswith('chat_'):
                return ''
            return await context_for_turn(store, session_id[5:], request_id, goal)
        runtime.agent_service.conversation_context_provider = load_conversation_context
        from core.attachment_context import providers
        (runtime.agent_service.attachment_catalog_provider,
         runtime.agent_service.attachment_loader) = providers(store)
        runtime._dispatcher_task = asyncio.create_task(runtime.agent_service.run())
        closed = asyncio.Event()
        window = LiveChatWindow(store, runtime.agent_service, closed)
        window.composer.mic.setToolTip('Voice is disabled for this launch (--text-only).' if text_only else
            'Voice is loading in the background. Text chat is ready.')
        window.update_controls()
        consumer = asyncio.create_task(window.consume())
        from interfaces.tray_controller import TrayController
        tray = TrayController(window)
        from interfaces.gui_preferences import hidden_launch
        tray.start(hidden=hidden_launch(hidden, window.preferences, activation_requested))

        async def connect_voice():
            nonlocal voice
            try:
                if await runtime.setup_voice():
                    if closed.is_set(): return
                    from interfaces.gui_voice import GuiVoice
                    voice = GuiVoice(window, runtime.audio_in, runtime.audio_out)
                    window.voice = voice
                    window.update_controls()
                    runtime.audio_in.start_listening()
                    return
            except asyncio.CancelledError: raise
            except Exception as error:
                print(f'[Boot] Voice connection unavailable ({type(error).__name__}); text chat remains available.', flush=True)
                if voice:
                    await voice.shutdown()
                    voice = None
                window.voice = None
                from interfaces.voice_startup import dispose
                dispose((runtime.audio_out, runtime.audio_in))
                runtime.audio_out = runtime.audio_in = None
            if not closed.is_set():
                window.composer.mic.setToolTip('Voice could not load. Text chat is available; restart Jarvis to retry voice.')
                window.update_controls()

        if not text_only:
            voice_task = asyncio.create_task(connect_voice())
        await closed.wait()
    finally:
        if voice_task:
            voice_task.cancel()
            await asyncio.gather(voice_task, return_exceptions=True)
        if tray:
            tray.dispose()
        if instance:
            instance.activated.disconnect(activate)
        if voice:
            await voice.shutdown()
        if consumer:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        try:
            await runtime.teardown()
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description='Jarvis live desktop assistant')
    parser.add_argument('--hidden', action='store_true', help='Start in the system tray')
    parser.add_argument('--text-only', action='store_true', help='Start text chat without loading TTS or speech recognition')
    args = parser.parse_args()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    from interfaces.single_instance import SingleInstance
    instance = SingleInstance(Path(__file__).resolve().parent, app)
    if not instance.acquire():
        return
    try:
        loop = qasync.QEventLoop(app)
        asyncio.set_event_loop(loop)
        with loop:
            loop.run_until_complete(run(hidden=args.hidden, instance=instance, text_only=args.text_only))
    finally:
        instance.release()


if __name__ == '__main__':
    main()
