# gui_main.py
"""
Phase 2 · Stage 1 — qasync loop-merge spike (the risk killer).

PROVES (and nothing more): Qt's event loop + asyncio + the Phase-1 AgentService
dispatcher + a live event subscription all coexist in ONE process under qasync.
If the loop-merge misbehaves we find out in this ~100-line spike, not a 600-line
GUI. It is intentionally NOT the real UI — one button, one label. Stages 3-8
build the real shell on top of the ordering proven here.

The two qasync traps this file is written to get right:

  TRAP 1 — construction order. qasync only owns the asyncio loop once its
  QEventLoop is installed. JarvisRuntime.setup() calls asyncio.get_running_loop()
  to build the AgentService; if that runs before qasync owns the loop, the
  service bridges submit_turn()'s call_soon_threadsafe onto the wrong loop and
  events break silently. So setup() is awaited INSIDE the qasync loop (_amain),
  after the QEventLoop is the running loop — see the numbered order below.

  TRAP 2 — prove the FULL chain, not half of it. The dispatcher task runs ON the
  qasync loop, the window owns its OWN subscribe() queue, the button calls
  submit_turn(), and the label must render BOTH a NodeUpdate and the final
  TurnResponse. Button-submits-but-no-events (or vice-versa) is NOT a proof.

Scope guardrail: this file is the only thing added. agent_service.py, events.py,
interfaces/, and main.py are consumed/reused as-is — boot is not reimplemented.
"""

import asyncio
import sys

import qasync
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QPushButton, QLabel,
)

# Reuse the Phase-1 boot orchestrator wholesale. Importing main.py is
# side-effect-safe: its boot is __main__-guarded, and the import reconfigures
# stdout to UTF-8 (needed for the banner) as a module-load effect.
from main import JarvisRuntime, AppConfig
from core.events import (
    TurnStarted, NodeUpdate, TurnResponse, TurnError, TurnEnded,
)

# Fixed prompt the spike's button submits. Conversational so the supervisor emits
# a NodeUpdate (its streamed content) AND a final TurnResponse — exercising both
# halves of TRAP 2's chain in one click.
_SPIKE_PROMPT = "Hello Jarvis, give a short hello so I can confirm you are online."


class SpikeWindow(QMainWindow):
    """One button (submit_turn) + one label (renders subscribe() events)."""

    def __init__(self, service, close_event: asyncio.Event) -> None:
        super().__init__()
        self.setWindowTitle("Jarvis · Stage 1 qasync spike")
        self._service = service
        self._events = service.subscribe()        # OWN queue, like every client
        self._close_event = close_event           # teardown trigger (see closeEvent)
        self._log: list[str] = []

        button = QPushButton("Submit turn → service")
        button.clicked.connect(self._on_click)

        self._label = QLabel("(no events yet — click the button)")
        self._label.setWordWrap(True)

        layout = QVBoxLayout()
        layout.addWidget(button)
        layout.addWidget(self._label)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self.resize(560, 360)

    def _on_click(self) -> None:
        rid = self._service.submit_turn(_SPIKE_PROMPT, "gui")
        self._append(f"> submit_turn(rid={rid[:8]})")

    def closeEvent(self, event) -> None:
        """Teardown trigger. Fires while the qasync loop is still HEALTHY, before
        Qt destroys the window. With quitOnLastWindowClosed=False, closing does
        not auto-quit Qt, so _amain resumes from close_event.wait() and runs
        runtime.teardown() to completion on a live loop (the Stage 1 shutdown bug
        was aboutToQuit firing too late, after the loop had begun winding down)."""
        self._close_event.set()
        event.accept()

    def _append(self, line: str) -> None:
        self._log.append(line)
        self._label.setText("\n".join(self._log[-14:]))

    async def consume(self) -> None:
        """Render live events from the service onto the Qt label. Runs on the
        qasync loop — this is the proof that service events reach a Qt widget."""
        while True:
            ev = await self._events.get()
            if isinstance(ev, TurnStarted):
                self._append(f"  TurnStarted [{ev.source}]")
            elif isinstance(ev, NodeUpdate):
                self._append(f"  NodeUpdate [{ev.node}] {ev.content[:60]}")
            elif isinstance(ev, TurnResponse):
                self._append(f"  TurnResponse: {ev.text[:80] or '[action-only]'}")
            elif isinstance(ev, TurnError):
                self._append(f"  TurnError: {ev.error}")
            elif isinstance(ev, TurnEnded):
                self._append("  TurnEnded --")


async def _amain(app: QApplication, close_event: asyncio.Event) -> None:
    """Runs INSIDE the qasync loop. The numbered order is TRAP 1 made explicit."""
    # (3) qasync already owns the loop (installed in main() before this runs), so
    #     get_running_loop() inside setup() returns the qasync loop.
    runtime = JarvisRuntime(AppConfig())
    await runtime.setup()

    # (4a) Start the dispatcher ON the qasync loop. Assigning it onto the runtime
    #      lets JarvisRuntime.teardown() drain+cancel it via its existing path
    #      (identical to main.run()), so shutdown is not reimplemented here.
    runtime._dispatcher_task = asyncio.create_task(runtime.agent_service.run())

    # (4b) Build the window, subscribe, start the event consumer on the loop.
    window = SpikeWindow(runtime.agent_service, close_event)
    consume_task = asyncio.create_task(window.consume())
    window.show()

    # Block until the window closes / the app quits.
    await close_event.wait()

    # Clean teardown: stop consuming, then the Phase-1 graceful shutdown
    # (service.stop + drain, audio, browser, COM). No [CRITICAL ERROR], no hang.
    consume_task.cancel()
    try:
        await consume_task
    except asyncio.CancelledError:
        pass
    await runtime.teardown()


def main() -> None:
    # (1) QApplication first.
    app = QApplication(sys.argv)
    # Closing the window must NOT auto-quit Qt: if Qt's loop starts winding down,
    # qasync (which drives asyncio via the Qt loop) can't progress teardown's
    # awaits → deadlock. Keeping Qt alive lets teardown finish, then _amain
    # returns and run_until_complete exits cleanly. Teardown is triggered by the
    # window's closeEvent instead (fires while the loop is still healthy).
    app.setQuitOnLastWindowClosed(False)
    # (2) Install qasync's QEventLoop as THE asyncio loop — now qasync owns it.
    event_loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(event_loop)

    close_event = asyncio.Event()

    with event_loop:
        event_loop.run_until_complete(_amain(app, close_event))


if __name__ == "__main__":
    main()
