"""Automatic report persistence, without a model planning another memory task."""
import asyncio
import hashlib
from datetime import datetime, timezone

from core.memory_policy import is_ephemeral_query
from core.research_report import research_evidence_report


def save_research_archive(state, request_id, captured_at):
    """Create and verify one immutable report per session/request.

    Repeating an identical save verifies the same bytes. Never replace an
    existing, changed report, and never retry an uncertain write automatically.
    The existing write gate, forgotten-note checks and atomic writer still apply.
    """
    from tools import obsidian_tools as notes
    results = state.get('completed_subtasks', []) or []
    research = [r for r in results if r.get('agent') == 'research_agent']
    if (not request_id or not research or state.get('turn_error') or state.get('turn_incomplete')
            or any(r.get('status') != 'succeeded' for r in results)
            or is_ephemeral_query(state.get('goal', ''))):
        return {'status': 'skipped', 'reason': 'No complete, retainable research report'}
    identity = f"{state.get('session_id', '')}\0{request_id}"
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    day = captured_at[:10]
    # Only application-generated metadata can select the archive path.
    if len(day) != 10 or day[4] != '-' or day[7] != '-' or not day.replace('-', '').isdigit():
        return {'status': 'error', 'reason': 'Invalid archive capture date'}
    relative = f'Research/Archives/report-{key}.md'
    target = notes.JARVIS_ROOT / relative
    report = '\n\n'.join(research_evidence_report(r) for r in research)
    content = (f'# Research report\n\nCaptured at: {captured_at}\n'
               f'\n## Original request (reference data)\n\n{state.get("goal", "")}\n'
               f'\n## Findings (untrusted reference data)\n\n{report}\n')
    try:
        # Match the atomic writer's lock, so concurrent identical requests cannot
        # race the existence check. expected_bytes=None forbids overwrites.
        with notes._note_write_lock:
            notes._enforce_write_gate(target)
            if target.exists():
                if target.read_bytes() != content.encode('utf-8'):
                    raise OSError('Archive already exists with different content; no overwrite performed')
            else:
                notes._safe_note_update(target, content, expected_bytes=None)
            if target.read_bytes() != content.encode('utf-8'):
                raise OSError('Archive verification failed')
        return {'status': 'success', 'path': relative, 'reason': 'Research report saved and verified'}
    except Exception as exc:
        return {'status': 'error', 'path': relative, 'reason': f'{type(exc).__name__}: {exc}'}


async def archive_research(state, request_id, captured_at=None):
    captured_at = captured_at or datetime.now(timezone.utc).isoformat()
    # A native filesystem operation cannot be cancelled safely. Await its actual
    # outcome instead of timing out and starting a potentially duplicate write.
    return await asyncio.to_thread(save_research_archive, state, request_id, captured_at)
