import asyncio
import time
from langchain_core.messages import HumanMessage, RemoveMessage
from core.state import JarvisState
from senses.observer import get_system_context, get_pending_alerts
from core.memory import fetch_relevant
from tools.obsidian_tools import search_vault, read_note, JARVIS_ROOT
from core.utils import get_text_content
from pathlib import Path
from core.shared_memory import SharedMemory

_USER_PROFILE_CACHE: str = ""
_USER_PROFILE_LOADED: bool = False

# Upper bound on the persisted message history. The main graph never feeds the
# full history to an LLM — the supervisor builds its own last-6 window — so
# older messages are pruned each turn to stop the per-day MemorySaver
# checkpoint growing without bound.
_MAX_HISTORY_MESSAGES: int = 20

def load_user_profile() -> str:
    """
    Read both legacy profiles through the normal retrieval/exclusion gate.
    No permanent cache: external Obsidian edits must appear next turn too.
    """
    global _USER_PROFILE_CACHE, _USER_PROFILE_LOADED
    # Read both legacy sources each turn so external edits are reflected too.
    # Current managed facts are injected separately and take precedence.
    parts = []
    for relative in ('USER.md', 'Identity/Profile.md'):
        content = read_note.invoke({'relative_path': relative})
        if content and not content.startswith('[read_note error]'):
            parts.append(f'Legacy profile source: {relative}\n{content[:12000]}')
    _USER_PROFILE_CACHE = '\n\n'.join(parts)
    _USER_PROFILE_LOADED = True
    return _USER_PROFILE_CACHE

def reset_user_profile_cache() -> None:
    """Force a re-read of USER.md on the next turn. Call after a vault write."""
    global _USER_PROFILE_LOADED
    _USER_PROFILE_LOADED = False

async def fetch_context(state: JarvisState):
    print(f"[TIMER] fetch_context START: {time.time():.3f}")
    print("[Node: fetch_context]")

    # Run blocking OS calls off the event loop thread to prevent starvation.
    sys_ctx = await asyncio.to_thread(get_system_context)
    print(f"[Observer] Context fetched: {sys_ctx}")

    # Drain any telemetry alerts the Observer has queued since the last turn.
    pending_alerts = get_pending_alerts()

    last_user_msg = ""
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, HumanMessage):
            last_user_msg = get_text_content(msg)
            break

    session_id = state.get("session_id", "jarvis_main")

    # ── PARALLEL RETRIEVAL: ChromaDB (RAG) + Obsidian (KAG) ──────────────────
    async def _chromadb_retrieval():
        if not last_user_msg:
            return []
        return await asyncio.to_thread(fetch_relevant, last_user_msg, 3, session_id)

    async def _kag_retrieval():
        if not last_user_msg:
            return ""
        try:
            hits = await asyncio.to_thread(search_vault.invoke, {"query": last_user_msg})
            if not hits:
                return ""
            # Cap at 3 results; read each note
            hits = hits[:3]
            
            async def _read_single_note(rel_path):
                content = await asyncio.to_thread(read_note.invoke, {"relative_path": rel_path})
                if content:
                    if len(content) > 2000:
                        content = content[:2000] + f"\n\n[... truncated. Total length: {len(content)} chars]"
                    return f"### {rel_path}\n{content}"
                return None

            tasks = [_read_single_note(p) for p in hits]
            results = await asyncio.gather(*tasks)
            parts = [r for r in results if r]
            if parts:
                print(f"[KAG] Found {len(parts)} relevant notes for query: \"{last_user_msg[:60]}\"")
                return "\n\n".join(parts)
        except Exception as e:
            print(f"[KAG] Retrieval error (non-fatal): {e}")
        return ""

    memories, kag_context = await asyncio.gather(_chromadb_retrieval(), _kag_retrieval())
    # ─────────────────────────────────────────────────────────────────────────

    if memories:
        print(f"[Memory] Fetched {len(memories)} relevant episodes (session={session_id})")

    new_state = {
        "active_window":     sys_ctx["active_window"],
        "vram_ok":           sys_ctx["vram_ok"],
        # V2.2 — GPU and VRAM metrics
        "gpu_util_percent":  sys_ctx["gpu_util_percent"],
        "vram_used_gb":      sys_ctx["vram_used_gb"],
        "vram_total_gb":     sys_ctx["vram_total_gb"],
        # V2.2 — Network I/O deltas
        "net_upload_mb":     sys_ctx["net_upload_mb"],
        "net_download_mb":   sys_ctx["net_download_mb"],
        "system_metrics":    {
            "cpu_percent": sys_ctx["cpu_percent"],
            "ram_percent": sys_ctx["ram_percent"],
        },
        "retrieved_memories": memories,
        "kag_context":        kag_context,
        "user_profile":       await asyncio.to_thread(load_user_profile),
        "shared_memory":      await asyncio.to_thread(SharedMemory().context),
        "turn_count":         state.get("turn_count", 0) + 1,
        # Reset per-turn routing counters. These live here (graph-internal) rather
        # than in main.py inputs so no external caller can forget or mismanage them.
        "dispatch_count":     0,
        "next_agent":         "",
        "task_plan":          [],
        "supervisor_task_id": "",
        "turn_incomplete":    False,
        "archive_task":       None,
        # Transient HITL signal — cleared each turn. The supervisor re-sets it
        # within this turn if the user is confirming a pending action.
        # (pending_confirmation is deliberately NOT reset here — it must persist
        # across the turn boundary so the user gets a chance to confirm.)
        "confirmed_action":   None,
    }

    # ── Telemetry alerts → ephemeral pending_alerts channel (C3) ─────────────
    # Surface alerts via the replace-reducer pending_alerts field, which is
    # overwritten every turn. They must NOT be injected into state["messages"]
    # (add_messages), where they would persist in the checkpoint forever and
    # grow it without bound.
    new_state["pending_alerts"] = pending_alerts
    if pending_alerts:
        print(f"[Observer] {len(pending_alerts)} telemetry alert(s) queued for this turn.")

    # ── Bound the persisted message history (C4) ─────────────────────────────
    # Prune the oldest messages beyond the retention window. RemoveMessage is
    # honoured by the add_messages reducer and deletes by message id.
    existing_messages = state.get("messages", [])
    if len(existing_messages) > _MAX_HISTORY_MESSAGES:
        stale = existing_messages[:-_MAX_HISTORY_MESSAGES]
        removals = [RemoveMessage(id=m.id) for m in stale if getattr(m, "id", None)]
        if removals:
            new_state["messages"] = removals
            print(f"[Memory] Pruned {len(removals)} stale message(s) from checkpoint history.")

    print(f"[TIMER] fetch_context END: {time.time():.3f}")
    return new_state
