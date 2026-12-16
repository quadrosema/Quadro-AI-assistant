# main.py
"""
Jarvis V2 — Main Entry Point
Phase 6 Prep: OOP Boot Orchestrator

Lifecycle:
    AppConfig    — reads + validates env vars at import time
    JarvisRuntime.setup()    — sanity checks, prints banner, builds the
                               AgentService pipeline and wires the clients
    JarvisRuntime.run()      — starts Observer + dispatcher + VoiceController,
                               then hands the console loop to TerminalClient
    JarvisRuntime.teardown() — graceful shutdown

Phase 1 decoupling: turn-processing lives in core.agent_service.AgentService.
This file owns only resources + lifecycle — it contains zero turn logic.
"""

import sys
import faulthandler
faulthandler.enable()

# Force UTF-8 output on Windows — required for box-drawing chars in the banner
# when running under Python 3.11 with the default cp1252 console codec.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


import asyncio
import datetime
import os
from dataclasses import dataclass, field
from pathlib import Path

# Load .env BEFORE any project imports — settings.py instantiates model clients
# at module load time, so GOOGLE_API_KEY / GOOGLE_APPLICATION_CREDENTIALS must
# already be in the environment when those imports execute.
from dotenv import load_dotenv
load_dotenv()

from core.graph import jarvis_graph
from core.agent_service import AgentService
from interfaces.voice_controller import VoiceController
from interfaces.terminal_client import TerminalClient
from tools.system_tools import shutdown_com_worker
from tools.browser_tools import init_browser, close_browser
from tools.obsidian_tools import JARVIS_ROOT
from senses.observer import Observer


# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class AppConfig:
    """
    Reads and validates all required environment variables.

    Fails fast — if secrets aren't present we abort before touching any model.
    """
    credentials_path: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    )
    project_id: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_CLOUD_PROJECT", "")
    )

    def validate(self) -> None:
        """Raise immediately if the runtime environment is misconfigured."""
        if not self.credentials_path:
            raise EnvironmentError(
                "GOOGLE_APPLICATION_CREDENTIALS is not set.\n"
                "Ensure it is defined in your .env file."
            )
        if not os.path.exists(self.credentials_path):
            raise FileNotFoundError(
                f"Key file not found at path: {self.credentials_path}\n"
                "Check your .env config — the path must be an absolute Windows path."
            )
        if not self.project_id:
            raise EnvironmentError(
                "GOOGLE_CLOUD_PROJECT is not set.\n"
                "Ensure it is defined in your .env file. Use your own Google Cloud project ID."
            )


# ─────────────────────────────────────────────────────────────────────────────
# CONSTANTS
# ─────────────────────────────────────────────────────────────────────────────

_BANNER = """
╔══════════════════════════════════════════════════════════════╗
║          J A R V I S   V 3  —  ONLINE                        ║
║          Flash 2.5 Driver  |  LangGraph DAG Active           ║
║          Type  'exit'  or  'quit'  to shut down.             ║
╚══════════════════════════════════════════════════════════════╝
"""


# ─────────────────────────────────────────────────────────────────────────────
# APPLICATION
# ─────────────────────────────────────────────────────────────────────────────

class JarvisRuntime:
    """
    Resource + lifecycle owner for the Jarvis V2 LangGraph agent (Phase 1).

    This class owns the loop, resources (Observer, browser, AudioOutput,
    AudioInput, COM worker) and constructs the AgentService pipeline + wires the
    clients. It contains ZERO turn-processing logic — that lives in
    core.agent_service.AgentService.

    Concurrency model:
        session_id  — shared LangGraph thread_id; user turns and Observer
                      telemetry alerts operate on the same message history.
        Serialization — the single AgentService dispatcher (one consumer of the
                      turn queue) serializes turns by construction. There is no
                      lock: two turns can never process concurrently because
                      exactly one coroutine pulls from the queue. This replaced
                      the old _graph_lock.
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        # session_id scopes ChromaDB episodic retrieval to the current day.
        # Format: "jarvis_YYYY-MM-DD" — each calendar day is its own memory boundary.
        # Prevents episodes from previous days bleeding into today's retrievals.
        self.session_id: str = f"jarvis_{datetime.date.today().isoformat()}"
        self._running: bool = False
        self.audio_out = self.audio_in = None
        self._voice_attempted = False

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def setup(self, *, gui=False, text_only=False) -> None:
        """
        Validate environment and initialise runtime primitives.
        Terminates the process immediately on any config failure — there is no
        meaningful fallback if credentials are absent.
        """
        try:
            self.config.validate()
            print("[Boot] Step 1: Credentials verified.")
            print("  ✔  Step 1      : Credentials verified")
        except (EnvironmentError, FileNotFoundError) as exc:
            print(f"\n[BOOT FAILURE] {exc}\n")
            sys.exit(1)

        print(_BANNER)
        print(f"  ✔  Credentials : {self.config.credentials_path}")
        print(f"  ✔  Project     : {self.config.project_id}")
        print(f"  ✔  Graph       : LangGraph DAG compiled and ready")
        self._running = True

        # Instantiate Observer. It no longer receives the graph or lock —
        # alerts are written to a thread-safe buffer and drained by fetch_context.
        self.observer = Observer()

        # Init Playwright headless browser instance (persists for the entire session)
        await init_browser()

        if text_only:
            print('[Boot] Voice disabled for this launch (--text-only).')
        elif gui:
            print('[Boot] Voice will load in the background after chat opens.')
        else:
            await self.setup_voice()
        
        # Init SkillRegistry — scan populates the module-level singleton that
        # AgentService reads directly (no need to hold a reference here).
        from core.skill_registry import registry
        registry.scan_skills(str(JARVIS_ROOT / "Skills"))
        loaded_skills = registry.get_skill_manifest()
        skill_names = [s["name"] for s in loaded_skills]
        print(f"[Skills] Loaded {len(skill_names)} skills: {skill_names}")
        
        self.loop = asyncio.get_running_loop()

        # ── Phase 1: construct the decoupled turn-processing pipeline ─────────
        # The service is the brain (input → graph → events). It receives the
        # loop (it does NOT own it) and uses it solely for call_soon_threadsafe.
        # Clients consume the event stream and own all I/O side effects.
        self.agent_service = AgentService(jarvis_graph, self.session_id, self.loop)
        from core.whatsapp_startup import OnDemandWhatsApp
        self.whatsapp_connection = OnDemandWhatsApp()
        self.agent_service.whatsapp_connection_provider = self.whatsapp_connection.ensure
        from core.control_policy import policy
        print('[Control] Background mode: ' + ('ON — desktop interruptions blocked.' if policy.enabled else 'OFF — requested desktop actions allowed.'))
        if not gui:
            self.voice_controller = VoiceController(self.agent_service, self.audio_out)
            self.terminal_client = TerminalClient(self.agent_service)

            if self.audio_in:
                self.audio_in.set_callback(self.handle_voice_input_sync)
                self.audio_in.start_listening()

        print("[Boot] Step 4: All systems go. Unsealing the gate.")
        print("  ✔  Step 4      : Systems go\n")
        if not gui and self.audio_out:
            await self.audio_out.speak(
                "All systems online, sir. Jarvis is ready."
            )

    async def setup_voice(self, *, timeout=45.0) -> bool:
        if self._voice_attempted:
            return self.audio_in is not None and self.audio_out is not None
        self._voice_attempted = True
        from interfaces.voice_startup import load_voice, dispose
        print(f'[Boot] Loading optional voice in the background (limit {timeout:g}s)...', flush=True)
        resources = await load_voice(timeout=timeout)
        if not resources: return False
        if not self._running:
            dispose(resources)
            return False
        self.audio_out, self.audio_in = resources
        print('[Boot] Voice ready — Kokoro bm_daniel:60 am_michael:40 and Whisper online.', flush=True)
        return True

    async def _vram_preflight(self) -> bool:
        import torch
        if not torch.cuda.is_available():
            print("[Boot] Step 2: No CUDA device — running CPU mode.")
            print("  ✔  Step 2      : CPU mode")
            return True
        free_vram, total_vram = torch.cuda.mem_get_info()
        free_gb = free_vram / 1e9
        print(f"[Boot] Step 2: VRAM check — {free_gb:.1f}GB free.")
        if free_gb < 2.5:
            print("[Boot] Step 2: WARNING — Low VRAM. Vision models locked.")
            print(f"  ✔  Step 2      : VRAM Low ({free_gb:.1f}GB)")
            return False
        print("[Boot] Step 2: VRAM OK.")
        print(f"  ✔  Step 2      : VRAM OK ({free_gb:.1f}GB)")
        return True

    def handle_voice_input_sync(self, text: str) -> None:
        """Called from the AudioInput background thread when transcription finishes."""
        if not self._running:
            return
        # Phase 1: submit_turn is thread-safe (bridges onto the loop via
        # call_soon_threadsafe internally). The dispatcher serializes turns now,
        # so the old run_coroutine_threadsafe + lock-based queueing is gone.
        self.agent_service.submit_turn(text, "user_audio")

    async def run(self) -> None:
        """
        Main async loop (Phase 1).

        The runtime no longer processes turns inline. It starts:
          1. the Observer telemetry loop,
          2. the AgentService dispatcher (single consumer → serializes turns),
          3. the VoiceController (audio consumer of the event stream),
        then hands the console input loop to the TerminalClient, which blocks
        until the user exits. Both user turns and Observer alerts still share
        session_id as the LangGraph thread_id, operating on one message history.
        """
        self._observer_task = asyncio.create_task(self.observer.run())
        self._dispatcher_task = asyncio.create_task(self.agent_service.run())
        self._voice_task = asyncio.create_task(self.voice_controller.run())

        # Blocks here until exit/quit/EOF.
        await self.terminal_client.run()

        await self.teardown()

    async def teardown(self) -> None:
        """
        Graceful shutdown.

        Sets the running flag to False so any concurrent coroutines can
        detect the shutdown signal.
        """
        self._running = False

        # ── Phase 1 teardown order ───────────────────────────────────────────
        # 1. Stop the turn pipeline FIRST and drain it, so any in-flight turn
        #    (and the background archive/commit tasks the service owns) finish
        #    cleanly before we tear down the resources they depend on. Draining
        #    here turns a hard asyncio.run() cancel — which previously surfaced
        #    as a false "[CRITICAL ERROR] Graph runner crashed" — into a clean
        #    shutdown. The single dispatcher means there is no lock to release.
        if hasattr(self, "agent_service"):
            self.agent_service.stop()
            try:
                await asyncio.wait_for(self.agent_service.drain(), timeout=35.0)
            except asyncio.TimeoutError:
                print("[Shutdown] Service drain timed out — proceeding with teardown.")

        # Cancel the dispatcher + voice consumer tasks now that the queue is drained.
        if hasattr(self, "_voice_task"):
            self.voice_controller.teardown()
            self._voice_task.cancel()
        if hasattr(self, "_dispatcher_task"):
            self._dispatcher_task.cancel()
        for _t_attr in ("_dispatcher_task", "_voice_task"):
            _t = getattr(self, _t_attr, None)
            if _t is not None:
                await asyncio.gather(_t, return_exceptions=True)

        # 2. Stop the Observer telemetry loop.
        if hasattr(self, "_observer_task"):
            self._observer_task.cancel()
        if hasattr(self, "observer"):
            self.observer.stop()

        if getattr(self, 'whatsapp_connection', None):
            try:
                await self.whatsapp_connection.close()
            except Exception as error:
                print(f'[Shutdown] WhatsApp helper cleanup failed ({type(error).__name__}).')

        # 3. Shut down Audio Input cleanly.
        if getattr(self, 'audio_in', None):
            self.audio_in.teardown()

        # 4. Shut down TTS provider cleanly.
        if getattr(self, "audio_out", None):
            self.audio_out.teardown()

        # 5. Cleanly tear down the persistent browser session.
        await close_browser()

        # 6. Shut down the persistent COM worker thread cleanly.
        # This ensures CoUninitialize() runs and the STA apartment is closed
        # before the process exits — preventing zombie COM state.
        shutdown_com_worker()
        print("\n[Jarvis] Shutting down. All systems offline.\n")


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

async def _boot() -> None:
    """Construct, run, and cleanly exit the application."""
    # sentry_sdk.init(dsn=os.getenv("SENTRY_DSN"))  # Enable in production
    print("[Boot] Step 0: Environment loaded.")
    print("  ✔  Step 0      : Environment loaded")
    config = AppConfig()
    app = JarvisRuntime(config)
    await app.setup()
    try:
        await app.run()
    except KeyboardInterrupt:
        # Ctrl+C during the input() thread raises here after to_thread unwraps it.
        await app.teardown()


if __name__ == "__main__":
    asyncio.run(_boot())
