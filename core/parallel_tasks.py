"""Two independent reads, isolated workers, one graph-state update.

Eligibility is an executable capability, not a model's claim of being read-only.
OS workers below call one fixed read tool. All other OS actions, memory, skills,
and workflows continue through their existing serial nodes.
"""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
import json
import re
import time

from core.agent_contracts import (AgentResult, Execution, current_execution,
    record_evidence, reserve_calls, result_for)
from core.gmail_reading import simple_read_request, explicit_request
from core.task_plan import task_progress, validate_plan
from core.user_folders import FOLDERS


MAX_PARALLEL_TASKS = 2
HUMAN_SOURCES = frozenset({'gui', 'gui_text', 'text', 'terminal', 'user_audio'})
_MAIL = re.compile(r'\b(?:gmails?|emails?|inbox|mailbox)\b', re.I)
_SPOTIFY = re.compile(
    r"(?:please\s+)?(?:what(?:'s| is) (?:currently )?playing on spotify|"
    r"what (?:song|track) is (?:currently )?playing on spotify|"
    r"(?:check|show|read|get|report)(?: me)? (?:the )?(?:current )?spotify(?: playback)? status|"
    r"spotify(?: playback)? status)[.!?]*", re.I)
_DEPENDENCY = re.compile(r'\b(?:then|after|before|once|until|using|based on|depending on)\b', re.I)
_UNSAFE_CLAUSE_SPLIT = re.compile(r'["“”‘’`]|[a-z]:[\\/]|https?://', re.I)
_NEWEST_FILE = re.compile(
    r'(?:please\s+)?(?:find|show|locate)(?:\s+me)?\s+(?:the\s+|my\s+)?'
    r'(?:newest|latest|most recent)\s+\.?(?P<extension>pdf|txt|docx|xlsx|pptx|csv|png|jpe?g|zip)'
    r'(?:\s+file)?\s+(?:in|from)\s+(?:my\s+|the\s+)?'
    rf'(?P<folder>{"|".join(FOLDERS)})(?:\s+folder)?[.!?]*', re.I)
_NAMED_PDF = re.compile(
    r'''(?:please\s+)?(?:find|locate|show|summari[sz]e)(?:\s+me)?\s+(?:the\s+pdf\s+named\s+)?'''
    r'''(?P<filename>"[^"\r\n]+"|“[^”\r\n]+”|'''
    r"'[^'\r\n]+'|[^\r\n\"“”]+?\.pdf)\s+(?:in|from)\s+(?:my\s+|the\s+)?"
    rf'(?P<folder>{"|".join(FOLDERS)})(?:\s+folder)?(?P<recursive>\s+including\s+subfolders)?'
    r'(?=$|\s+(?:(?:and|then)\s+|(?:locally|offline)\b)|[,.!?])', re.I)
_ABSOLUTE_PDF = re.compile(
    r'(?:please\s+)?(?:find|use|summari[sz]e)\s+(?:the\s+pdf\s+at\s+)?'
    r'(?:"([a-z]:[\\/][^"\r\n]+\.pdf)"|“([a-z]:[\\/][^”\r\n]+\.pdf)”)'
    r'(?=$|\s+(?:(?:and|then)\s+|(?:locally|offline)\b)|[,.!?])', re.I)
_PDF_STEP_SEPARATOR = re.compile(r',\s*(?:and\s+)?(?:then\s+)?|[.!?]\s+(?:then\s+)?|\s+(?:and(?:\s+then)?|then)\s+', re.I)
_LINE_COUNTS = {name: count for count, name in enumerate(
    'one two three four five six seven eight nine ten'.split(), 1)}
_EXCERPT = re.compile(
    rf'read\s+(?:its|the)\s+first\s+([0-9]{{1,2}}|{"|".join(_LINE_COUNTS)})\s+lines?', re.I)
_PDF_SUMMARY = re.compile(r'summari[sz]e\s+(?:it|(?:the|this)\s+(?:pdf|file))(?P<local>\s+(?:locally|offline))?', re.I)
_PDF_LOCAL_SUFFIX = re.compile(r'\s+(?:locally|offline)(?!\w)', re.I)
_SUMMARIZE_COMMAND = re.compile(r'^(?:please\s+)?summari[sz]e\b', re.I)
_PDF_DRAFT = re.compile(
    r'(?:draft|prepare)\s+(?:an?\s+)?(?:new\s+)?(?:gmail\s+)?email\s+to\s+'
    r'(?P<recipient>me|myself|[^\s<>@,;"“”‘’`]+@[^\s<>@,;"“”‘’`]+\.[^\s<>@,;"“”‘’`]+)'
    r'\s+(?:with|using)\s+(?:its|the)\s+(?:pdf\s+)?summary(?:\s+as\s+the\s+body)?', re.I)
_PDF_DRAFT_SUBJECT = re.compile(
    r'''(?:[.!?;]\s*|,\s*|\s+and\s+)use\s+(?:"([^"\r\n]{1,200})"|“([^”\r\n]{1,200})”|'''
    r"'([^'\r\n]{1,200})')\s+as\s+(?:the\s+)?subject[.!?]*\s*$", re.I)

_RESOURCES = {'gmail_read': 'gmail', 'spotify_status': 'spotify', 'file_lookup': 'files'}


@dataclass(frozen=True)
class ReadCapability:
    name: str
    resource: str
    user_clause: str


def independent_clauses(goal):
    """Recognize explicit independent English clauses; uncertain requests stay serial.

    Never extract new instructions from quoted strings, file paths or tool output.
    The full original goal is still authoritative for the research specialist.
    """
    if (not isinstance(goal, str) or len(goal) > 6000 or _DEPENDENCY.search(goal)
            or _UNSAFE_CLAUSE_SPLIT.search(goal)):
        return []
    return [part.strip(' ,.!?') for part in
            re.split(r'\s*;\s*|\n+|\s+(?:and(?: also)?|also|plus)\s+', goal, flags=re.I)
            if part.strip(' ,.!?')]


def _read_kind(text):
    if _SPOTIFY.fullmatch(text.strip()):
        return 'spotify_status'
    if _file_lookup_args(text):
        return 'file_lookup'
    parsed = simple_read_request(text)
    if _MAIL.search(text) and explicit_request(text) and parsed and 1 <= parsed['limit'] <= 10:
        return 'gmail_read'


def _file_lookup_args(text):
    match = _NEWEST_FILE.fullmatch(text.strip())
    if match:
        return {'directory': match['folder'].lower(),
                'pattern': '*.' + match['extension'].lower(), 'recursive': False, 'limit': 1}


def _named_pdf_lookup_args(text):
    from core.gmail_composing import unquote

    match = _NAMED_PDF.fullmatch(text)
    if not match:
        return None
    name = unquote(match['filename'])
    if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,251}\.pdf', name, re.I):
        return None
    # find_files takes a glob. A bracket in a Windows filename is literal here.
    return {'directory': match['folder'].lower(), 'pattern': name.replace('[', '[[]'),
            'recursive': bool(match['recursive']), 'limit': 2}


def _absolute_pdf_lookup_args(text):
    match = _ABSOLUTE_PDF.fullmatch(text)
    if match:
        return {'path': match[1] or match[2]}


def independent_read_plan(goal):
    """Build a plan directly from supported read clauses."""
    clauses = independent_clauses(goal)
    kinds = [_read_kind(clause) for clause in clauses]
    if len(clauses) < 2 or not all(kinds) or len(set(kinds)) != len(kinds):
        return None
    return [{'id': f'read_{i + 1}', 'agent': 'os_agent', 'task': clause, 'depends_on': []}
            for i, clause in enumerate(clauses)]


def _excerpt_line_count(clause):
    match = _EXCERPT.fullmatch(clause)
    if not match:
        return None
    word = match[1].lower()
    count = int(word) if word.isdigit() else _LINE_COUNTS[word]
    return count if 1 <= count <= 20 else None


def _file_read_plan(goal):
    """Recognize a file lookup, supported follow-up and independent Gmail list."""
    if not isinstance(goal, str) or len(goal) > 6000 or _UNSAFE_CLAUSE_SPLIT.search(goal):
        return None
    parts = re.split(
        r'\s*(,\s*(?:(?:and\s+)?then\s+|and\s+)?|\s+(?:and(?:\s+then)?|then)\s+)\s*',
        goal, flags=re.I)
    if len(parts) != 5 or re.search(r'\bthen\b', parts[3], re.I):
        return None
    lookup, follow_up, gmail = (part.strip(' .!?') for part in parts[::2])
    arguments = _file_lookup_args(lookup)
    if not arguments:
        return None
    if not ((arguments['pattern'] == '*.txt' and _excerpt_line_count(follow_up))
            or (arguments['pattern'] == '*.pdf' and _PDF_SUMMARY.fullmatch(follow_up))):
        return None
    if _read_kind(gmail) != 'gmail_read' or simple_read_request(gmail)['action'] != 'search':
        return None
    return [{'id': f'read_{i}', 'agent': 'os_agent', 'task': clause,
             'depends_on': ['read_1'] if i == 2 else []}
            for i, clause in enumerate((lookup, follow_up, gmail), 1)]


def _pdf_request(goal):
    """Recognize a PDF summary request and its optional dependent draft."""
    if not isinstance(goal, str) or len(goal) > 6000:
        return None
    subject = None
    if match := _PDF_DRAFT_SUBJECT.search(goal):
        subject = next(value for value in match.groups() if value is not None)
        goal = goal[:match.start()]
    goal = goal.strip(' .!?')
    local_lookup = False
    if target := _ABSOLUTE_PDF.match(goal) or _NAMED_PDF.match(goal):
        lookup = target[0]
        remaining = goal[target.end():]
        if _UNSAFE_CLAUSE_SPLIT.search(remaining):
            return None
        if _SUMMARIZE_COMMAND.match(lookup) and (suffix := _PDF_LOCAL_SUFFIX.match(remaining)):
            local_lookup = True
            remaining = remaining[suffix.end():]
        parts = [lookup]
        if remaining:
            separator = _PDF_STEP_SEPARATOR.match(remaining)
            if not separator:
                return None
            parts.extend(_PDF_STEP_SEPARATOR.split(remaining[separator.end():]))
    else:
        if _UNSAFE_CLAUSE_SPLIT.search(goal):
            return None
        parts = _PDF_STEP_SEPARATOR.split(goal)
    if not 1 <= len(parts) <= 4:
        return None
    lookup, *steps = (part.strip() for part in parts)
    if not (_named_pdf_lookup_args(lookup) or _absolute_pdf_lookup_args(lookup)
            or (_file_lookup_args(lookup) or {}).get('pattern') == '*.pdf'):
        return None
    explicit_summary = steps.pop(0) if steps and _PDF_SUMMARY.fullmatch(steps[0]) else None
    if local_lookup and explicit_summary:
        return None
    summary = 'Summarize the PDF locally' if local_lookup else explicit_summary or 'Summarize the PDF'
    local = bool(_PDF_SUMMARY.fullmatch(summary)['local'])
    if not steps and (not local or subject is not None):
        return None
    plan = [
        {'id': 'read_1', 'agent': 'os_agent', 'task': lookup, 'depends_on': []},
        {'id': 'read_2', 'agent': 'os_agent', 'task': summary, 'depends_on': ['read_1']},
    ]
    if not steps:
        return plan, None
    draft, *rest = steps
    if not _PDF_DRAFT.fullmatch(draft) or len(rest) > 1:
        return None
    if rest:
        gmail = re.sub(r'\s+too$', '', rest[0], flags=re.I)
        if _read_kind(gmail) != 'gmail_read' or simple_read_request(gmail)['action'] != 'search':
            return None
        plan.append({'id': 'read_3', 'agent': 'os_agent', 'task': gmail, 'depends_on': []})
    plan.append({'id': 'pdf_draft', 'agent': 'os_agent', 'task': draft, 'depends_on': ['read_2']})
    return plan, subject or 'PDF Summary'


def pdf_draft_plan(goal):
    request = _pdf_request(goal)
    return request[0] if request and request[1] is not None else None


def _file_workflow_plan(goal):
    request = _pdf_request(goal)
    return request[0] if request else _file_read_plan(goal)


def fixed_read_plan(goal):
    return _file_workflow_plan(goal) or independent_read_plan(goal)


def is_local_pdf_request(goal):
    if not isinstance(goal, str):
        return False
    plan = _file_workflow_plan(goal)
    clause = plan[1]['task'] if plan else goal.strip(' .!?')
    summary = _PDF_SUMMARY.fullmatch(clause)
    return bool(summary and summary['local'])


def read_capability(task, clauses):
    if task['agent'] == 'research_agent':
        # This specialist binds only search/page-reading tools and owns its ledger.
        return ReadCapability('research', 'research', '')
    if task['agent'] != 'os_agent':
        return None
    kind = _read_kind(task['task'])
    matches = [clause for clause in clauses if _read_kind(clause) == kind] if kind else []
    if len(matches) != 1:
        return None
    clause = matches[0]
    if kind == 'gmail_read' and simple_read_request(task['task']) != simple_read_request(clause):
        return None  # A planner cannot change the human's selected number/count.
    if kind == 'file_lookup' and _file_lookup_args(task['task']) != _file_lookup_args(clause):
        return None
    return ReadCapability(kind, _RESOURCES[kind], clause)


def _eligible_state(state):
    return not (state.get('input_source') not in HUMAN_SOURCES or not state.get('session_id')
            or not state.get('request_id') or state.get('pending_confirmation')
            or state.get('confirmed_action') or state.get('turn_error')
            or state.get('turn_attachments') or state.get('attachment_accessed')
            or state.get('attachment_catalog', {}).get('files')
            or not 1 <= state.get('dispatch_count', 0) < 10)


def _ready_reads(state):
    """Return supported canonical ready tasks, with the selected task first."""
    if not _eligible_state(state):
        return []
    raw = state.get('task_plan', [])
    goal = state.get('goal', '')
    file_plan = _file_workflow_plan(goal)
    canonical_file_plan = bool(file_plan and raw == file_plan)
    clauses = [task['task'] for task in file_plan] if canonical_file_plan else independent_clauses(goal)
    if len(clauses) < 2:
        return []
    try:
        allowed = {'research_agent', 'os_agent', 'memory_agent'} | {
            t['agent'] for t in raw if isinstance(t.get('agent'), str) and t['agent'].startswith('skill:')}
        plan = validate_plan(raw, allowed)
        _, _, ready = task_progress(plan, state.get('completed_subtasks', []))
    except (ValueError, TypeError, KeyError):
        return []
    first = next((task for task in ready if task['id'] == state.get('supervisor_task_id')), None)
    if not first or first['agent'] != state.get('next_agent'):
        return []
    ordered = [first, *(task for task in ready if task['id'] != first['id'])]
    def capability(task):
        if canonical_file_plan:
            if task == file_plan[0]:
                if _named_pdf_lookup_args(task['task']):
                    return ReadCapability('named_pdf_lookup', 'files', task['task'])
                if _absolute_pdf_lookup_args(task['task']):
                    return ReadCapability('absolute_pdf_lookup', 'files', task['task'])
            if task == file_plan[1]:
                return _file_follow_up(task)
        return read_capability(task, clauses)

    reads = [(task, capability(task)) for task in ordered]
    return reads if reads[0][1] else []


def parallel_batch(state):
    """At most two tasks, with disjoint resources and results in plan order."""
    reads = _ready_reads(state)
    if not reads:
        return []
    first, capability = reads[0]
    for second, other in reads[1:]:
        if other and other.resource != capability.resource:
            ids = {first['id'], second['id']}
            order = {task['id']: i for i, task in enumerate(state['task_plan'])}
            return sorted([(task, cap) for task, cap in reads if task['id'] in ids],
                          key=lambda item: order[item[0]['id']])
    return []


def selected_read(state):
    reads = _ready_reads(state)
    return reads[0] if reads and reads[0][1].name != 'research' else None


def _summarize_file_lookup(record, receipt, arguments):
    folder = arguments['directory'].capitalize()
    extension = arguments['pattern'][2:].upper()
    record['file_lookup_checked'] = True
    if receipt['status'] != 'success':
        record['summary'] = f"I couldn't search {folder}. {receipt['reason']}"
        return

    files = receipt['files']
    if files:
        summary = f"Newest {extension} I found in {folder}, by modified time:\n{files[0]['path']}"
    else:
        summary = f"I found no {extension} files in {folder}."

    if receipt['skipped']:
        summary += f" Skipped {receipt['skipped']} protected or unreadable entries."
    if not receipt['scan_complete'] or not files:
        reason = ('The scan reached its limit before it could confirm the newest file.'
                  if not receipt['scan_complete'] else 'The lookup returned no matching file.')
        record.update(status='partial' if files else 'failed', remaining_work=[reason])
        if not files:
            record['error'] = reason
        if not receipt['scan_complete']:
            summary += ' ' + reason
    record['summary'] = summary


def _selected_file_path(state):
    lookup = next(record for record in state['completed_subtasks'] if record['task_id'] == 'read_1')
    evidence, = lookup['evidence']
    receipt = json.loads(evidence['result'])
    if evidence['tool'] == 'file_info' and receipt['status'] == 'success' and receipt['kind'] == 'file':
        return receipt['path']
    if evidence['tool'] != 'find_files' or receipt['status'] != 'success' or not receipt['scan_complete']:
        raise ValueError('Missing confirmed file lookup')
    selected, = receipt['files']
    return selected['path']


def _summarize_pdf_lookup(record, receipt):
    record['file_lookup_checked'] = True
    if receipt['status'] != 'success':
        record['summary'] = f"I couldn't locate the requested PDF. {receipt['reason']}"
        return
    if receipt['action'] == 'file_info':
        paths = [receipt['path']] if receipt['kind'] == 'file' else []
    else:
        paths = [file['path'] for file in receipt['files']]
        if len(paths) > 1:
            reason = 'More than one PDF matches. Which one should I use? Repeat the draft request with its full path.'
            record.update(status='partial', summary='\n'.join([reason, *paths]), remaining_work=[reason])
            return
        if not receipt['scan_complete']:
            reason = 'The scan reached its limit. Use the PDF’s full path or search a narrower folder.'
            record.update(status='partial', summary=reason, remaining_work=[reason])
            return
    if paths:
        record['summary'] = f'PDF selected:\n{paths[0]}'
    else:
        reason = 'No readable PDF matched the requested file.'
        record.update(status='failed', summary=reason, error=reason, remaining_work=[reason])


def _summarize_file_excerpt(record, receipt, line_count):
    record['file_lookup_checked'] = True
    if receipt['status'] != 'success':
        record['summary'] = f"I couldn't read the selected file. {receipt['reason']}"
        return
    lines = receipt['text'].splitlines(keepends=True)
    excerpt = ''.join(lines[:line_count]).rstrip('\r\n')
    record['summary'] = 'File excerpt\n' + excerpt if lines else 'The selected file is empty.'
    if receipt['has_more'] and (len(lines) < line_count or
                                len(lines) == line_count and not lines[-1].endswith(('\n', '\r'))):
        reason = 'The requested lines exceeded the 3,000-character preview limit.'
        record['summary'] += '\n' + reason
        record.update(status='partial', remaining_work=[reason])


async def _fixed_read(state, capability):
    """Hard tool boundary: no OS planning model, sends, writes, browser or focus."""
    from tools.gmail_tools import gmail_read_emails, summarize_gmail
    from tools.media_tools import spotify_status
    from tools.file_tools import file_info, find_files, read_text_file, summarize_local_pdf
    from core.media_reporting import summarize_media
    tool = {'gmail_read': gmail_read_emails, 'spotify_status': spotify_status,
            'file_lookup': find_files, 'named_pdf_lookup': find_files, 'absolute_pdf_lookup': file_info,
            'file_excerpt': read_text_file,
            'pdf_summary': summarize_local_pdf}[capability.name]
    arguments = {}
    if capability.name == 'file_lookup':
        arguments = _file_lookup_args(capability.user_clause)
    elif capability.name == 'named_pdf_lookup':
        arguments = _named_pdf_lookup_args(capability.user_clause)
    elif capability.name == 'absolute_pdf_lookup':
        arguments = _absolute_pdf_lookup_args(capability.user_clause)
    elif capability.name == 'file_excerpt':
        arguments = {'path': _selected_file_path(state), 'offset': 0, 'max_chars': 3000}
    elif capability.name == 'pdf_summary':
        arguments = {'path': _selected_file_path(state)}
        if _PDF_SUMMARY.fullmatch(capability.user_clause)['local']:
            arguments['local_only'] = True
    execution = Execution(deadline=time.monotonic() + 55, max_calls=1,
        owner=state['session_id'], request_id=state['request_id'],
        user_goal=capability.user_clause, input_source=state['input_source'])
    token = current_execution.set(execution)
    try:
        reserve_calls([tool.name])
        started = time.monotonic()
        value = await asyncio.wait_for(tool.ainvoke(arguments), timeout=55)
        evidence = record_evidence(tool.name, state['supervisor_task_id'], arguments, value,
                                   time.monotonic() - started)
        record = result_for('os_agent', state, '', evidence=[evidence])
        if capability.name == 'gmail_read':
            summarize_gmail(record)
        elif capability.name == 'file_lookup':
            _summarize_file_lookup(record, json.loads(value), arguments)
        elif capability.name in {'named_pdf_lookup', 'absolute_pdf_lookup'}:
            _summarize_pdf_lookup(record, json.loads(value))
        elif capability.name == 'file_excerpt':
            _summarize_file_excerpt(record, json.loads(value), _excerpt_line_count(capability.user_clause))
        elif capability.name == 'pdf_summary':
            receipt = json.loads(value)
            record['file_lookup_checked'] = True
            if receipt['status'] == 'success':
                record['summary'] = '\n'.join(['PDF summary', receipt['summary'], *receipt['warnings']])
                if receipt['partial']:
                    record.update(status='partial', remaining_work=receipt['warnings'])
            else:
                record['summary'] = receipt['reason']
        else:
            summarize_media(record, capability.user_clause)
        return record
    finally:
        current_execution.reset(token)


async def _worker(state, task, capability):
    # No sibling messages, results or mutation of the shared graph snapshot.
    local = deepcopy(state)
    local['supervisor_task_id'], local['supervisor_task'] = task['id'], task['task']
    local['supervisor_context'] = (
        'Perform only this assigned task. Other workers handle the remaining request.\n'
        + state.get('supervisor_context', ''))
    started = time.monotonic()
    print(f"[TaskScheduler] START task={task['id']} capability={capability.name}")
    try:
        if capability.name == 'research':
            from core.nodes.research_agent import run_research_agent
            output = await run_research_agent(local)
            records = output.get('completed_subtasks', [])
            if len(records) != 1:
                raise ValueError('invalid_worker_result')
            result = AgentResult.model_validate(records[0]).model_dump(exclude_none=True)
            if result['agent'] != task['agent'] or result['task_id'] != task['id']:
                raise ValueError('wrong_worker_result')
        else:
            result = await _fixed_read(local, capability)
    except asyncio.CancelledError:
        print(f"[TaskScheduler] CANCEL task={task['id']}")
        raise
    except Exception as error:
        # Never print exception text: providers may include private URLs/body data.
        print(f"[TaskScheduler] ERROR task={task['id']} type={type(error).__name__}")
        result = AgentResult(agent=task['agent'], task_id=task['id'], status='failed',
            summary=f"The {capability.name.replace('_', ' ')} task could not be completed.",
            error='Independent read failed; no automatic retry.',
            remaining_work=['Independent read failed; no automatic retry.']).model_dump(exclude_none=True)
    print(f"[TaskScheduler] END task={task['id']} status={result['status']} elapsed={time.monotonic() - started:.2f}s")
    return result


async def _run_read_branch(state, task, capability, follow_up):
    result = await _worker(state, task, capability)
    if (follow_up is None or capability.name not in {'file_lookup', 'named_pdf_lookup', 'absolute_pdf_lookup'}
            or result['status'] != 'succeeded'):
        return [result]
    local = {**state, 'completed_subtasks': [*state.get('completed_subtasks', []), result]}
    return [result, await _worker(local, follow_up, _file_follow_up(follow_up))]


def _file_follow_up(task):
    clause = task['task']
    name = 'pdf_summary' if _PDF_SUMMARY.fullmatch(clause) else 'file_excerpt'
    return ReadCapability(name, 'files', clause)


async def run_parallel_tasks(state):
    batch = parallel_batch(state)  # Revalidate at execution, not just routing time.
    if len(batch) != MAX_PARALLEL_TASKS:
        # No tool execution on an invalid/stale batch; never silently drop work.
        raise ValueError('Parallel tasks are no longer eligible')
    file_plan = _file_workflow_plan(state.get('goal'))
    follow_up = file_plan[1] if file_plan and state['task_plan'] == file_plan else None
    workers = [asyncio.create_task(_run_read_branch(state, task, capability, follow_up), name=f"jarvis-read-{task['id']}")
               for task, capability in batch]
    try:
        branches = await asyncio.gather(*workers)
    finally:
        # Parent turn cancellation must drain both workers before returning control.
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    results = [record for branch in branches for record in branch]
    return {'completed_subtasks': results,
            'dispatch_count': state['dispatch_count'] + len(results) - 1}


async def run_selected_read(state):
    # A remaining service read in a mixed plan uses the same fixed tool boundary,
    # even when no second compatible task remains to overlap with it.
    selected = selected_read(state)
    if selected is None:
        raise ValueError('Read task is no longer eligible')
    return {'completed_subtasks': [await _worker(state, *selected)]}


def selected_pdf_draft(state):
    if (state.get('supervisor_task_id') != 'pdf_draft' or state.get('next_agent') != 'os_agent'
            or not _eligible_state(state)):
        return None
    request = _pdf_request(state.get('goal'))
    if not request or request[1] is None or state.get('task_plan') != request[0]:
        return None
    plan, subject = request
    results, _, ready = task_progress(plan, state.get('completed_subtasks', []))
    draft = plan[-1]
    if draft in ready:
        return _PDF_DRAFT.fullmatch(draft['task'])['recipient'], subject, results['read_2']


async def run_pdf_draft(state):
    from core.gmail_drafts import gmail_drafts, outcome, valid_text
    from tools.gmail_tools import mark_gmail_review, summarize_gmail

    selected = selected_pdf_draft(state)
    if selected is None:
        raise ValueError('PDF draft is no longer eligible')
    recipient, subject, source = selected
    owner, request_id = state['session_id'], state['request_id']
    started = time.monotonic()
    evidence = source.get('evidence', [])
    try:
        item, = evidence
        receipt = json.loads(item['result'])
        if (item['tool'] != 'summarize_local_pdf' or item['status'] != 'success'
                or item['call_id'] != 'read_2' or receipt['status'] != 'success'
                or (is_local_pdf_request(state['goal']) and item.get('arguments', {}).get('local_only') is not True)
                or receipt['partial'] is not False or not valid_text(receipt['summary'])):
            raise ValueError('Unusable PDF summary')
    except (KeyError, TypeError, ValueError):
        result = outcome('I could not verify a complete PDF summary for the draft. The existing draft was kept.',
                         code='summary_unavailable', error=True)
    else:
        result = await gmail_drafts.prepare_summary(owner=owner, request_id=request_id,
                                                   recipient=recipient, subject=subject, summary=receipt['summary'])
    evidence = record_evidence('gmail_pdf_summary_draft', 'pdf_draft', {}, result, time.monotonic() - started)
    record = result_for('os_agent', state, '', evidence=[evidence])
    summarize_gmail(record)
    mark_gmail_review(record, owner, request_id)
    return {'completed_subtasks': [record]}
