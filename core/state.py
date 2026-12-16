# core/state.py
from typing import TypedDict, Annotated, Literal
from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
import operator

def _subtasks_reducer(existing: list, update) -> list:
    """
    Custom reducer for completed_subtasks.
    - update=None  → reset to [] (used by main.py at the start of each turn)
    - update=list  → append to existing (used by agent nodes within a turn)
    """
    if update is None:
        return []
    return existing + update

class JarvisState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    turn_attachments: list[dict]  # Current turn only; replaced with [] on the next input.
    attachment_catalog: dict  # Scoped metadata; no historical file bytes.
    requested_attachment_ids: list[str]  # Internal read request, never an OS tool call.
    attachment_accessed: bool  # Bounds one saved-file read round per turn.
    attachment_slots: int  # Remaining file slots after explicitly supplied files.
    input_source: Literal["user_audio", "system", "terminal"]
    session_id: str          # Scopes ChromaDB memory retrieval to this session
    request_id: str          # Stable across every specialist dispatch for one user input.
    conversation_context: str  # GUI transcript-derived, read-only history for this turn.
    turn_error: str | None  # Structured failure; never a successful remembered exchange.
    active_window: str | None
    vram_ok: bool
    # ── V2.2: Advanced Hardware Telemetry ────────────────────────────────────
    gpu_util_percent: float   # GPU core utilization % (pynvml, device 0)
    vram_used_gb: float       # VRAM currently allocated in GB
    vram_total_gb: float      # Total VRAM on device in GB
    net_upload_mb: float      # Network upload MB delta since last tick
    net_download_mb: float    # Network download MB delta since last tick
    # ─────────────────────────────────────────────────────────────────────────
    system_metrics: dict  # Contains cpu_percent and ram_percent
    retrieved_memories: list[str]
    pending_alerts: list[str]  # Ephemeral Observer telemetry alerts for current turn only.
                               # Plain list (replace reducer) — NOT add_messages.
                               # Cleared each turn by fetch_context. Never accumulates in checkpoint.
    # ── Phase 10: Session tracking + KAG ─────────────────────────────────────
    turn_count: int        # Incremented in fetch_context each turn
    kag_context: str       # Obsidian retrieval result — injected into action/escalation nodes
    user_profile: str      # Persistent identity loaded from vault
    shared_memory: str     # Current managed facts and forgotten-label tombstones.

    # ── V3: Supervisor Multi-Agent Fields ────────────────────────────────────
    goal: str               # Original user request
    next_agent: str         # Supervisor's routing decision
    supervisor_task: str    # The specific task assigned to the dispatched agent
    supervisor_context: str # The context for the dispatched agent
    supervisor_task_id: str
    task_plan: list[dict]  # Immutable within a turn; at most two supported independent reads overlap.
    turn_incomplete: bool  # Partial/blocked work must not become a successful episode.
    # completed_subtasks uses a custom reducer instead of operator.add.
    # operator.add makes resets a no-op (existing + [] = existing), so turns
    # accumulate forever. The custom reducer treats None as a per-turn reset signal.
    completed_subtasks: Annotated[list[dict], _subtasks_reducer]
    available_skills: list[dict] # populated at startup by SkillRegistry
    active_skill: str       # Name of matched skill if loaded
    skill_step_index: int   # Tracks progress through a multi-step loaded skill
    skill_candidate: dict   # Populated when supervisor flags a learnable task
    dispatch_count: int     # Prevents infinite loops. Cap at 10.
    # ── HITL: cross-turn destructive-action confirmation ─────────────────────
    # Set when os_agent blocks a destructive tool awaiting confirmation; carries
    # {"tool", "args", "turn"} and persists in the checkpoint until the next turn,
    # when an affirmative reply replays it (or a non-affirmative lets it expire).
    pending_confirmation: dict | None
    # Set by the supervisor on an affirmative reply; run_os_agent executes it
    # deterministically (bypassing the LLM) then clears it. Reset each turn.
    confirmed_action: dict | None
    # Set by supervisor Rule 2 instead of blocking dispatch to memory_agent.
    # AgentService saves the final research report with its protected archive writer.
    archive_task: dict | None  # {"task": str, "context": str}; runtime uses the final snapshot
