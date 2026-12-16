# interfaces/voice_controller.py
"""
VoiceController — the audio consumer of the AgentService event stream (Phase 1).

This is where TTS lives now. The brain (AgentService) emits events; this client
decides what to speak. It owns its OWN subscription queue — never share the
terminal's queue.

Behavior preserved exactly from the pre-refactor main.py._process_input:
  - interrupt() fires on EVERY turn before processing (old main.py:229, which
    called audio_out.interrupt() unconditionally) — driven here off TurnStarted.
  - A queued voice turn gets the "Copy that, sir." ack (old main.py:234-237).
  - The final response is spoken only when it is NOT a raw tool call, with
    <scratchpad> blocks stripped first (old main.py:309-313).
"""

import asyncio
from core.reply_presentation import spoken_text

from core.events import TurnStarted, TurnQueued, TurnResponse


class VoiceController:
    def __init__(self, service, audio_out) -> None:
        self._service = service
        self._audio_out = audio_out
        self._events = service.subscribe()   # OWN queue — not shared
        self._running = False

    async def run(self) -> None:
        """Consume the event stream and drive audio side effects."""
        self._running = True
        while self._running:
            ev = await self._events.get()

            if isinstance(ev, TurnStarted):
                # Mute Jarvis before graph execution begins — every turn,
                # every source (matches the old unconditional interrupt).
                if self._audio_out:
                    self._audio_out.interrupt()

            elif isinstance(ev, TurnQueued):
                # Acknowledge a voice turn that arrived while busy so the user
                # knows they were heard during the 10-30s graph execution.
                if ev.source == "user_audio" and self._audio_out:
                    print("\n[Jarvis] (Queued) Copy that, sir.\n")
                    asyncio.create_task(self._audio_out.speak("Copy that, sir."))

            elif isinstance(ev, TurnResponse):
                # A raw tool-call response is never spoken (invariant violation).
                if ev.is_tool_call:
                    continue
                clean_audio_text = spoken_text(ev.text)
                if clean_audio_text and self._audio_out:
                    asyncio.create_task(self._audio_out.speak(clean_audio_text))

    def teardown(self) -> None:
        """Stop consuming. The owning runtime cancels the run() task."""
        self._running = False
