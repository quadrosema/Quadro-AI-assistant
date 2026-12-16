import time
import json
import logging
import threading
from pathlib import Path
from langchain_core.messages import HumanMessage, AIMessage
from core.state import JarvisState
from core.memory_policy import is_ephemeral_query

_chroma_client = None
_collection = None
_chroma_lock = threading.Lock()
_chroma_init_lock = threading.Lock()
_chroma_init_failed = False
CHROMA_PATH = Path(__file__).resolve().parents[1] / 'data' / 'chroma'

def get_collection():
    global _chroma_client, _collection, _chroma_init_failed
    # A failed Chroma startup may leave a partially constructed system in its
    # process-wide cache. Do not retry that poisoned instance every turn.
    with _chroma_init_lock:
        if _collection is not None:
            return _collection
        if _chroma_init_failed:
            return None
        try:
            import chromadb
            client = chromadb.PersistentClient(path=str(CHROMA_PATH))
            collection = client.get_or_create_collection("jarvis_episodes")
            # Publish only after both steps succeed.
            _chroma_client, _collection = client, collection
        except Exception as e:
            _chroma_client = _collection = None
            _chroma_init_failed = True
            print(f"[Memory] ChromaDB unavailable at {CHROMA_PATH}: {type(e).__name__}: {e}. "
                  "Episode memory is disabled for this run. Fix the storage issue and restart Jarvis.")
        return _collection

from core.utils import get_text_content

def should_commit(state: JarvisState) -> bool:
    """
    V3 quality filter: evaluates whether the current turn is worth persisting
    to ChromaDB as an episodic memory.

    Commit criteria (any one is sufficient):
      A. At least one agent ran and returned a non-error result
      B. User expressed an explicit preference or asked Jarvis to remember something

    Never commit:
      - Turns with no human message or no AI response
      - Trivially short user inputs (≤ 2 words — greetings, "ok", "thanks")
      - Turns where the supervisor returned a known error/fallback string
    """
    if state.get('turn_error') or state.get('turn_incomplete') or any(
        t.get('status') is not None and t['status'] != 'succeeded'
        for t in state.get('completed_subtasks', [])):
        return False
    from core.parallel_tasks import is_local_pdf_request
    if is_local_pdf_request(state.get('goal')):
        return False
    if any(e.get('tool') in {'whatsapp_read_messages', 'whatsapp_draft_reply', 'whatsapp_unread_chats', 'gmail_connection_status', 'gmail_read_emails', 'gmail_reply_draft', 'gmail_attachment_files', 'gmail_read_attachment', 'gmail_attachment_to_whatsapp_draft'}
           for task in state.get('completed_subtasks', []) for e in task.get('evidence', [])):
        # Private-chat reads and routine identity checks remain in conversation
        # history; do not automatically promote them to Chroma episode memory.
        return False
    if not get_collection():
        return False

    messages = state.get("messages", [])
    if not messages:
        return False

    # ── Extract last human + last meaningful AI response ──────────────────
    last_human = ""
    last_ai    = ""
    for msg in messages:
        if isinstance(msg, HumanMessage):
            last_human = get_text_content(msg).strip()
        elif isinstance(msg, AIMessage):
            content = get_text_content(msg).strip()
            if content:
                last_ai = content

    # Must have both sides of the conversation
    if not last_human or not last_ai:
        return False

    # ── Hard exclusion: trivially short user input ─────────────────────────
    if len(last_human.split()) <= 2:
        return False

    # ── Hard exclusion: known supervisor error/fallback strings ───────────
    _ERROR_STRINGS = {
        "failed to parse", "ceiling hit", "internal routing error",
        "all search tiers exhausted", "browser not initialized",
        "i encountered an internal", "no results found",
    }
    ai_lower = last_ai.lower()
    if any(err in ai_lower for err in _ERROR_STRINGS):
        return False

    # ── Criterion A: agent work was done and at least one subtask succeeded ─
    completed_subtasks = state.get("completed_subtasks", [])
    if (any(t.get("agent") == "research_agent" for t in completed_subtasks)
            and is_ephemeral_query(state.get("goal") or last_human)):
        print("[Memory] Skipping Chroma episode: temporary research (chat history unaffected).")
        return False
    if completed_subtasks:
        logger = logging.getLogger(__name__)
        for t in completed_subtasks:
            summary = t.get("summary", "")
            if 'status' not in t and any(bad in summary.lower() for bad in ("failed", "skipped", "timeout", "error", "blocked")):
                logger.warning(f"[Memory] Commit rejected for low-quality summary: {summary[:80]}")
                return False
        return True

    # ── Criterion B: explicit user preference or memory request ────────────────────
    # Standalone unambiguous preference words
    _PREF_KEYWORDS = {
        "prefer", "remember", "don't like", "hate", "love",
        "important", "note that", "save this", "keep in mind",
    }
    human_lower = last_human.lower()
    if any(kw in human_lower for kw in _PREF_KEYWORDS):
        return True

    # "always" and "never" only trigger when paired with a preference verb.
    # Standalone use ("it always crashes", "that's never going to work") must NOT commit.
    _COMPOUND_PREF_PATTERNS = [
        ("always", {"prefer", "want", "like", "use", "need"}),
        ("never",  {"use", "want", "like", "do"}),
    ]
    for trigger, verbs in _COMPOUND_PREF_PATTERNS:
        if trigger in human_lower and any(v in human_lower for v in verbs):
            return True

    return False

def commit_episode(state: JarvisState) -> None:
    """Extracts episode context and upserts it to ChromaDB synchronously."""
    coll = get_collection()
    if not coll:
        return

    messages = state.get("messages", [])
    if not messages:
        return

    last_human = ""
    last_ai    = ""
    for msg in messages:
        if isinstance(msg, HumanMessage):
            last_human = get_text_content(msg)
        elif isinstance(msg, AIMessage):
            content = get_text_content(msg).strip()
            if content:
                last_ai = content

    # Summarise what agents ran this turn
    completed_subtasks = state.get("completed_subtasks", [])
    agents_log = "; ".join(
        f"[{t.get('agent', '?')}] {t.get('summary', '')[:120]}"
        for t in completed_subtasks
    ) or "None"

    active_window = state.get("active_window", "Unknown")
    session_id    = state.get("session_id", "jarvis_main")
    timestamp_ms  = int(time.time() * 1000)
    doc_id        = f"episode_{timestamp_ms}"

    episode_summary = (
        f"User: {last_human}\n"
        f"Context: {active_window}\n"
        f"Agents: {agents_log}\n"
        f"Jarvis: {last_ai}"
    )

    try:
        with _chroma_lock:
            coll.add(
                ids=[doc_id],
                documents=[episode_summary],
                metadatas=[{
                    "session_id": session_id,
                    "turn":       state.get("turn_count", 0),
                    "timestamp":  time.time(),
                }]
            )
        print(f"[Memory] Committed Chroma episode {timestamp_ms} (session={session_id})")
    except Exception as e:
        print(f"[Memory] Failed to commit episode: {e}")

def fetch_relevant(query: str, n: int = 3, session_id: str = "") -> list[str]:
    """
    Queries ChromaDB synchronously and returns matching episode strings.

    If `session_id` is provided, results are strictly filtered to episodes
    committed under that session — prevents memories from other days bleeding in.
    Falls back to an unfiltered search if session_id is empty (e.g. legacy data).
    """
    coll = get_collection()
    if not coll or not query.strip():
        return []

    try:
        with _chroma_lock:
            # Clamp n_results to the actual document count — ChromaDB raises if you
            # request more results than documents exist in the collection.
            available = coll.count()
            if available == 0:
                return []
            n_results = min(n, available)

            # Build an optional session-scoped where-filter.
            where = {"session_id": {"$eq": session_id}} if session_id else None

            results = coll.query(
                query_texts=[query],
                n_results=n_results,
                where=where,
            )
        # results["documents"] is a list of lists: [["doc1", "doc2", ...]]
        docs = results.get("documents", [[]])[0]
        return docs
    except Exception as e:
        print(f"[Memory] Failed to fetch relevant episodes: {e}")
        return []
