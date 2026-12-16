import yaml
import json
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.messages import HumanMessage
from core.state import JarvisState
from core.utils import get_text_content

# --- V2.2 Legacy Nodes (Retained for V3) ---
from core.nodes.context_node import fetch_context
# commit_memory runs as a background asyncio task in main.py — not a graph node.

# --- V3 Multi-Agent Nodes ---
from core.nodes.supervisor_node import run_supervisor
from core.nodes.research_agent import run_research_agent
from core.nodes.os_agent import run_os_agent
from core.nodes.memory_agent import run_memory_agent

from core.nodes.skill_executor import skill_executor_node
from core.parallel_tasks import parallel_batch, run_parallel_tasks, selected_read, run_selected_read
from core.parallel_tasks import selected_pdf_draft, run_pdf_draft

# --- EDGE FUNCTIONS ---
def route_from_supervisor(state: JarvisState) -> str:
    """
    Reads the supervisor's routing decision from the state.
    """
    next_agent = state.get("next_agent", "FINISH")
    
    if next_agent == "research_agent":
        return "research_agent"
    elif next_agent == "os_agent":
        return "os_agent"
    elif next_agent == "memory_agent":
        return "memory_agent"
    elif next_agent.startswith("skill:"):
        return "skill_executor"
    else:
        # FINISH — terminate the graph immediately. commit_memory and background
        # archiving are fired as asyncio tasks from main.py after the stream ends.
        return END

def route_dispatch(state: JarvisState) -> str:
    if parallel_batch(state):
        return 'parallel_executor'
    if selected_read(state):
        return 'read_executor'
    if selected_pdf_draft(state):
        return 'pdf_draft_executor'
    return route_from_supervisor(state)


# --- COMPILE GRAPH ---
# ── Architectural note: No ToolNode in the main graph ──────────────────────
# Tool selection/execution is isolated inside each specialist:
#   research_agent, os_agent, and memory_agent each compile their own
#   StateGraph with a scoped tool executor internally.
# The bounded read executors call only their fixed read capability; they never
# expose the OS tool registry or execute model-emitted tool calls.
#
# Nodes in the main graph (fetch_context, supervisor_node) are PROHIBITED
# from executing tools:
#   - fetch_context: no LLM, calls Python directly
#   - supervisor_node: Flash 2.5 with no tools bound + invariant guard
#
# If any main-graph node accidentally emits a tool call, supervisor_node's
# defensive guard will catch and log it loudly before it silently disappears.
# Adding a ToolNode here would break the isolation contract.
# ────────────────────────────────────────────────────────────────────────────
workflow = StateGraph(JarvisState)

# 1. Add all nodes
workflow.add_node("fetch_context", fetch_context)
workflow.add_node("supervisor_node", run_supervisor)
workflow.add_node("research_agent", run_research_agent)
workflow.add_node("os_agent", run_os_agent)
workflow.add_node("memory_agent", run_memory_agent)
workflow.add_node("skill_executor", skill_executor_node)
workflow.add_node("parallel_executor", run_parallel_tasks)
workflow.add_node("read_executor", run_selected_read)
workflow.add_node("pdf_draft_executor", run_pdf_draft)
# commit_memory is no longer a graph node — it runs as a background asyncio task.

# 2. Define Start Flow
workflow.set_entry_point("fetch_context")
workflow.add_edge("fetch_context", "supervisor_node")

# 3. The Supervisor Hub (Conditional Routing)
workflow.add_conditional_edges(
    "supervisor_node",
    route_dispatch,
    {
        "research_agent": "research_agent",
        "os_agent": "os_agent",
        "memory_agent": "memory_agent",
        "skill_executor": "skill_executor",
        "parallel_executor": "parallel_executor",
        "read_executor": "read_executor",
        "pdf_draft_executor": "pdf_draft_executor",
        END: END
    }
)

# 4. The Agent Spokes (Loop back to supervisor)
workflow.add_edge("research_agent", "supervisor_node")
workflow.add_edge("os_agent", "supervisor_node")
workflow.add_edge("memory_agent", "supervisor_node")
workflow.add_edge("skill_executor", "supervisor_node")
workflow.add_edge("parallel_executor", "supervisor_node")
workflow.add_edge("read_executor", "supervisor_node")
workflow.add_edge("pdf_draft_executor", "supervisor_node")

# MemorySaver persists the full JarvisState
memory = MemorySaver()
jarvis_graph = workflow.compile(checkpointer=memory)
