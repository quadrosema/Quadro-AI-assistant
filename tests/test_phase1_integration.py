# test_phase1_integration.py
import os
import sys
import json
import asyncio
from langchain_core.messages import AIMessage

# Only the manual demo needs path setup. Collection must leave credentials alone.
if __name__ == "__main__":
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

# Import the nodes we built in Steps 1, 2, 3, and 4
from core.nodes.supervisor_node import run_supervisor
from core.nodes.research_agent import run_research_agent
from core.nodes.os_agent import run_os_agent
from core.nodes.memory_agent import run_memory_agent

async def simulate_agentic_loop(user_goal: str):
    """
    Manually simulates the LangGraph loop logic using explicit Python routing.
    Validates Supervisor decomposition, sub-graph execution, and text-truncation gates.
    """
    print(f"\n============================================================")
    print(f"🚀 INITIALIZING INTEGRATION TEST FOR GOAL: '{user_goal}'")
    print(f"============================================================")

    # Initialize a clean global JarvisState instance matching core/state.py
    global_state = {
        "goal": user_goal,
        "messages": [],
        "completed_subtasks": [],
        "next_agent": "",
        "supervisor_task": "",
        "supervisor_context": "",
        "dispatch_count": 0,
        "active_skill": "None"
    }

    # Maps next_agent string outputs to their corresponding execution nodes
    agent_registry = {
        "research_agent": run_research_agent,
        "os_agent": run_os_agent,
        "memory_agent": run_memory_agent
    }

    # Run execution loop manually
    while global_state["dispatch_count"] < 11:
        print(f"\n[Tick {global_state['dispatch_count'] + 1}] Invoking Supervisor Node...")
        
        # 1. Run Supervisor
        supervisor_update = await run_supervisor(global_state)
        
        # Apply supervisor updates to our local tracking state
        global_state.update(supervisor_update)
        
        print(f" -> Supervisor Decision: next_agent='{global_state['next_agent']}'")
        if global_state["next_agent"] != "FINISH":
            print(f" -> Assigned Task: \"{global_state['supervisor_task']}\"")

        # Check for termination condition
        if global_state["next_agent"] == "FINISH":
            print(f"\n============================================================")
            print(f"🏆 LOOP TERMINATED SUCCESSFULLY VIA FINISH")
            final_reply = global_state["messages"][-1].content
            print(f"[Final Synthesis]:\n{final_reply}")
            print(f"============================================================")
            return

        # 2. Extract target worker node based on routing state
        target_agent_name = global_state["next_agent"]
        node_function = agent_registry.get(target_agent_name)

        if not node_function:
            print(f"❌ ERROR: Supervisor routed to unknown agent: {target_agent_name}")
            return

        print(f" -> Activating isolated Sub-Graph: {target_agent_name}...")
        
        # 3. Run Worker Node (Executes sub-graph loop internally)
        agent_update = await node_function(global_state)
        
        # In LangGraph, completed_subtasks list appends automatically via operator.add reducer
        # We simulate the list addition behavior manually here
        if "completed_subtasks" in agent_update:
            global_state["completed_subtasks"].extend(agent_update["completed_subtasks"])

        # Display the summarized entry added to the global context tracking
        latest_summary = global_state["completed_subtasks"][-1]
        print(f" ✅ Sub-graph complete. Appended summary ({len(latest_summary['summary'])} chars):")
        print(f"    \"{latest_summary['summary']}\"")
        print(f"------------------------------------------------------------")

    print(f"\n❌ FAIL: Loop hit the global dispatch ceiling of 10 ticks without reaching FINISH.")

if __name__ == "__main__":
    # Test Case: Multi-step integration task requiring Research -> Memory chain
    test_goal = "Search for recent clinical applications of Spatio-Temporal GNNs and save a quick summary note into my vault."
    asyncio.run(simulate_agentic_loop(test_goal))
