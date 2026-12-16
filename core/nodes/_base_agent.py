# core/nodes/_base_agent.py
"""
Shared utilities for V3 sub-agent graphs.
Provides:
  - run_agent_subgraph(): Generic async runner eliminating boilerplate in
    run_research_agent(), run_os_agent(), run_memory_agent().
  - make_should_continue(): Factory for the loop-termination edge function,
    eliminating the copy-pasted should_continue() across all three agent files.
"""

import asyncio
import time
import json
from langchain_core.messages import SystemMessage, HumanMessage, ToolMessage
from core.utils import get_text_content
from core.agent_contracts import (Execution, current_execution, result_for,
                                  reserve_calls, record_evidence, within_budget)

_TRUNCATION_LIMIT = 1950
_TRUNCATION_SUFFIX = "\n... [TRUNCATED DUE TO LENGTH]"

def make_should_continue(max_calls: int, agent_name: str):
    """
    Returns a LangGraph conditional-edge function that:
    - Returns "end" if the last message has no tool calls.
    - Returns "end" if the requested batch exceeds the remaining call allowance.
    - Returns "continue" otherwise.

    Usage:
        should_continue = make_should_continue(_MAX_TOOL_CALLS, "OS Agent")
        workflow.add_conditional_edges("agent", should_continue, {"continue": "action", "end": END})
    """
    def should_continue(state) -> str:
        last_message = state["messages"][-1]
        if not getattr(last_message, "tool_calls", None):
            return "end"
        if state.get("tool_calls", 0) + len(last_message.tool_calls) > max_calls:
            print(f"[{agent_name}] ITERATION CAP HIT — forcing END.")
            return "end"
        return "continue"
    return should_continue


async def execute_tools(state, tools, *, fail_on_error=False, reserve=0.0):
    """Run a requested batch in order, preserving evidence before any failure."""
    calls = getattr(state['messages'][-1], 'tool_calls', [])
    reserve_calls(calls)
    outputs = []
    for call in calls:
        tool_fn = next((t for t in tools if t.name == call['name']), None)
        started = time.monotonic()
        try:
            if tool_fn is None:
                value = f"Error: Unknown tool {call['name']}"
            else:
                value = await within_budget(tool_fn.ainvoke(call['args']), 12.0, reserve=reserve)
        except Exception as exc:
            value = f'Error: {type(exc).__name__}: {exc}'
            if fail_on_error:
                record_evidence(call['name'], call['id'], call['args'], value, time.monotonic()-started)
                raise
        evidence = record_evidence(call['name'], call['id'], call['args'], value, time.monotonic()-started)
        content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        outputs.append(ToolMessage(content=content, name=call['name'], tool_call_id=call['id']))
        if fail_on_error and evidence.status == 'error':
            raise RuntimeError('Memory operation failed: ' + content)
    return {'messages': outputs, 'tool_calls': state.get('tool_calls', 0) + len(calls)}

async def run_agent_subgraph(
    app,
    state: dict,
    agent_name: str,
    system_prompt: str,
    timeout: float,
    extra_state: dict = None,
    passthrough_keys: list = None,
    max_calls: int = 4,
    summary_limit: int = _TRUNCATION_LIMIT,
) -> dict:
    """
    Generic async runner for any compiled LangGraph sub-graph.
    Extracts supervisor_task and supervisor_context from the main state,
    builds the local sub-graph state, runs it with a hard timeout, and
    returns a standardised completed_subtasks dict.

    Args:
        app:           A compiled LangGraph sub-graph (result of workflow.compile()).
        state:         The main JarvisState dict passed by the supervisor.
        agent_name:    Human-readable name for logging and subtask dict key.
        system_prompt: The system prompt string for this agent's LLM.
        timeout:       Hard timeout in seconds for the entire sub-graph run.
        extra_state:   Optional additional key/value pairs to merge into local_state
                       (e.g., {"input_source": state.get("input_source")} for os_agent).
    """
    task = state.get("supervisor_task", state.get("goal", f"Perform {agent_name} task."))
    context = state.get("supervisor_context", "")

    local_state = {
        "messages": [
            SystemMessage(content=system_prompt),
            HumanMessage(content=f"Context: {context}\n\nTask: {task}"),
        ],
        "tool_calls": 0,
    }
    
    if extra_state:
        local_state.update(extra_state)

    # No asyncio.shield here: we want wait_for to cancel-and-drain the subgraph
    # on timeout (and if this outer task is itself cancelled, e.g. at shutdown).
    # A shield would let the subgraph keep running detached after a timeout —
    # burning VRAM/API on a result we've already discarded.
    execution = Execution(deadline=time.monotonic()+timeout, max_calls=max_calls,
                          owner=state.get('session_id', ''), user_goal=state.get('goal', ''),
                          request_id=state.get('request_id', ''),
                          input_source=state.get('input_source', ''))
    token = current_execution.set(execution)
    reason = None
    final_local_state = {}
    try:
        final_local_state = await asyncio.wait_for(app.ainvoke(local_state), timeout=timeout)
    except asyncio.TimeoutError:
        reason = 'Agent timed out'
    except Exception as e:
        reason = str(e)
    finally:
        current_execution.reset(token)

    final = (final_local_state.get('messages') or [None])[-1]
    if not execution.evidence:
        reason = reason or 'No tool evidence; completion could not be verified'
    if final is not None and getattr(final, 'tool_calls', None):
        reason = 'Tool call limit reached; requested operations were not executed'
    content = getattr(final, 'content', '')
    final_message = (content if isinstance(content, str) else
        ''.join(part.get('text', '') for part in content if isinstance(part, dict)))
    if final is not None and (getattr(final, 'tool_calls', None) or
                             getattr(final, 'additional_kwargs', {}).get('function_call')):
        final_message = ''
    if not final_message.strip():
        reason = reason or 'Agent returned no final answer'
    if reason and not any(e.status == 'success' for e in execution.evidence):
        final_message = (f'{agent_name} skipped — timeout.' if reason == 'Agent timed out'
                         else f'{agent_name} failed: {reason}')
    if reason and any(e.status == 'success' for e in execution.evidence):
        # A deadline must not erase already collected sources or completed writes.
        found = '\n'.join(f'{e.tool}: {e.result}' for e in execution.evidence if e.status == 'success')
        final_message = f'Incomplete task: {reason}. Results collected before stopping:\n{found}'
        if agent_name == 'research_agent' and execution.checked_research_answer:
            final_message = execution.checked_research_answer
    if len(final_message) > summary_limit:
        final_message = final_message[:summary_limit] + _TRUNCATION_SUFFIX

    result = {'completed_subtasks': [result_for(agent_name, state, final_message,
              evidence=execution.evidence, reason=reason,
              pending=bool(final_local_state.get('pending_confirmation')))]}
    # Surface selected sub-graph state fields up to the main graph (e.g. os_agent's
    # pending_confirmation), so the supervisor can act on them.
    if passthrough_keys:
        for key in passthrough_keys:
            if final_local_state.get(key) is not None:
                result[key] = final_local_state[key]
    return result
