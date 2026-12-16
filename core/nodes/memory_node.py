import asyncio
from core.state import JarvisState
from core.memory import should_commit, commit_episode


async def commit_memory(state: JarvisState):
    # ── ChromaDB episodic commit ───────────────────────────────────────────────
    # Persists the current turn to the vector store for future retrieval.
    # All Obsidian vault writes are now handled autonomously by Jarvis via
    # write_note / append_note tool calls, driven by his scratchpad cognition.
    if should_commit(state):
        await asyncio.to_thread(commit_episode, state)

    return {}
