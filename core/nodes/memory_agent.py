import asyncio
import operator
import time
import json
from typing import TypedDict, Annotated, Sequence
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, AIMessage
from langgraph.graph import StateGraph, END
from core.nodes._base_agent import make_should_continue, run_agent_subgraph, execute_tools
from core.agent_contracts import within_budget

# Isolate imports to avoid circular dependencies and strict tool bounding
from config.settings import get_driver
from tools.obsidian_tools import (
    read_note,
    write_note,
    append_note,
    search_vault,
    follow_links, inspect_shared_facts, save_shared_fact, forget_shared_fact
)
from config.prompts import MEMORY_AGENT_PROMPT

_MAX_TOOL_CALLS = 4  # Hard cap: memory agent must finish in 4 tool calls or fewer

# --- 1. LOCAL SUB-GRAPH STATE ---
class MemoryAgentState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], operator.add]
    tool_calls: int  # Iteration cap counter

# --- 2. TOOL ISOLATION ---
MEMORY_TOOLS = [read_note, write_note, append_note, search_vault, follow_links,
                inspect_shared_facts, save_shared_fact, forget_shared_fact]

# --- 3. SUB-GRAPH NODES ---
async def memory_model_node(state: MemoryAgentState):
    """Invokes Flash 2.5 with bound memory tools."""
    model = get_driver() if state.get('tool_calls', 0) >= _MAX_TOOL_CALLS else get_driver().bind_tools(MEMORY_TOOLS)
    response = await within_budget(model.ainvoke(state["messages"]), 12.0)
    return {"messages": [response]}



async def memory_tool_node(state: MemoryAgentState):
    """Executes tools and increments the iteration counter."""
    return await execute_tools(state, MEMORY_TOOLS, fail_on_error=True)

# --- 4. BUILD THE SUB-GRAPH ---
workflow = StateGraph(MemoryAgentState)
workflow.add_node("agent", memory_model_node)
workflow.add_node("action", memory_tool_node)

workflow.set_entry_point("agent")
workflow.add_conditional_edges(
    "agent",
    make_should_continue(_MAX_TOOL_CALLS, "Memory Agent"),
    {"continue": "action", "end": END}
)
workflow.add_edge("action", "agent")

memory_app = workflow.compile()

# --- 5. MAIN GRAPH ENTRY FUNCTION ---
async def run_memory_agent(state: dict) -> dict:
    """
    Primary node function called by the main Jarvis DAG.
    Hard timeout: 20s. Hard iteration cap: 4 tool calls.
    """
    print(f"[TIMER] Memory agent START: {time.time():.3f}")
    result = await run_agent_subgraph(
        app=memory_app,
        state=state,
        agent_name="memory_agent",
        system_prompt=MEMORY_AGENT_PROMPT,
        timeout=20.0
    )

    print(f"[TIMER] Memory agent END: {time.time():.3f}")
    return result
