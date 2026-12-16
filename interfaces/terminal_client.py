# interfaces/terminal_client.py
"""
TerminalClient — the console consumer of the AgentService event stream (Phase 1).

Extracted from the pre-refactor main.py.run() loop. Reads input(), submits
turns, and prints responses. It owns its OWN subscription queue.

Behavior preserved from pre-refactor main.py:
  - Terminal turns are awaited inline: the prompt does not re-appear until the
    submitted turn finishes (old run() awaited _process_input before looping).
  - The final response prints as `Jarvis: {text}`, or the action-only line when
    the response is empty (old main.py:307-315). This fires for ANY source, so
    voice-turn responses also echo to the console exactly as before.
  - exit/quit and EOFError end the loop.

_SILENT_NODES filtering already happens inside AgentService before NodeUpdate
emission, so intermediate bookkeeping nodes never reach this client. We import
the set to keep that contract explicit and co-located with the service.
"""

import asyncio

from core.agent_service import _SILENT_NODES  # noqa: F401  (contract anchor)
from core.events import TurnResponse, TurnEnded, TurnError


class TerminalClient:
    def __init__(self, service) -> None:
        self._service = service
        self._events = service.subscribe()   # OWN queue — not shared
        self._running = False
        # request_id -> asyncio.Event, signalled when that turn's TurnEnded fires
        self._turn_done: dict[str, asyncio.Event] = {}

    async def _consume(self) -> None:
        """Single consumer of this client's event queue."""
        while self._running:
            ev = await self._events.get()

            if isinstance(ev, TurnResponse):
                if ev.text.strip():
                    print(f"\nJarvis: {ev.text}\n")
                else:
                    print("\nJarvis: [Action executed — no text response.]\n")

            elif isinstance(ev, TurnError):
                print(f'\nJarvis: {ev.error}\n')
            elif isinstance(ev, TurnEnded):
                done = self._turn_done.get(ev.request_id)
                if done is not None:
                    done.set()

    async def run(self) -> None:
        """
        Console input loop. Blocks the runtime until the user exits.

        A terminal turn is submitted and then awaited (via its TurnEnded) before
        the next prompt is read — preserving the old inline-await behavior and
        keeping the `You: ` prompt from interleaving with response output.
        """
        self._running = True
        consumer = asyncio.create_task(self._consume())
        try:
            while self._running:
                # ── INPUT (outside any lock — Observer free to inject) ─────────
                try:
                    user_input = await asyncio.to_thread(input, "You: ")
                except EOFError:
                    break

                user_input = user_input.strip()
                if not user_input:
                    continue
                if user_input.lower() in {"exit", "quit"}:
                    break

                done = asyncio.Event()
                rid = self._service.submit_turn(user_input, "terminal")
                # Register BEFORE any await so TurnEnded can't be missed (the
                # enqueue is scheduled via call_soon_threadsafe and only runs at
                # the next await point, after this registration).
                self._turn_done[rid] = done
                await done.wait()
                self._turn_done.pop(rid, None)
        finally:
            self._running = False
            consumer.cancel()
            try:
                await consumer
            except asyncio.CancelledError:
                pass
