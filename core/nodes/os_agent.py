import asyncio
import operator
import re
import time
import json
from typing import TypedDict, Annotated, Sequence
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage, AIMessage
from langgraph.graph import StateGraph, END
from core.nodes._base_agent import make_should_continue, run_agent_subgraph
from core.agent_contracts import reserve_calls, record_evidence, result_for, within_budget, Execution, current_execution
from core.utils import has_confirmation_veto
from core.control_policy import background_block, control_context
from tools.file_tools import FILE_TOOLS
from tools.browser_control import BROWSER_CONTROL_TOOLS
from tools.window_tools import WINDOW_INSPECTION_TOOLS, WINDOW_EDITING_TOOLS
from tools.media_tools import MEDIA_TOOLS
from tools.whatsapp_tools import WHATSAPP_TOOLS, summarize_connection
from tools.gmail_tools import GMAIL_TOOLS, summarize_gmail, mark_gmail_review
from core.gmail_drafts import gmail_drafts
from core.gmail_reading import gmail_reads, simple_read_request
from core.service_workflows import requested as workflow_requested
from core.gmail_downloads import gmail_downloads
from core.media_reporting import summarize_media
from core.whatsapp_drafts import whatsapp_drafts, dictated_draft
from core.whatsapp_sending import explicit_send
from core.browser_workspace import workspace, browser_task_requested
from core.browser_reporting import readable_browser_quotes
from core.window_reporting import summarize_editor_inspection, summarize_editor_edit
from tools import DESTRUCTIVE_TOOLS

# Isolate imports to avoid circular dependencies and strict tool bounding
from config.settings import get_driver
from tools.system_tools import (
    open_application, 
    kill_process, 
    set_volume, 
    focus_window, 
    manage_window_layout, 
    set_process_priority
)
from tools.vision_tools import analyze_screen
from config.prompts import OS_AGENT_PROMPT

_MAX_TOOL_CALLS = 4  # Hard cap: OS agent must finish in 4 tool calls or fewer

# --- 1. LOCAL SUB-GRAPH STATE ---
class OSAgentState(TypedDict):
    # This messages list is completely isolated from the main JarvisState
    messages: Annotated[Sequence[BaseMessage], operator.add]
    tool_calls: int  # Iteration cap counter
    tool_limit: int  # Browser workflows get a bounded larger budget.
    input_source: str
    user_goal: str  # User's original words — used to verify confirmation
    confirmation_verified: bool   # Set on a cross-turn confirmed replay — bypasses the inline gate
    pending_confirmation: dict     # {"tool", "args"} captured when a destructive call is blocked
    whatsapp_read_done: bool
    gmail_draft_task: bool

# --- 2. TOOL ISOLATION ---
# Bind ONLY the OS and Vision tools to the OS Agent
# Note: 'tile_window' is conceptually implemented as 'manage_window_layout' in system_tools
OS_TOOLS = [
    open_application, 
    kill_process, 
    set_volume, 
    focus_window, 
    manage_window_layout, 
    set_process_priority,
    analyze_screen,
    *FILE_TOOLS,
    *BROWSER_CONTROL_TOOLS,
    *WINDOW_INSPECTION_TOOLS,
    *WINDOW_EDITING_TOOLS,
    *MEDIA_TOOLS,
    *WHATSAPP_TOOLS,
    *GMAIL_TOOLS,
]

# --- 3. SUB-GRAPH NODES ---
async def os_model_node(state: OSAgentState):
    """Invokes Flash 2.5 with bound OS tools."""
    if state.get('whatsapp_read_done'):
        # Never send message contents back into an agent with executable tools.
        # The dedicated reader/summarizer has already produced a checked reply.
        return {'messages': [AIMessage(content='Checked service result recorded.')]}
    available = [t for t in OS_TOOLS if not state.get('gmail_draft_task') or t.name == 'gmail_reply_draft']
    model = get_driver() if state.get('tool_calls', 0) >= state.get('tool_limit', _MAX_TOOL_CALLS) else get_driver().bind_tools(available)
    response = await within_budget(model.ainvoke(state["messages"]), 12.0)
    return {"messages": [response]}



# Explicit, standalone affirmative that LEADS the user's utterance. Anchoring to
# the start means a "yes" buried inside an unrelated request (e.g. "what's the
# weather, also yes kill chrome") does NOT authorize a destructive action — only
# a deliberate confirmation like "yes, kill it" / "confirm" / "go ahead" does.
# (\b still prevents "yesterday" from matching "yes".)
# The (?!\s+not\b) lookahead rejects an affirmative that is immediately negated,
# so "absolutely not" / "sure not" / "of course not" do NOT authorize.
_CONFIRMATION_RE = re.compile(
    r"^\s*(yes|yeah|yep|confirm|confirmed|affirmative|go ahead|do it|"
    r"of course|sure|absolutely|please do|go for it)\b(?!\s+not\b)",
    re.IGNORECASE,
)

async def safe_os_tool_call(tool_fn, tool_name, args, state: OSAgentState):
    if state.get('gmail_draft_task') and tool_name != 'gmail_reply_draft':
        return json.dumps({'status': 'blocked', 'code': 'gmail_local_draft_only',
            'reason': 'This task can only prepare or manage a local Gmail reply draft. No other tool or sending action was executed.'})
    blocked = background_block(tool_name)
    if blocked:
        return blocked
    if tool_name in DESTRUCTIVE_TOOLS:
        if tool_name == "set_process_priority" and args.get("priority", "").lower() == "realtime":
            return "[SAFETY] REALTIME process priority is permanently disabled — it can destabilize the system."
        
        input_source = state.get("input_source", "terminal")
        if input_source in ("internal_schedule", "background_task"):
            return f"[SAFETY] Destructive tool '{tool_name}' permanently blocked for automated input source '{input_source}'."

        # Cross-turn confirmed replay: the supervisor already verified the user
        # affirmed the exact pending action, so skip the inline confirmation gate.
        if not state.get("confirmation_verified", False):
            if not args.get("confirmation", False):
                return f"[SAFETY:CONFIRM_REQUIRED] Destructive tool '{tool_name}' blocked — explicit confirmation required."

            # Hard check to override LLM auto-compliance:
            # Prefer user_goal (user's actual original words injected by the main graph).
            # Fall back to the last HumanMessage when user_goal is absent (e.g. in tests).
            user_goal = state.get("user_goal", "")
            if not user_goal:
                user_goal = next(
                    (m.content for m in reversed(state.get("messages", [])) if isinstance(m, HumanMessage)),
                    ""
                )
            if not _CONFIRMATION_RE.search(user_goal) or has_confirmation_veto(user_goal):
                return f"[SAFETY:CONFIRM_REQUIRED] Destructive tool '{tool_name}' needs explicit user confirmation before it can run."

    return await tool_fn.ainvoke(args)

async def os_tool_node(state: OSAgentState):
    """Executes tools and increments the iteration counter."""
    last_message = state["messages"][-1]
    tool_outputs = []
    pending = None
    calls = getattr(last_message, 'tool_calls', [])
    reserve_calls(calls)
    context_tools = {'whatsapp_read_messages', 'whatsapp_draft_reply', 'whatsapp_prepare_attachment', 'whatsapp_unread_chats', 'gmail_connection_status', 'gmail_read_emails', 'gmail_reply_draft', 'gmail_attachment_files', 'gmail_read_attachment', 'gmail_attachment_to_whatsapp_draft'}
    mixed_read = any(c['name'] in context_tools for c in calls) and len(calls) != 1

    for tool_call in calls:
        tool_name = tool_call["name"]
        args = tool_call["args"]
        tool_id = tool_call["id"]

        tool_fn = next((t for t in OS_TOOLS if t.name == tool_name), None)
        if mixed_read:
            result_str = json.dumps({'status': 'error', 'verified': False,
                'reason': 'Run service context or attachment preparation in its own tool call; no tools in this mixed batch were executed.'})
        elif not tool_fn:
            result_str = f"Error: Tool {tool_name} not found."
        else:
            try:
                result_str = await safe_os_tool_call(tool_fn, tool_name, args, state)
            except Exception as exc:
                record_evidence(tool_name, tool_id, args, f'Error: {exc}')
                raise
            # Capture the blocked destructive action so the main graph can replay
            # it once the user confirms on a later turn (HITL).
            if isinstance(result_str, str) and result_str.startswith("[SAFETY:CONFIRM_REQUIRED]") and pending is None:
                pending = {"tool": tool_name, "args": args}

        record_evidence(tool_name, tool_id, args, result_str)
        tool_outputs.append(ToolMessage(content=str(result_str), name=tool_name, tool_call_id=tool_id))

    new_count = state.get("tool_calls", 0) + len(calls)
    out = {"messages": tool_outputs, "tool_calls": new_count}
    if not mixed_read and any(c['name'] in context_tools for c in calls):
        out['whatsapp_read_done'] = True
    if pending is not None:
        out["pending_confirmation"] = pending
    return out

# --- 4. BUILD THE SUB-GRAPH ---
workflow = StateGraph(OSAgentState)
workflow.add_node("agent", os_model_node)
workflow.add_node("action", os_tool_node)

workflow.set_entry_point("agent")
workflow.add_conditional_edges(
    "agent",
    lambda state: make_should_continue(state.get('tool_limit', _MAX_TOOL_CALLS), "OS Agent")(state),
    {"continue": "action", "end": END}
)
workflow.add_edge("action", "agent")

# Compile the local sub-graph
os_app = workflow.compile()

# --- 5. MAIN GRAPH ENTRY FUNCTION ---
def _mark_whatsapp_preview(record, state):
    if record.get('connection_checked') and record.get('status') == 'succeeded':
        previews = [e for e in record.get('evidence', []) if e.get('tool') in
                    {'whatsapp_draft', 'whatsapp_draft_reply', 'whatsapp_prepare_attachment'}]
        if previews:
            try:
                preview = json.loads(previews[-1]['result'])
                if preview.get('stage') == 'ready' and preview.get('verified'):
                    whatsapp_drafts.mark_reviewed(state.get('session_id', ''), preview['draft']['revision'],
                        state.get('request_id', ''), preview['draft']['preview_id'])
            except (ValueError, TypeError, KeyError):
                pass


async def run_os_agent(state: dict) -> dict:
    """
    Primary node function called by the main Jarvis DAG.
    Hard timeout: 30s. Hard iteration cap: 4 tool calls.
    """
    print(f"[TIMER] OS agent START: {time.time():.3f}")

    # Optional runtime-owned preflight happens before the specialist/tool budget.
    # It can only restore a saved connection, never read or send messages.
    from core.whatsapp_startup import connection_provider, needs_connection
    connector = connection_provider.get()
    if connector is not None and needs_connection(state):
        reason = await connector(request_id=state.get('request_id', ''))
        if reason:
            value = {'status': 'error', 'verified': False, 'connected': False,
                'reason': reason, 'code': 'connection_not_ready'}
            evidence = record_evidence('whatsapp_connection_status', 'on_demand_connection', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_connection(record)
            return {'completed_subtasks': [record]}

    task_id = state.get('supervisor_task_id')
    if task_id in {'whatsapp_dictated_draft', 'whatsapp_draft_followup'}:
        from tools.whatsapp_tools import whatsapp_draft
        from core.whatsapp_startup import HUMAN_SOURCES
        goal, owner = state.get('goal', ''), state.get('session_id', '')
        args = None
        if owner and state.get('request_id') and state.get('input_source') in HUMAN_SOURCES:
            args = (dictated_draft(goal) if task_id == 'whatsapp_dictated_draft'
                    else whatsapp_drafts.followup_arguments(owner, goal))
        if args and args.get('action') in {'create', 'choose', 'edit', 'show', 'cancel'}:
            execution = Execution(deadline=time.monotonic() + 30, max_calls=1, owner=owner,
                request_id=state['request_id'], user_goal=goal, input_source=state['input_source'])
            token = current_execution.set(execution)
            try:
                value = await whatsapp_draft.ainvoke(args)
            except TimeoutError:
                value = {'operation': 'whatsapp_draft', 'status': 'error', 'verified': False,
                         'reason': 'The draft took too long to prepare. Check your draft before retrying.'}
            finally:
                current_execution.reset(token)
        else:
            value = {'operation': 'whatsapp_draft', 'status': 'requested', 'verified': False,
                     'clarification_required': True, 'reason': 'Which WhatsApp draft would you like to prepare or edit?'}
        evidence = record_evidence('whatsapp_draft', 'local_whatsapp_draft', {}, value)
        record = result_for('os_agent', state, '', evidence=[evidence])
        summarize_connection(record)
        _mark_whatsapp_preview(record, state)
        return {'completed_subtasks': [record]}

    if workflow_requested(state.get('goal', '')):
        from tools.gmail_tools import gmail_attachment_to_whatsapp_draft, mark_workflow_review
        execution = Execution(deadline=time.monotonic() + 78, max_calls=1,
            owner=state.get('session_id', ''), request_id=state.get('request_id', ''),
            user_goal=state.get('goal', ''), input_source=state.get('input_source', ''))
        context_token = current_execution.set(execution)
        try:
            value = await gmail_attachment_to_whatsapp_draft.ainvoke({})
            evidence = record_evidence('gmail_attachment_to_whatsapp_draft', 'checked_service_handoff', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_gmail(record)
            mark_workflow_review(record, state.get('session_id', ''), state.get('request_id', ''))
            return {'completed_subtasks': [record]}
        finally:
            current_execution.reset(context_token)

    if gmail_downloads.route_requested(state.get('session_id', ''), state.get('goal', '')):
        from tools.gmail_tools import gmail_attachment_files, gmail_read_attachment
        attachment_tool = gmail_read_attachment if gmail_downloads.action(state.get('session_id', ''), state.get('goal', '')) in {'read', 'summarize', 'question'} else gmail_attachment_files
        execution = Execution(deadline=time.monotonic() + 50, max_calls=1,
            owner=state.get('session_id', ''), request_id=state.get('request_id', ''),
            user_goal=state.get('goal', ''), input_source=state.get('input_source', ''))
        context_token = current_execution.set(execution)
        try:
            value = await attachment_tool.ainvoke({})
            evidence = record_evidence(attachment_tool.name, 'gmail_incoming_attachment', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_gmail(record)
            return {'completed_subtasks': [record]}
        finally:
            current_execution.reset(context_token)

    # Resolve the active service before the older WhatsApp "send it" shortcut.
    # Local Gmail draft management has no model-provided tool/recipient arguments.
    if gmail_drafts.route_requested(state.get('session_id', ''), state.get('goal', '')):
        from tools.gmail_tools import gmail_reply_draft
        execution = Execution(deadline=time.monotonic() + 65, max_calls=1,
            owner=state.get('session_id', ''), request_id=state.get('request_id', ''),
            user_goal=state.get('goal', ''), input_source=state.get('input_source', ''))
        context_token = current_execution.set(execution)
        try:
            value = await gmail_reply_draft.ainvoke({})
            evidence = record_evidence('gmail_reply_draft', 'local_gmail_draft', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_gmail(record)
            mark_gmail_review(record, state.get('session_id', ''), state.get('request_id', ''))
            return {'completed_subtasks': [record]}
        finally:
            current_execution.reset(context_token)

    # Basic email listing and numbered reads need no model-selected action/query.
    if (gmail_reads.route_requested(state.get('session_id', ''), state.get('goal', ''))
            and simple_read_request(state.get('goal', '')) is not None):
        from tools.gmail_tools import gmail_read_emails
        execution = Execution(deadline=time.monotonic() + 55, max_calls=1,
            owner=state.get('session_id', ''), request_id=state.get('request_id', ''),
            user_goal=state.get('goal', ''), input_source=state.get('input_source', ''))
        context_token = current_execution.set(execution)
        try:
            value = await gmail_read_emails.ainvoke({})
            evidence = record_evidence('gmail_read_emails', 'gmail_read', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_gmail(record)
            return {'completed_subtasks': [record]}
        finally:
            current_execution.reset(context_token)

    # Reviewed sends have no planning/model step, editable arguments or automatic
    # follow-up actions. The manager still checks actual runtime user input.
    if explicit_send(state.get('goal', '')):
        from tools.whatsapp_tools import whatsapp_send_draft
        execution = Execution(deadline=time.monotonic() + 60, max_calls=1,
            owner=state.get('session_id', ''), request_id=state.get('request_id', ''),
            user_goal=state.get('goal', ''), input_source=state.get('input_source', ''))
        context_token = current_execution.set(execution)
        try:
            value = await whatsapp_send_draft.ainvoke({})
            evidence = record_evidence('whatsapp_send_draft', 'reviewed_send', {}, value)
            record = result_for('os_agent', state, '', evidence=[evidence])
            summarize_connection(record)
            return {'completed_subtasks': [record]}
        finally:
            current_execution.reset(context_token)

    # ── Cross-turn confirmed replay (HITL) ───────────────────────────────────
    # The supervisor verified the user affirmed a previously blocked destructive
    # action. Execute it deterministically (no LLM, exact original args) and clear
    # the pending state.
    confirmed = state.get("confirmed_action")
    if confirmed:
        tool_name = confirmed.get("tool", "")
        args = dict(confirmed.get("args", {}))
        args["confirmation"] = True
        tool_fn = next((t for t in OS_TOOLS if t.name == tool_name), None)
        if tool_fn:
            verify_state = {**state, "confirmation_verified": True}
            result_str = await safe_os_tool_call(tool_fn, tool_name, args, verify_state)
        else:
            result_str = f"Error: Could not replay confirmed action — tool '{tool_name}' not found."
        print(f"[TIMER] OS agent END: {time.time():.3f}")
        return {
            "completed_subtasks": [result_for('os_agent', state, str(result_str),
                evidence=[record_evidence(tool_name, 'confirmed_replay', args, result_str)])],
            "pending_confirmation": None,
            "confirmed_action": None,
        }

    task_text = state.get('supervisor_task', state.get('goal', ''))
    browser_followup = (workspace.has_session(state.get('session_id', '')) and
                        re.search(r'\b(click|fill|select|tick|checkbox|submit|page|link|button|field)\b', task_text, re.I))
    browser_task = browser_task_requested(task_text) or bool(browser_followup)
    limit = 10 if browser_task else _MAX_TOOL_CALLS
    whatsapp_read_task = bool(re.search(r'whatsapp', task_text, re.I) and re.search(r'read|summar|messages|reply', task_text, re.I))
    gmail_read_task = 'gmail_read_emails' in task_text or 'gmail_reply_draft' in task_text or bool(re.search(r'\b(?:gmail|email|inbox)\b', task_text, re.I) and re.search(r'read|summar|search|list', task_text, re.I))
    timeout = 65.0 if browser_task or gmail_read_task else 45.0 if whatsapp_read_task else 30.0
    prompt = OS_AGENT_PROMPT.replace('Maximum 4 tool calls. Complete the task in 4 calls or fewer.',
                                    f'Maximum {limit} tool calls. Complete the task within this budget.')
    result = await run_agent_subgraph(
        app=os_app,
        state=state,
        agent_name="os_agent",
        system_prompt=prompt + '\n\n' + control_context() + '\n' + whatsapp_drafts.context(state.get('session_id', '')),
        timeout=timeout,
        max_calls=limit,
        extra_state={
            "input_source": state.get("input_source", "terminal"),
            "user_goal": state.get("goal", ""),
            "tool_limit": limit,
            "gmail_draft_task": 'gmail_reply_draft' in task_text or gmail_drafts.route_requested(state.get('session_id', ''), state.get('goal', '')),
        },
        passthrough_keys=["pending_confirmation"],
    )

    for subtask in result.get('completed_subtasks', []):
        summarize_media(subtask, state.get('goal', ''))
        summarize_connection(subtask)
        summarize_gmail(subtask)
        mark_gmail_review(subtask, state.get('session_id', ''), state.get('request_id', ''))
        _mark_whatsapp_preview(subtask, state)
        summarize_editor_edit(subtask, state.get('goal', ''))
        summarize_editor_inspection(subtask, state.get('goal', ''))
        subtask['summary'] = readable_browser_quotes(subtask.get('summary', ''), [subtask])
        blocks = [e for e in subtask.get('evidence', []) if e.get('status') == 'blocked']
        if blocks and not subtask.get('media_checked'):
            # A generated "done" must not hide a tool-enforced block.
            reasons = []
            for entry in blocks:
                try:
                    reasons.append(json.loads(entry['result'])['reason'])
                except (ValueError, KeyError, TypeError):
                    reasons.append(entry['result'])
            successes = [e['tool'] for e in subtask.get('evidence', []) if e.get('status') == 'success']
            subtask['summary'] = ('Completed tool steps: ' + ', '.join(successes) + '. ' if successes else '') + '; '.join(reasons)

    # Stamp the pending confirmation with the current turn so the supervisor can
    # expire it if the user never replies.
    if result.get("pending_confirmation"):
        result["pending_confirmation"]["turn"] = state.get("turn_count", 0)

    print(f"[TIMER] OS agent END: {time.time():.3f}")
    return result
