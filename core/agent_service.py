# core/agent_service.py
"""
AgentService — the decoupled turn-processing pipeline (Phase 1).

Pure pipeline: input → graph → events. The service owns NO I/O side effects
(no audio, no terminal, no GUI). Clients submit turns via submit_turn() and
consume an event stream via subscribe(). A single dispatcher loop (run())
consumes an asyncio.Queue, which serializes turns by construction — exactly one
turn processes at a time, replacing the old _graph_lock.

Loop ownership: the service does NOT create or start the event loop. It receives
the loop as a constructor arg and uses it solely for call_soon_threadsafe, so
that in Phase 2 a Qt/qasync app can own the loop with zero changes here.
"""

import asyncio
import datetime
import re
import time
import traceback
from dataclasses import dataclass
from typing import Optional
from uuid import uuid4
from core.attachments import Attachment, model_parts, MAX_FILES

from langchain_core.messages import HumanMessage, AIMessage

from core.graph import get_text_content
from tools.obsidian_tools import JARVIS_ROOT
from core.events import (
    TurnPhase,
    TurnStarted,
    TurnQueued,
    NodeUpdate,
    TurnResponse,
    TurnEnded,
    TurnError,
)


# Internal graph nodes that emit bookkeeping data — never surfaced to clients.
# (Relocated from main.py; consumers do their own additional filtering.)
_SILENT_NODES = {"fetch_context", "commit_memory"}


@dataclass
class TurnRequest:
    """Internal queue item — one pending turn."""
    request_id: str
    text: str
    source: str
    session_id: Optional[str] = None
    attachments: tuple[Attachment, ...] = ()


# Sentinel pushed onto the queue by stop() to unblock the dispatcher's
# queue.get() so run() can exit cleanly.
_SHUTDOWN = object()


class AgentService:
    def __init__(self, graph, session_id, loop, conversation_context_provider=None, *, turn_timeout=180.0):
        self._graph = graph
        self._session_id = session_id
        self._loop = loop
        self.conversation_context_provider = conversation_context_provider
        self.attachment_catalog_provider = None
        self.attachment_loader = None
        self.whatsapp_connection_provider = None

        self._queue: asyncio.Queue = asyncio.Queue()
        self._subscribers: list[asyncio.Queue] = []
        self._busy: bool = False
        self._running: bool = False
        self._background_tasks: set[asyncio.Task] = set()
        self._turn_timeout = turn_timeout
        self._active_request = None
        self._turn_task = None
        self._requests = {}
        self._cancelled_requests = set()
        self._unsafe_sessions = set()
        self._accepting = True

    # ── Public surface ─────────────────────────────────────────────────────

    def submit_turn(self, text: str, source: str, session_id: Optional[str] = None,
                    attachments: tuple[Attachment, ...] = (), request_id: Optional[str] = None) -> str:
        """
        Thread-safe entry point. Voice input arrives on the STT background
        thread, so we bridge onto the loop via call_soon_threadsafe — calling
        queue.put_nowait directly from another thread is NOT safe.
        """
        if not self._accepting:
            raise RuntimeError('Jarvis is shutting down')
        rid = request_id or uuid4().hex
        self._loop.call_soon_threadsafe(self._enqueue, rid, text, source, session_id, tuple(attachments))
        return rid

    def subscribe(self) -> asyncio.Queue:
        """Register a consumer. Returns a fresh queue of event objects."""
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(q)
        return q

    async def run(self) -> None:
        """
        Dispatcher loop. Single consumer of the request queue — this is what
        serializes turns (one turn at a time) now that _graph_lock is gone.

        TurnStarted/TurnEnded are emitted HERE, wrapping each turn, so that the
        queued-ack invariant holds: a turn queued while busy emits TurnQueued
        (from _enqueue) strictly before its TurnStarted (from this loop).
        """
        self._running = True
        while self._running:
            item = await self._queue.get()
            try:
                if item is _SHUTDOWN:
                    self._running = False
                    break

                req: TurnRequest = item
                if req.request_id in self._cancelled_requests:
                    self._cancelled_requests.discard(req.request_id)
                    continue
                self._busy = True
                self._active_request = req
                self._emit_nowait(TurnStarted(req.request_id, req.source, req.text))
                try:
                    self._turn_task = asyncio.create_task(self._process_turn(req))
                    await asyncio.wait_for(self._turn_task, timeout=self._turn_timeout)
                except asyncio.TimeoutError:
                    await self._clear_confirmation(req)
                    self._emit_nowait(TurnError(req.request_id,
                        'This reply exceeded its time limit. Already-started actions may still finish. Review before retrying.'))
                except asyncio.CancelledError:
                    if req.request_id not in self._cancelled_requests:
                        raise
                    await self._clear_confirmation(req)
                    self._emit_nowait(TurnError(req.request_id,
                        'Stopped. Already-started actions may still finish. Review before retrying.', interrupted=True))
                except Exception as exc:
                    await self._clear_confirmation(req)
                    self._emit_nowait(
                        TurnError(req.request_id, f"{type(exc).__name__}: {exc}")
                    )
                finally:
                    self._emit_nowait(TurnEnded(req.request_id))
                    self._busy = False
                    self._active_request = self._turn_task = None
                    self._requests.pop(req.request_id, None)
                    self._cancelled_requests.discard(req.request_id)
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        """Teardown: wait for any queued/in-flight turns to finish."""
        await self._queue.join()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)

    def stop(self) -> None:
        """Signal the dispatcher to exit after the current turn drains."""
        self._accepting = False
        self._loop.call_soon_threadsafe(self._queue.put_nowait, _SHUTDOWN)

    def cancel_turn(self, request_id: str) -> None:
        """Stop future steps; native work already started cannot be undone."""
        self._loop.call_soon_threadsafe(self._cancel_request, request_id)

    def _cancel_request(self, rid):
        if rid not in self._requests or rid in self._cancelled_requests:
            return
        self._cancelled_requests.add(rid)
        if self._active_request and self._active_request.request_id == rid:
            if self._turn_task:
                self._turn_task.cancel()
        else:
            self._requests.pop(rid, None)
            self._emit_nowait(TurnError(rid, 'Stopped before processing.', interrupted=True))
            self._emit_nowait(TurnEnded(rid))

    async def _clear_confirmation(self, req):
        # A cancelled graph checkpoint must not replay its pending action on "yes".
        session_id = req.session_id or self._session_id
        from core.spotify_account import account as spotify_account
        spotify_account.pending.pop(session_id, None)
        update = getattr(self._graph, 'aupdate_state', None)
        if update is None:
            return  # Stateless adapters / test graphs have no checkpoint to clear.
        try:
            await asyncio.wait_for(update(
                {'configurable': {'thread_id': session_id}},
                {'pending_confirmation': None, 'confirmed_action': None, 'archive_task': None},
            ), timeout=5)
        except Exception:
            self._unsafe_sessions.add(session_id)

    # ── Internals (loop-thread only) ────────────────────────────────────────

    def _enqueue(self, rid: str, text: str, source: str, session_id: Optional[str] = None,
                 attachments: tuple[Attachment, ...] = ()) -> None:
        """Runs on the loop thread (via call_soon_threadsafe)."""
        if not self._accepting:
            self._emit_nowait(TurnError(rid, 'Jarvis is shutting down; this request was not processed.', interrupted=True))
            self._emit_nowait(TurnEnded(rid))
            return
        if self._busy:
            self._emit_nowait(TurnQueued(rid, source))
        req = TurnRequest(rid, text, source, session_id, attachments)
        self._requests[rid] = req
        self._queue.put_nowait(req)

    def _emit_nowait(self, event) -> None:
        """Fan an event out to every subscriber. Loop-thread only."""
        for q in self._subscribers:
            q.put_nowait(event)

    async def _process_turn(self, req: TurnRequest) -> None:
        """
        Real graph execution — relocated from main.py._process_input, minus all
        audio calls. The graph itself is untouched: graph.astream(...) runs
        exactly as it did before.

        Emits a NodeUpdate per surfaced chunk during streaming and a final
        TurnResponse, instead of capturing jarvis_response into a local. The
        background archive/commit logic moves here unchanged — it is
        graph-adjacent, not audio-adjacent.
        """
        text = req.text
        source = req.source
        session_id = req.session_id or self._session_id
        # Exact UI/terminal command, never a model-controlled tool or saved-chat instruction.
        command = re.fullmatch(r'/background(?:\s+(on|off|status))?', text.strip(), re.I)
        if command and source in {'gui', 'terminal', 'user_audio', 'user_text'}:
            from core.control_policy import policy
            requested = (command.group(1) or 'status').lower()
            if requested in {'on', 'off'}:
                policy.set_enabled(requested == 'on')
                await self._clear_confirmation(req)
            status = 'on' if policy.enabled else 'off'
            self._emit_nowait(TurnResponse(req.request_id, f'Background mode is {status}. ' +
                ('I can work with files while you keep using the desktop.' if policy.enabled else
                 'Desktop actions are allowed when requested. Nothing blocked earlier will replay automatically.'), False))
            return
        if session_id in self._unsafe_sessions:
            self._emit_nowait(TurnError(req.request_id,
                'Could not clear an interrupted action. Restart Jarvis before using this conversation.'))
            return
        print(f"[TIMER] Input received: {time.time():.3f}")
        from core.spotify_account import account as spotify_account
        spotify_account.begin_turn(session_id, req.request_id, text)

        # Skill manifest comes from the module-level registry singleton (scanned
        # by the runtime at boot). Falls back to [] if it was never scanned.
        try:
            from core.skill_registry import registry
            available_skills = registry.get_skill_manifest()
        except Exception:
            available_skills = []

        jarvis_response: Optional[str] = None
        jarvis_response_is_tool_call: bool = False  # True if supervisor emitted a raw tool call (invariant violation)
        pending_archive: Optional[dict] = None   # Set by supervisor Rule 2 for background archiving
        final_state_snapshot: Optional[dict] = None  # Captured for commit_memory background task

        from core.parallel_tasks import is_local_pdf_request
        local_pdf = is_local_pdf_request(text)
        # Local PDF commands use an explicit filesystem target and need no
        # conversation compaction or saved-attachment context.
        conversation_context = None
        if not local_pdf and self.conversation_context_provider and req.session_id:
            try:
                conversation_context = await self.conversation_context_provider(
                    req.session_id, req.request_id, text,
                )
            except Exception as exc:
                print(f'[Conversation] Could not load history: {exc}')
                await self._clear_confirmation(req)
                self._emit_nowait(TurnError(req.request_id,
                    'Could not load this conversation. Your message is saved; review and retry.'))
                return

        inputs = {
            "request_id":         req.request_id,
            "messages":           [HumanMessage(content=text, id=req.request_id)],
            "turn_attachments":   model_parts(req.attachments),
            "goal":               text,
            "completed_subtasks": None,   # None triggers _subtasks_reducer reset to []
            "input_source":       source,
            "session_id":         session_id,
            "available_skills":   available_skills,
            "turn_error":         None,
            "task_plan":          [],
            "supervisor_task_id": "",
            "turn_incomplete":    False,
            "attachment_catalog": {},
            "requested_attachment_ids": [],
            "attachment_accessed": False,
            "attachment_slots": MAX_FILES - len(req.attachments),
        }
        if conversation_context is not None:
            inputs['conversation_context'] = conversation_context

        try:
            if not local_pdf and self.attachment_catalog_provider and req.session_id:
                inputs['attachment_catalog'] = await self.attachment_catalog_provider(session_id, req.request_id, text)
            terminal_failure = None
            async for chunk in self._stream_with_attachments(inputs, req, session_id):
                for node_name, node_output in chunk.items():
                    if not isinstance(node_output, dict):
                        continue

                    failure = node_output.get('turn_error')
                    if not failure:
                        # Planned failures return to the coordinator: independent
                        # tasks can still run, and the final answer lists omissions.
                        # Legacy failures retain the existing immediate error path.
                        failed_agents = [t for t in node_output.get('completed_subtasks', []) or []
                                         if t.get('error') and 'status' not in t]
                        if failed_agents:
                            failure = '; '.join(f"{t.get('agent', 'Agent')}: {t['error']}" for t in failed_agents)
                    if failure:
                        if node_name == 'supervisor_node' and node_output.get('next_agent') == 'FINISH':
                            # Consume the final graph update so its checkpoint and stream close in this task.
                            terminal_failure = failure
                            continue
                        await self._clear_confirmation(req)
                        self._emit_nowait(TurnError(req.request_id, str(failure)))
                        return  # No successful response or background memory commit.

                    if node_name == "supervisor_node":
                        route = node_output.get("next_agent", "FINISH")
                        phase = "thinking" if route == "FINISH" else "working"
                        self._emit_nowait(TurnPhase(req.request_id, phase))
                    elif node_name not in _SILENT_NODES:
                        self._emit_nowait(TurnPhase(req.request_id, "thinking"))

                    # Capture archive_task from supervisor FINISH output
                    if "archive_task" in node_output and node_output["archive_task"] is not None:
                        pending_archive = node_output["archive_task"]

                    if node_name in _SILENT_NODES:
                        continue

                    messages = node_output.get("messages", [])
                    if not messages:
                        continue

                    last_msg = messages[-1]

                    if not isinstance(last_msg, AIMessage):
                        continue

                    content = get_text_content(last_msg)

                    if content.strip():
                        # Stream this chunk to subscribers (Phase 2 GUI live
                        # transcript depends on per-chunk NodeUpdate emission).
                        self._emit_nowait(
                            NodeUpdate(req.request_id, node_name, content.strip())
                        )

                        if node_name == "supervisor_node":
                            jarvis_response = content.strip()
                            # Detect a raw tool call directly from the message,
                            # not by sniffing the rendered string.
                            jarvis_response_is_tool_call = bool(
                                getattr(last_msg, "tool_calls", None)
                            )

            if terminal_failure:
                await self._clear_confirmation(req)
                self._emit_nowait(TurnError(req.request_id, str(terminal_failure)))
                return

        except asyncio.CancelledError:
            # Cooperative cancellation (e.g. shutdown draining this task) is
            # not a crash — propagate it so the task tears down cleanly
            # instead of being mislabeled as a graph runner failure.
            raise
        except Exception as exc:
            print(f"\n[CRITICAL ERROR] Graph runner crashed — {type(exc).__name__}: {exc}")
            traceback.print_exc()
            await self._clear_confirmation(req)
            self._emit_nowait(TurnError(req.request_id, f"{type(exc).__name__}: {exc}"))
            return

        # Retrieve the true, aggregated final state from LangGraph checkpointer
        try:
            final_state_snapshot = self._graph.get_state({"configurable": {"thread_id": session_id}}).values
        except Exception as e:
            print(f"[Memory] Failed to extract final state snapshot: {e}")
            final_state_snapshot = None

        # ── RESPONSE EVENT (replaces the old terminal/audio output block) ─────
        if jarvis_response:
            self._emit_nowait(
                TurnResponse(req.request_id, jarvis_response, jarvis_response_is_tool_call)
            )
        else:
            # No text response (pure action turn). Emit an empty-text response so
            # clients can render the "[Action executed]" affordance themselves.
            self._emit_nowait(TurnResponse(req.request_id, "", False))

        # ── BACKGROUND ARCHIVING (fire-and-forget, does not block clients) ──
        if pending_archive and final_state_snapshot:
            archive_state = {**final_state_snapshot, 'session_id': session_id}
            captured_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

            async def _background_archive():
                from core.research_archive import archive_research
                from core.nodes.memory_node import commit_memory
                print(f"[TIMER] Background archive START: {time.time():.3f}")
                result = {'status': 'error', 'reason': 'Archive did not finish'}
                try:
                    result = await archive_research(archive_state, req.request_id, captured_at)
                    if result['status'] != 'success':
                        print(f"[Archive] Research report {result['status']}: {result['reason']}")
                    else:
                        print(f"[Archive] Research report saved and verified: {result['path']}")
                except Exception as e:
                    result = {'status': 'error', 'reason': str(e)}
                    print(f"[Memory] Background archive error (non-fatal): {e}")
                try:
                    await commit_memory(archive_state)
                    print("[Memory] Background ChromaDB commit complete.")
                except Exception as e:
                    print(f"[Memory] Background ChromaDB commit error (non-fatal): {e}")

                try:
                    date_str = datetime.date.today().strftime("%Y-%m-%d")
                    time_str = datetime.datetime.now().strftime("%H:%M")
                    daily_path = JARVIS_ROOT / "Daily" / f"{date_str}.md"

                    user_msg = archive_state.get("goal", "")[:120]
                    jarvis_resp = ""
                    for msg in reversed(archive_state.get("messages", [])):
                        if isinstance(msg, AIMessage):
                            jarvis_resp = get_text_content(msg)[:200]
                            break

                    agents_used = [sub.get("agent", "") for sub in archive_state.get("completed_subtasks", []) if sub.get("agent")]
                    agents_str = ", ".join(agents_used) if agents_used else "None"

                    archive_detail = result.get('path') if result['status'] == 'success' else result['reason']
                    entry = (f"## {time_str}\n**Goal:** {user_msg}\n**Outcome:** {jarvis_resp}\n"
                             f"**Agents used:** {agents_str}\n"
                             f"**Research archive:** {result['status']} — {archive_detail}\n\n")

                    from tools.obsidian_tools import _safe_note_update
                    await asyncio.to_thread(
                        _safe_note_update, daily_path, entry, append=True,
                        initial_prefix=f"# Daily Log — {date_str}\n\n",
                    )
                    print(f"[Memory] Daily summary appended to {date_str}.md")
                except Exception as e:
                    print(f"[Memory] Daily summary error: {e}")

                print(f"[TIMER] Background archive END: {time.time():.3f}")

            task = asyncio.create_task(_background_archive())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            print("[Memory] Background archive task launched.")
        elif final_state_snapshot:
            # No archiving needed, but still commit ChromaDB episode
            async def _background_commit():
                from core.nodes.memory_node import commit_memory
                try:
                    await commit_memory(final_state_snapshot)
                except Exception as e:
                    print(f"[Memory] Background ChromaDB commit error (non-fatal): {e}")
            task = asyncio.create_task(_background_commit())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    async def _stream_with_attachments(self, inputs, req, session_id):
        from core.whatsapp_startup import connection_provider
        token = connection_provider.set(self.whatsapp_connection_provider)
        try:
            async for chunk in self._stream_attachment_rounds(inputs, req, session_id):
                yield chunk
        finally:
            connection_provider.reset(token)

    async def _stream_attachment_rounds(self, inputs, req, session_id):
        """At most one read round, before any action, from the loop-owned store.

        A READ_ATTACHMENTS decision ends the first graph pass without a reply or
        action. The same user message ID is reused on the content pass, so the
        message reducer replaces it rather than adding a duplicate request.
        Cancellation/deadlines still wrap this entire operation in run().
        """
        for read_round in range(2):
            requested = None
            action_seen = False
            async for chunk in self._graph.astream(inputs,
                    config={'configurable': {'thread_id': session_id}}):
                for node, output in chunk.items():
                    if node not in _SILENT_NODES | {'supervisor_node'}:
                        action_seen = True
                    ids = output.get('requested_attachment_ids') if isinstance(output, dict) else None
                    if ids:
                        if (node != 'supervisor_node' or read_round or action_seen or requested is not None
                                or not self.attachment_loader or output.get('next_agent') != 'FINISH'
                                or output.get('messages') or output.get('archive_task')
                                or output.get('completed_subtasks') or output.get('dispatch_count', 0)):
                            raise ValueError('Invalid saved-file read request; choose the file in Chat files')
                        if (not isinstance(ids, list) or any(not isinstance(i, str) for i in ids)
                                or not ids or len(set(ids)) != len(ids)
                                or len(ids) + len(req.attachments) > MAX_FILES):
                            raise ValueError('Invalid saved-file selection')
                        allowed = {r['id'] for r in inputs.get('attachment_catalog', {}).get('files', [])}
                        if not set(ids).issubset(allowed):
                            raise ValueError('The requested file is not available in this conversation')
                        requested = ids
                yield chunk
            if not requested:
                return
            self._emit_nowait(TurnPhase(req.request_id, 'working'))
            saved = tuple(await self.attachment_loader(session_id, req.request_id, requested))
            if len(saved) != len(requested):
                raise ValueError('Could not load all selected saved files')
            # Distinguish repeated filenames by their immutable saved IDs.
            labeled = tuple(Attachment(f'{a.name} (saved snapshot {i[:8]})', a.mime, a.data)
                            for i, a in zip(requested, saved))
            inputs = {**inputs, 'turn_attachments': model_parts(req.attachments + labeled),
                      'attachment_accessed': True, 'requested_attachment_ids': [],
                      'attachment_slots': 0, 'completed_subtasks': None, 'turn_error': None}
