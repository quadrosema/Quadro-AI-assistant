"""Execution evidence shared by specialists; no model or desktop dependencies.

Each invocation owns its ledger. Context propagation gives nested async tools
the same deadline without sharing state between future concurrent workers.
"""
import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tool: str
    call_id: str
    status: Literal['success', 'requested', 'error', 'blocked', 'unknown']
    arguments: dict = Field(default_factory=dict)
    result: str
    source_urls: list[str] = Field(default_factory=list)
    elapsed_seconds: float = 0


class AgentResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    agent: str
    task_id: str = ''
    status: Literal['succeeded', 'partial', 'failed', 'blocked']
    summary: str
    evidence: list[ToolEvidence] = Field(default_factory=list)
    remaining_work: list[str] = Field(default_factory=list)
    error: str | None = None
    detail_requested: bool | None = None
    structured_answer: bool | None = None
    evidence_checked: bool | None = None
    inspection_checked: bool | None = None
    window_edit_checked: bool | None = None
    media_checked: bool | None = None
    connection_checked: bool | None = None
    file_lookup_checked: bool | None = None
    recovered_tool_errors: bool | None = None
    research: dict | None = None
    verification_level: Literal['source_pages_read', 'previews_only', 'direct_data', 'none'] | None = None


@dataclass
class Execution:
    deadline: float
    max_calls: int
    calls: int = 0
    evidence: list[ToolEvidence] = field(default_factory=list)
    checked_research_answer: str | None = None
    search_cache: dict = field(default_factory=dict)
    search_inflight: set = field(default_factory=set)
    media_commands: set = field(default_factory=set)
    owner: str = ''  # Runtime conversation ID; never supplied by a tool/model.
    request_id: str = ''  # Runtime input ID, shared across all specialist dispatches.
    user_goal: str = ''
    input_source: str = ''


current_execution: ContextVar[Execution | None] = ContextVar('agent_execution', default=None)


def remaining_seconds(default=30.0, *, reserve=0.0):
    execution = current_execution.get()
    if execution is None:
        return default
    return max(0.0, min(default, execution.deadline - time.monotonic() - reserve))


async def within_budget(awaitable, seconds=10.0, *, reserve=0.0):
    timeout = remaining_seconds(seconds, reserve=reserve)
    return await asyncio.wait_for(awaitable, timeout=timeout)


def tool_status(value, name=''):
    """Interpret tool envelopes, never success words in an agent's prose."""
    payload = value
    if isinstance(value, str):
        if value.startswith('[SAFETY:CONFIRM_REQUIRED]') or value.startswith('[SAFETY]'):
            return 'blocked'
        if value.startswith(('[read_note error]', 'Error:', 'Error executing', '[Skills]')):
            return 'error'
        try:
            payload = json.loads(value)
        except (ValueError, TypeError):
            if name == 'read_note':
                return 'success' if value else 'error'
            return 'unknown'
    if isinstance(payload, dict):
        status = payload.get('status')
        return {'success': 'success', 'error': 'error', 'requested': 'requested',
                'ambiguous': 'blocked', 'blocked': 'blocked'}.get(status, 'unknown')
    if name in {'search_vault', 'follow_links', 'inspect_shared_facts'} and isinstance(payload, list):
        return 'success'
    return 'unknown'


def reserve_calls(calls):
    execution = current_execution.get()
    if execution:
        if execution.calls + len(calls) > execution.max_calls:
            raise RuntimeError('Tool call limit reached; the requested batch was not executed')
        execution.calls += len(calls)


def record_evidence(name, call_id, args, value, elapsed=0.0):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    status = tool_status(value, name)
    if name == 'inspect_window':
        from core.window_reporting import compact_inspection_evidence
        text = compact_inspection_evidence(value)
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
    sources = []
    if status == 'success' and name in {'web_search', 'get_page_text', 'navigate_to'}:
        from core.research_report import observed_source_urls
        sources = observed_source_urls(value, args)
    evidence = ToolEvidence(tool=name, call_id=call_id, status=status,
                            arguments=args, result=text[:6000], source_urls=sources,
                            elapsed_seconds=round(elapsed, 3))
    execution = current_execution.get()
    if execution:
        execution.evidence.append(evidence)
    return evidence


def result_for(agent, state, summary, *, evidence=(), reason=None, pending=False):
    evidence = list(evidence)
    problems = [e for e in evidence if e.status != 'success']
    successes = [e for e in evidence if e.status == 'success']
    if pending or any(e.status == 'blocked' for e in evidence):
        status = 'blocked'
    elif reason or problems:
        status = 'partial' if successes or any(e.status == 'requested' for e in evidence) else 'failed'
    else:
        status = 'succeeded'
    remaining = []
    if reason:
        remaining.append(reason)
    remaining.extend(f'{e.tool}: {e.result[:250]}' for e in problems)
    if status == 'failed' and problems:
        summary = 'Task failed. ' + '; '.join(remaining)
    if status == 'partial' and not summary.startswith('Incomplete task:'):
        summary = 'Incomplete task. ' + summary + '\nUnresolved: ' + '; '.join(remaining)
    result = AgentResult(agent=agent, task_id=state.get('supervisor_task_id', ''),
                         status=status, summary=summary, evidence=evidence,
                         remaining_work=remaining,
                         error=(reason or 'No verified tool result') if status == 'failed' else None)
    # Existing clients still consume agent/summary/error; the additional fields
    # form the stable interface for task coordination and future workers.
    return result.model_dump(exclude_none=True)
