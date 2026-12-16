"""Scheduler scenarios with synthetic providers only; no accounts/desktop/network."""
import asyncio
from copy import deepcopy
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import StateGraph, END

from core import parallel_tasks as scheduler
from core.agent_contracts import AgentResult, Execution, current_execution
from core.state import JarvisState


GOAL = "Show my latest three Gmail emails and what's playing on Spotify?"


def task(tid, agent, text, deps=()):
    return {'id': tid, 'agent': agent, 'task': text, 'depends_on': list(deps)}


def state_for(goal=GOAL, plan=None, **changes):
    plan = plan or scheduler.fixed_read_plan(goal)
    return {'goal': goal, 'task_plan': plan, 'next_agent': plan[0]['agent'],
        'supervisor_task': plan[0]['task'], 'supervisor_task_id': plan[0]['id'],
        'supervisor_context': 'Original context', 'session_id': 'synthetic-chat',
        'request_id': 'synthetic-request', 'input_source': 'gui_text',
        'dispatch_count': 1, 'completed_subtasks': [], **changes}


def receipt(kind, *, verified=True):
    if kind == 'gmail_read':
        return json.dumps({'status': 'success' if verified else 'error',
            'verified': verified, 'operation': 'gmail_read', 'read_only': True,
            'display': 'Gmail: three synthetic emails.' if verified else 'Gmail is unavailable.'})
    return json.dumps({'status': 'success', 'verified': True, 'operation': 'status',
        'snapshot': {'playback_state': 'playing', 'title': 'Synthetic Song', 'artist': 'Test Artist'},
        'focus_unchanged': True})


def mock_reads(monkeypatch, gmail=None, spotify=None):
    from tools import gmail_tools, media_tools
    gmail = gmail or AsyncMock(return_value=receipt('gmail_read'))
    spotify = spotify or AsyncMock(return_value=receipt('spotify_status'))
    monkeypatch.setattr(gmail_tools, 'gmail_read_emails', SimpleNamespace(name='gmail_read_emails', ainvoke=gmail))
    monkeypatch.setattr(media_tools, 'spotify_status', SimpleNamespace(name='spotify_status', ainvoke=spotify))
    return gmail, spotify


def synthetic_graph():
    """Production topology/node callables with only external context I/O removed."""
    from core.graph import workflow, route_dispatch
    async def context(state):
        return {'dispatch_count': 0, 'task_plan': [], 'supervisor_task_id': '',
                'turn_incomplete': False, 'confirmed_action': None, 'archive_task': None}
    graph = StateGraph(JarvisState)
    for name, spec in workflow.nodes.items():
        graph.add_node(name, context if name == 'fetch_context' else spec.runnable)
    graph.set_entry_point('fetch_context')
    for start, end in workflow.edges:
        graph.add_edge(start, end)
    graph.add_conditional_edges('supervisor_node', route_dispatch, {
        name: name for name in ['research_agent', 'os_agent', 'memory_agent', 'skill_executor',
                               'parallel_executor', 'read_executor', 'pdf_draft_executor', END]})
    return graph.compile(checkpointer=MemorySaver())


@pytest.mark.asyncio
@pytest.mark.parametrize('name,body,opening,edit,expected', [
    ('Taylor', 'the invoice total is 3.000 JOD, including 0.414 JOD in tax.',
     'Draft a WhatsApp message to {name} saying {body}', 'Just the amount.', '3.000 JOD'),
    ('Mira', 'Booking reference: B471\nMeeting time: 10:15',
     'Please compose a WhatsApp message for {name}: {body}', 'Keep only the booking reference.', 'B471'),
])
async def test_reviewed_detail_follows_the_graph_chat_and_a_new_chat_asks(monkeypatch, name, body, opening, edit, expected):
    from langchain_core.messages import HumanMessage
    from unittest.mock import Mock
    from core.nodes import os_agent, supervisor_node
    from core.whatsapp_drafts import WhatsAppDrafts
    from tools import whatsapp_tools

    app = synthetic_graph()
    lookup = Mock(return_value={'operation': 'chat_lookup', 'status': 'success', 'verified': True,
        'matches': [{'name': name, 'kind': 'individual', 'ref': 'c' * 24}], 'has_more': False, '_instance': 'b' * 32})
    sender = Mock(side_effect=AssertionError('Drafts must remain local'))
    drafts = WhatsAppDrafts(lookup, sender=sender)
    model = Mock(side_effect=AssertionError('This exchange must work while cloud billing is disabled'))
    for module in (supervisor_node, os_agent, whatsapp_tools):
        monkeypatch.setattr(module, 'whatsapp_drafts', drafts)
    for module in (supervisor_node, os_agent):
        monkeypatch.setattr(module, 'get_driver', model)
    config = {'configurable': {'thread_id': 'preview-chat'}}
    for i, (goal, ending) in enumerate([(opening.format(name=name, body=body), body),
            ('Where were we?', body), (edit, expected), ('Cancel my WhatsApp draft', 'Nothing was sent.')]):
        inputs = {'messages': [HumanMessage(content=goal, id=str(i))], 'goal': goal, 'completed_subtasks': None,
                  'input_source': 'gui', 'request_id': str(i), 'session_id': 'preview-chat'}
        result = await app.ainvoke(inputs, config)
        reply = result['messages'][-1].content
        assert reply.endswith(ending) and (i == 3 or name in reply)
    other = await app.ainvoke({**inputs, 'goal': edit, 'messages': [HumanMessage(content=edit, id='3')],
        'session_id': 'fresh'}, {'configurable': {'thread_id': 'fresh'}})
    assert 'Which item' in other['messages'][-1].content
    assert drafts.version('fresh') is None
    assert drafts.version('preview-chat') is None
    lookup.assert_called_once_with(name)
    model.assert_not_called()
    sender.assert_not_called()


@pytest.mark.parametrize('goal', [GOAL,
    'Read email 1; check Spotify status',
    'Summarize email 2 and also show Spotify playback status',
    'Spotify status plus list my latest 5 emails'])
def test_exact_independent_service_reads_get_deterministic_plan(goal):
    plan = scheduler.independent_read_plan(goal)
    assert len(plan) == 2
    assert all(t['agent'] == 'os_agent' and not t['depends_on'] for t in plan)
    assert len(scheduler.parallel_batch(state_for(goal, plan))) == 2


@pytest.mark.parametrize('goal', [
    'Read email 1 then check Spotify status',
    'After reading email 1, check Spotify status',
    'Read email 1 and send it to Taylor',
    'Read email 1 and pause Spotify',
    'Read email 1 and set Spotify volume to 30',
    'Show Gmail attachments and check Spotify status',
    'Read my latest 14 emails and check Spotify status',
    'Show my latest 3 emails and read email 1',
    'Read email 1 and summarize it',
    'Find the newest PDF in Downloads and copy it to my Desktop',
    'Find the newest PDF in Downloads then show my latest three Gmail emails',
    'Find the newest TXT in Downloads, read its first five lines, then show my latest three Gmail emails',
    'Draft an email saying "Read email 1 and check Spotify status"',
    r'Copy D:\Read email 1 and check Spotify status.txt',
    'Check https://example.com/ and read email 1',
    'Do not read email 1 and check Spotify status',
    'Read email 1',
])
def test_ambiguous_dependent_or_mutating_requests_keep_serial_planning(goal):
    assert scheduler.fixed_read_plan(goal) is None


@pytest.mark.parametrize('change', [
    {'input_source': 'system'}, {'input_source': ''}, {'session_id': ''}, {'request_id': ''},
    {'pending_confirmation': {'tool': 'kill_process'}}, {'confirmed_action': {'tool': 'kill_process'}},
    {'turn_error': 'cancelled'}, {'turn_attachments': [{'id': 'untrusted-file'}]},
    {'attachment_catalog': {'files': [{'id': 'untrusted-file'}]}}, {'attachment_accessed': True},
    {'dispatch_count': 0}, {'dispatch_count': 10}, {'next_agent': 'FINISH'},
    {'supervisor_task_id': 'missing'},
])
def test_batch_requires_current_human_dispatch_without_confirmation_or_files(change):
    assert scheduler.parallel_batch(state_for(**change)) == []


def test_only_canonical_ready_tasks_and_human_selected_numbers_are_used():
    state = state_for()
    # Legacy dispatch paraphrase cannot replace a canonical task's scope.
    state['supervisor_task'] = 'send a WhatsApp message'
    batch = scheduler.parallel_batch(state)
    assert len(batch) == 2
    assert batch[0][0]['task'] == state['task_plan'][0]['task']
    state['task_plan'][0]['task'] = 'Show my latest ten Gmail emails'
    assert scheduler.parallel_batch(state) == []


def test_cyclic_duplicate_and_fabricated_plans_never_dispatch():
    for kind in ['cycle', 'duplicate', 'unknown']:
        state = state_for()
        plan = state['task_plan']
        if kind == 'cycle':
            plan[0]['depends_on'], plan[1]['depends_on'] = [plan[1]['id']], [plan[0]['id']]
        elif kind == 'duplicate':
            plan[1]['id'] = plan[0]['id']
        else:
            plan[1]['agent'] = 'invented_worker'
        assert not scheduler.parallel_batch(state)


def test_completed_task_and_dependent_task_cannot_be_parallelized():
    state = state_for()
    first, second = state['task_plan']
    second['depends_on'] = [first['id']]
    assert not scheduler.parallel_batch(state)
    state['completed_subtasks'] = [{'task_id': first['id'], 'status': 'failed'}]
    state.update(supervisor_task_id=second['id'])
    assert not scheduler.parallel_batch(state)
    state['completed_subtasks'][0]['status'] = 'succeeded'
    assert scheduler.selected_read(state)[0]['id'] == second['id']


def test_at_most_two_disjoint_resources_and_stable_plan_order():
    plan = [task('web', 'research_agent', 'Find a documentation page'),
        task('mail', 'os_agent', 'Read email 1'), task('music', 'os_agent', 'Check Spotify status')]
    state = state_for('Find documentation and read email 1 and check Spotify status', plan,
        supervisor_task_id='music', next_agent='os_agent')
    batch = scheduler.parallel_batch(state)
    assert [t['id'] for t, _ in batch] == ['web', 'music']
    assert len({cap.resource for _, cap in batch}) == scheduler.MAX_PARALLEL_TASKS == 2


@pytest.mark.parametrize('agent,text', [
    ('os_agent', 'Send an email'), ('memory_agent', 'Read the vault'),
    ('skill:system_report', 'Report system health'), ('os_agent', 'Open Notepad'),
    ('os_agent', 'Create status.txt'), ('os_agent', 'Read WhatsApp messages'),
    ('os_agent', 'Inspect the browser'),
])
def test_unregistered_tasks_do_not_overlap_even_if_described_as_readonly(agent, text):
    plan = [task('unsafe', agent, text), task('music', 'os_agent', 'Check Spotify status')]
    state = state_for('Read email 1 and check Spotify status', plan)
    assert not scheduler.parallel_batch(state)


def test_same_service_and_two_research_workers_do_not_overlap():
    state = state_for()
    state['task_plan'][1]['task'] = state['task_plan'][0]['task']
    assert not scheduler.parallel_batch(state)
    plan = [task('a', 'research_agent', 'Find source A'), task('b', 'research_agent', 'Find source B')]
    assert not scheduler.parallel_batch(state_for('Find source A and source B', plan))


@pytest.mark.asyncio
async def test_two_fixed_tools_really_overlap_with_isolated_execution_and_no_model(monkeypatch):
    started, seen, executions, release = set(), [], [], asyncio.Event()
    async def call(kind):
        execution = current_execution.get()
        started.add(kind)
        executions.append(execution)
        seen.append((kind, execution.user_goal, execution.owner, execution.request_id))
        if len(started) == 2:
            release.set()
        await asyncio.wait_for(release.wait(), 2)
        return receipt(kind)
    async def gmail_call(_): return await call('gmail_read')
    async def spotify_call(_): return await call('spotify_status')
    gmail, spotify = mock_reads(monkeypatch,
        AsyncMock(side_effect=gmail_call), AsyncMock(side_effect=spotify_call))
    state = state_for()
    before = deepcopy(state)
    parent = Execution(deadline=time.monotonic() + 10, max_calls=0)
    token = current_execution.set(parent)
    try:
        output = await scheduler.run_parallel_tasks(state)
        assert current_execution.get() is parent
        assert parent.calls == 0 and parent.evidence == []
    finally:
        current_execution.reset(token)
    assert state == before
    assert len(started) == 2 and executions[0] is not executions[1]
    assert [len(e.evidence) for e in executions] == [1, 1]
    assert all(e.calls == 1 for e in executions)
    assert seen[0][1] == 'Show my latest three Gmail emails'
    assert seen[1][1] == "what's playing on Spotify"
    assert all(s[2:] == ('synthetic-chat', 'synthetic-request') for s in seen)
    gmail.assert_awaited_once_with({})
    spotify.assert_awaited_once_with({})
    assert output['dispatch_count'] == 2
    records = output['completed_subtasks']
    assert all(r['status'] == 'succeeded' for r in records)
    assert [r['evidence'][0]['tool'] for r in records] == ['gmail_read_emails', 'spotify_status']


@pytest.mark.asyncio
async def test_worker_failure_keeps_successful_sibling_without_retry_or_exception_payload(monkeypatch, capsys):
    gmail, spotify = mock_reads(monkeypatch, AsyncMock(side_effect=RuntimeError('private-token-and-email-body')))
    output = await scheduler.run_parallel_tasks(state_for())
    records = output['completed_subtasks']
    assert [r['status'] for r in records] == ['failed', 'succeeded']
    assert 'Synthetic Song' in records[1]['summary']
    gmail.assert_awaited_once()
    spotify.assert_awaited_once()
    assert 'private-token' not in json.dumps(output) + capsys.readouterr().out


@pytest.mark.asyncio
async def test_cancel_drains_both_workers_and_does_not_run_dependent_steps(monkeypatch):
    started, stopped, all_started = set(), set(), asyncio.Event()
    async def block(kind):
        started.add(kind)
        if len(started) == 2: all_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            stopped.add(kind)
    async def gmail_call(_): return await block('gmail')
    async def spotify_call(_): return await block('spotify')
    gmail, spotify = mock_reads(monkeypatch, AsyncMock(side_effect=gmail_call), AsyncMock(side_effect=spotify_call))
    state = state_for()
    state['task_plan'].append(task('later', 'memory_agent', 'Save results', ['read_1', 'read_2']))
    running = asyncio.create_task(scheduler.run_parallel_tasks(state))
    await asyncio.wait_for(all_started.wait(), 2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert stopped == started == {'gmail', 'spotify'}
    assert current_execution.get() is None
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith('jarvis-read-') and not t.done()]
    assert not state['completed_subtasks']


@pytest.mark.asyncio
async def test_research_snapshot_is_private_and_completion_order_does_not_reorder_results(monkeypatch):
    from core.nodes import research_agent
    original = state_for('Find a source and check Spotify status', [
        task('web', 'research_agent', 'Find a source'), task('music', 'os_agent', 'Check Spotify status')])
    snapshot = deepcopy(original)
    music_done = asyncio.Event()
    async def read_music(_):
        music_done.set()
        return receipt('spotify_status')
    mock_reads(monkeypatch, spotify=AsyncMock(side_effect=read_music))
    async def research(local):
        assert local['goal'] == original['goal']
        local['task_plan'][0]['task'] = 'mutated local copy'
        local['completed_subtasks'].append({'private': True})
        await asyncio.wait_for(music_done.wait(), 2)
        return {'completed_subtasks': [AgentResult(agent='research_agent', task_id='web',
            status='failed', summary='Synthetic search unavailable.', error='Search unavailable').model_dump(exclude_none=True)]}
    monkeypatch.setattr(research_agent, 'run_research_agent', research)
    result = await scheduler.run_parallel_tasks(original)
    assert original == snapshot
    assert [r['task_id'] for r in result['completed_subtasks']] == ['web', 'music']


@pytest.mark.asyncio
async def test_remaining_read_uses_fixed_tool_after_pair_and_shared_state_stays_serial(monkeypatch):
    from core.nodes import supervisor_node as supervisor, research_agent
    from core.graph import route_dispatch
    mock_reads(monkeypatch)
    plan = [task('web', 'research_agent', 'Find source'), task('mail', 'os_agent', 'Read email 1'),
        task('music', 'os_agent', 'Check Spotify status'),
        task('save', 'memory_agent', 'Save results', ['web', 'mail', 'music'])]
    state = state_for('Find source and read email 1 and check Spotify status', plan)
    async def research(_):
        return {'completed_subtasks': [AgentResult(agent='research_agent', task_id='web',
            status='succeeded', summary='Synthetic research', evidence_checked=True).model_dump(exclude_none=True)]}
    monkeypatch.setattr(research_agent, 'run_research_agent', research)
    assert route_dispatch(state) == 'parallel_executor'
    output = await scheduler.run_parallel_tasks(state)
    state.update(output)
    dispatch = await supervisor.run_supervisor(state)
    state.update(dispatch)
    assert dispatch['supervisor_task_id'] == 'music'
    assert route_dispatch(state) == 'read_executor'
    output = await scheduler.run_selected_read(state)
    state['completed_subtasks'].extend(output['completed_subtasks'])
    dispatch = await supervisor.run_supervisor(state)
    state.update(dispatch)
    assert dispatch['supervisor_task_id'] == 'save'
    assert route_dispatch(state) == 'memory_agent'
    assert state['dispatch_count'] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('failed', [False, True])
async def test_real_graph_edges_have_one_combined_reply_and_per_chat_checkpoints(monkeypatch, failed):
    from core.nodes import supervisor_node as supervisor
    app = synthetic_graph()
    mock_reads(monkeypatch, AsyncMock(return_value=receipt('gmail_read', verified=not failed)))
    no_model = AsyncMock(side_effect=AssertionError('No coordinator model is needed for fixed reads'))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: SimpleNamespace(ainvoke=no_model))
    initial = state_for(dispatch_count=0, task_plan=[], next_agent='', supervisor_task_id='',
        completed_subtasks=None, messages=[])
    chunks = [chunk async for chunk in app.astream(initial, config={'configurable': {'thread_id': 'chat-a'}})]
    replies = [m.content for c in chunks for o in c.values() if isinstance(o, dict)
               for m in o.get('messages', []) if isinstance(m, AIMessage)]
    assert len(replies) == 1
    assert 'Synthetic Song' in replies[0]
    assert ('Gmail is unavailable.' if failed else 'Gmail: three synthetic emails.') in replies[0]
    assert 'Request incomplete, sir.' not in replies[0]
    final = (await app.aget_state({'configurable': {'thread_id': 'chat-a'}})).values
    assert len(final['completed_subtasks']) == final['dispatch_count'] == 2
    assert bool(final.get('turn_incomplete')) == failed
    other = await app.aget_state({'configurable': {'thread_id': 'chat-b'}})
    assert not other.values
    no_model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('has_pdf', [True, False])
async def test_newest_file_lookup_and_gmail_run_together(monkeypatch, tmp_path, has_pdf):
    from core import file_operations
    from core.nodes import supervisor_node as supervisor
    from tools import file_tools

    goal = 'Find the newest PDF in Downloads and show my latest three Gmail emails'
    (tmp_path / 'ignore.txt').touch()
    if has_pdf:
        older = tmp_path / 'old.pdf'
        older.touch()
        os.utime(older, (1_000_000_000, 1_000_000_000))
        (tmp_path / 'recent.PDF').touch()
    monkeypatch.setattr(file_operations, 'user_folder', lambda _: tmp_path)
    gmail_started = asyncio.Event()
    lookup_finished = asyncio.Event()
    real_lookup = file_tools.find_files.ainvoke

    async def lookup(arguments):
        await asyncio.wait_for(gmail_started.wait(), 3)
        try:
            return await real_lookup(arguments)
        finally:
            lookup_finished.set()

    async def gmail(_):
        gmail_started.set()
        await asyncio.wait_for(lookup_finished.wait(), 3)
        return receipt('gmail_read')

    monkeypatch.setattr(file_tools, 'find_files', SimpleNamespace(name='find_files', ainvoke=lookup))
    mock_reads(monkeypatch, AsyncMock(side_effect=gmail))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('Both clauses have fixed read tools'))

    app = synthetic_graph()
    output = await app.ainvoke(state_for(goal, dispatch_count=0, task_plan=[], completed_subtasks=None,
                                        messages=[]), config={'configurable': {'thread_id': 'file-lookup'}})
    lookup_result, gmail_result = output['completed_subtasks']
    assert lookup_result['status'] == ('succeeded' if has_pdf else 'failed')
    assert gmail_result['status'] == 'succeeded'
    assert output['turn_incomplete'] is not has_pdf
    assert len(output['messages']) == 1
    reply = output['messages'][0].content
    assert ('recent.PDF' if has_pdf else 'I found no PDF files') in reply
    assert 'Gmail: three synthetic emails.' in reply
    assert 'old.pdf' not in reply and 'ignore.txt' not in reply

    dependent = task('use-file', 'os_agent', 'Use the selected file', ['read_1'])
    plan = [*output['task_plan'], dependent]
    _, _, ready = scheduler.task_progress(plan, output['completed_subtasks'])
    assert ready == ([dependent] if has_pdf else [])


@pytest.mark.asyncio
@pytest.mark.parametrize('has_file', [True, False])
async def test_excerpt_waits_for_lookup_but_not_gmail(monkeypatch, tmp_path, has_file):
    from core import file_operations
    from core.nodes import supervisor_node as supervisor
    from tools import file_tools

    goal = ('Find the newest TXT file in Downloads, read its first five lines, '
            'and show my latest three Gmail emails.')
    selected = tmp_path / 'latest.txt'
    if has_file:
        selected.write_text('one\ntwo\nthree\nfour\nfive\nsix\n', encoding='utf-8')
    monkeypatch.setattr(file_operations, 'user_folder', lambda _: tmp_path)
    gmail_started = asyncio.Event()
    branch_finished = asyncio.Event()
    lookup_finished = False
    find = file_tools.find_files.ainvoke
    read = file_tools.read_text_file.ainvoke

    async def lookup(arguments):
        nonlocal lookup_finished
        await asyncio.wait_for(gmail_started.wait(), 3)
        result = await find(arguments)
        lookup_finished = True
        if not has_file:
            branch_finished.set()
        return result

    async def excerpt(arguments):
        assert lookup_finished and arguments['path'] == str(selected.resolve())
        result = await read(arguments)
        branch_finished.set()
        return result

    async def gmail(_):
        gmail_started.set()
        await asyncio.wait_for(branch_finished.wait(), 3)
        return receipt('gmail_read')

    read_excerpt = AsyncMock(side_effect=excerpt)
    monkeypatch.setattr(file_tools, 'find_files', SimpleNamespace(name='find_files', ainvoke=lookup))
    monkeypatch.setattr(file_tools, 'read_text_file', SimpleNamespace(name='read_text_file', ainvoke=read_excerpt))
    mock_reads(monkeypatch, AsyncMock(side_effect=gmail))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('Fixed read workflow should not call a model'))

    app = synthetic_graph()
    output = await app.ainvoke(state_for(goal, dispatch_count=0, task_plan=[], completed_subtasks=None,
                                        messages=[]), config={'configurable': {'thread_id': 'file-excerpt'}})
    assert output['task_plan'][1]['depends_on'] == ['read_1']
    assert len(output['messages']) == 1
    reply = output['messages'][0].content
    assert 'Gmail: three synthetic emails.' in reply
    if has_file:
        read_excerpt.assert_awaited_once()
        assert [r['task_id'] for r in output['completed_subtasks']] == ['read_1', 'read_2', 'read_3']
        assert output['dispatch_count'] == 3 and not output['turn_incomplete']
        assert 'one\ntwo\nthree\nfour\nfive' in '\n'.join(reply.splitlines()) and 'six' not in reply
    else:
        read_excerpt.assert_not_awaited()
        assert output['dispatch_count'] == 2 and output['turn_incomplete']
        assert 'I found no TXT files' in reply and 'Not completed: read its first five lines' in reply


@pytest.mark.asyncio
@pytest.mark.parametrize('pdf_kind', ['text', 'repair', 'invalid', 'blank', 'encrypted'])
async def test_local_pdf_summary_uses_selected_file_and_keeps_gmail_result(monkeypatch, tmp_path, pdf_kind):
    from config import settings
    from core import file_operations
    from core.nodes import supervisor_node as supervisor
    from tests.test_gmail_attachment_reading import pdf_bytes
    from tools import file_tools

    goal = 'Find the newest PDF in Downloads, summarize it, and show my latest three Gmail emails.'
    selected = tmp_path / 'selected.pdf'
    selected.write_bytes(pdf_bytes('' if pdf_kind == 'blank' else 'Workshop starts Monday.',
                                   encrypted=pdf_kind == 'encrypted'))
    monkeypatch.setattr(file_operations, 'user_folder', lambda _: tmp_path)
    gmail_started = asyncio.Event()
    pdf_finished = asyncio.Event()
    real_summary = file_tools.summarize_local_pdf.ainvoke

    async def summarize(arguments):
        assert arguments['path'] == str(selected.resolve())
        await asyncio.wait_for(gmail_started.wait(), 3)
        try:
            return await real_summary(arguments)
        finally:
            pdf_finished.set()

    async def gmail(_):
        gmail_started.set()
        await asyncio.wait_for(pdf_finished.wait(), 20)
        return receipt('gmail_read')

    calls = []

    async def model(messages, **kwargs):
        data = json.loads(messages[-1].content)
        assert set(data) == {'mode', 'user_request', 'partial_extraction', 'source_lines'}
        assert data['user_request'] == 'Summarize this PDF.'
        support = next(row['id'] for row in data['source_lines'] if 'Workshop starts Monday.' in row['text'])
        calls.append(messages[0].content)
        answer = 'The workshop starts Monday.'
        if pdf_kind == 'invalid' or (pdf_kind == 'repair' and len(calls) == 1):
            answer = 'The workshop starts Monday at 9.'
        return AIMessage(content=json.dumps({'found': True, 'answer': answer, 'source_lines': [support]}))

    model_call = AsyncMock(side_effect=model)
    monkeypatch.setattr(settings, 'get_driver', lambda: SimpleNamespace(ainvoke=model_call))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('No planning model needed'))
    monkeypatch.setattr(file_tools, 'summarize_local_pdf', SimpleNamespace(name='summarize_local_pdf', ainvoke=summarize))
    mock_reads(monkeypatch, AsyncMock(side_effect=gmail))
    output = await synthetic_graph().ainvoke(
        state_for(goal, dispatch_count=0, task_plan=[], completed_subtasks=None, messages=[]),
        config={'configurable': {'thread_id': 'pdf-summary'}})

    assert len(output['messages']) == 1 and output['dispatch_count'] == 3
    reply = output['messages'][0].content
    assert 'Gmail: three synthetic emails.' in reply
    assert [record['status'] for record in output['completed_subtasks']] == [
        'succeeded', 'succeeded' if pdf_kind in {'text', 'repair'} else 'failed', 'succeeded']
    if pdf_kind in {'text', 'repair'}:
        assert model_call.await_count == (2 if pdf_kind == 'repair' else 1)
        assert 'The workshop starts Monday.' in reply
    elif pdf_kind == 'invalid':
        assert model_call.await_count == 2
        assert 'numbers missing from its cited lines' in reply
        assert 'PDF excerpt (verbatim):\n[Page 1]\nWorkshop starts Monday.' in reply
    else:
        model_call.assert_not_awaited()
        assert ('no extractable text' if pdf_kind == 'blank' else 'password-protected') in reply
    if pdf_kind in {'repair', 'invalid'}:
        assert 'Give a qualitative overview. Leave out all numbers' in calls[1]
        assert 'key amounts and relevant dates' not in calls[1]
        assert 'starts Monday at 9' not in reply


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['complete', 'partial', 'no_prose'])
@pytest.mark.parametrize('local_only', [False, True])
async def test_pdf_draft_with_local_formatter(monkeypatch, tmp_path, case, local_only):
    from config import settings
    from core import file_operations, gmail_drafts, memory
    from core.nodes import supervisor_node as supervisor
    from tests.test_gmail_attachment_reading import pdf_bytes
    from tools import gmail_tools

    sentence = 'Our community garden relies on rainwater collected from the roof.'
    pages = {'complete': [sentence], 'partial': [sentence, ''], 'no_prose': ['SKU   Qty   1234']}
    (tmp_path / 'Garden.pdf').write_bytes(pdf_bytes(*pages[case]))
    monkeypatch.setattr(file_operations, 'user_folder', lambda _: tmp_path)
    model = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(settings, 'get_driver', lambda: SimpleNamespace(ainvoke=model))
    account = {'sub': 'test-sender', 'email': 'linked@example.com', 'email_verified': True}
    sender = AsyncMock()
    drafts = gmail_drafts.GmailDrafts(sender=sender, account_loader=lambda: account)
    for module in (gmail_drafts, gmail_tools, supervisor):
        monkeypatch.setattr(module, 'gmail_drafts', drafts)
    goal = 'Find Garden.pdf in Downloads and draft an email to me with its summary. Use “Garden” as the subject.'
    if local_only:
        goal = 'Summarize "Garden.pdf" in Downloads locally, then draft an email to me with its summary. Use “Garden” as the subject.'
    output = await synthetic_graph().ainvoke(
        state_for(goal, dispatch_count=0, task_plan=[], completed_subtasks=None, messages=[]),
        config={'configurable': {'thread_id': 'pdf-timeout'}})
    reply = output['messages'][0].content
    sender.assert_not_called()
    if local_only:
        model.assert_not_awaited()
        assert output['messages'][0].response_metadata['local_pdf']
        assert not memory.should_commit(output)
        assert 'locally' in reply
    else:
        model.assert_awaited_once()
        assert 'timed out' in reply
    if case == 'complete':
        draft = drafts.entries['synthetic-chat']['draft']
        assert draft['to'] == account['email'] and draft['subject'] == 'Garden'
        assert draft['body'] == 'Selected sentences from the PDF:\n\n' + sentence
        assert draft['reviewed_request'] and not output['turn_incomplete']
    else:
        assert output['turn_incomplete'] and 'synthetic-chat' not in drafts.entries


def test_standalone_local_pdf_plan_and_missing_target():
    plan = scheduler.fixed_read_plan('Summarize “D:\\Reports\\workshop.pdf” offline.')
    assert [step['task'] for step in plan] == [
        'Summarize “D:\\Reports\\workshop.pdf”', 'Summarize the PDF locally',
    ]
    assert scheduler.is_local_pdf_request('Summarize this PDF locally.')
    assert scheduler.fixed_read_plan('Summarize this PDF locally.') is None
    assert not scheduler.is_local_pdf_request('Find “offline.pdf” in Downloads and draft an email to me with its summary.')


@pytest.mark.asyncio
@pytest.mark.parametrize('provider_reason', ['BILLING_DISABLED', 'ACCESS_TOKEN_SCOPE_INSUFFICIENT'])
async def test_local_pdf_summary_with_wrapped_provider_denial(monkeypatch, provider_reason):
    from google.genai.errors import ClientError
    from core import file_operations, gmail_attachment_reader as reader
    from tools.file_tools import summarize_local_pdf

    table = ['Parts estimate', 'Description  Qty  Price  Total', 'Hinges  2  4.25  8.50', 'Grand total: EUR 8.50']
    text = '\n'.join(['[Page 1]', *table, 'Contact the office for help.'])
    error = RuntimeError('Wrapped provider failure')
    error.__cause__ = ClientError(403, {'error': {'message': 'PRIVATE', 'details': [{'reason': provider_reason}]}})
    monkeypatch.setattr(file_operations, 'read_local_pdf_bytes', lambda path: b'sample')
    monkeypatch.setattr(reader, 'extract_attachment', AsyncMock(return_value={
        'status': 'success', 'text': text, 'partial': False, 'warnings': []}))
    monkeypatch.setattr(reader, 'answer_attachment', AsyncMock(side_effect=error))
    receipt = json.loads(await summarize_local_pdf.ainvoke({'path': 'Estimate.pdf'}))
    assert 'PRIVATE' not in str(receipt)
    if provider_reason == 'BILLING_DISABLED':
        assert receipt['status'] == 'success' and receipt['partial'] is False
        assert receipt['summary'] == 'The document lists a total of 8.50 EUR.'
        assert 'billing is disabled' in receipt['warnings'][0]
        assert 'labels and amounts' in receipt['warnings'][0]
    else:
        assert receipt['status'] == 'error' and 'summary' not in receipt


def test_total_fallback_needs_an_unambiguous_single_page():
    from tools.file_tools import _pdf_table_fallback

    rows = '[Page 1]\nParts estimate\nPrice  Total\nParts  2  10\nTotal 20'
    assert _pdf_table_fallback(rows + '\nTotal 50') is None
    assert _pdf_table_fallback(rows + '\n[Page 2]\nAdditional charges.') is None
    assert _pdf_table_fallback('[Page 1]\nTotal 20') is None
    assert _pdf_table_fallback(rows) == ('Selected lines from the PDF:\n\n' + rows.split('\n', 1)[1], True)


@pytest.mark.parametrize(('total', 'row', 'expected'), [
    ('Total 42.50', 'Desk lamp  40.00  2.50  42.50',
     'The invoice lists a total of 42.50 CAD for Desk lamp, including 2.50 CAD in sales tax.'),
    ('Total 42.50', 'Desk lamp  41.00  2.50  42.50', None),
    ('Total 42.50', 'Desk lamp  2  40.00  2.50  42.50', None),
    ('Total 40.00', 'Desk lamp  40.00  2.50  42.50', None),
    ('Total 42.50 EUR', 'Desk lamp  40.00  2.50  42.50',
     'The invoice lists a total of 42.50 EUR.'),
    ('Amount due:CAD 12.50', 'Desk lamp  40.00  2.50  42.50',
     'The invoice lists an amount due of 12.50 CAD.'),
])
def test_invoice_total_sentence_preserves_labeled_amounts(total, row, expected):
    from tools.file_tools import _pdf_table_fallback

    text = '\n'.join(['[Page 1]', 'Tax Invoice', 'Description Price (CAD) Sales Tax (CAD) Total (CAD)', row, total])
    summary, quoted = _pdf_table_fallback(text)
    if expected:
        assert summary == expected and not quoted
    else:
        assert quoted and summary.endswith(total)


def test_invoice_total_sentence_supports_an_explicit_amount_without_a_table():
    from tools.file_tools import _pdf_table_fallback

    assert _pdf_table_fallback('[Page 1]\nTax Invoice\nGrand total: USD 1,250.00') == (
        'The invoice lists a total of 1,250.00 USD.', False)


@pytest.mark.asyncio
@pytest.mark.parametrize('selection,pdf_status,recipient', [
    ('newest_with_gmail', 'success', 'me'), ('newest_with_gmail', 'success', 'other@example.com'),
    ('newest_with_gmail', 'failed', 'me'), ('newest_with_gmail', 'partial', 'me'),
    ('newest', 'success', 'me'), ('newest', 'success', 'other@example.com'),
    ('newest', 'failed', 'me'), ('newest', 'partial', 'me'),
    ('named', 'success', 'me'), ('named_unquoted', 'success', 'other@example.com'),
    ('path', 'success', 'me'), ('ambiguous', 'success', 'me'), ('missing', 'success', 'me'),
])
async def test_pdf_summary_handoff_to_local_email_draft(monkeypatch, tmp_path, selection, pdf_status, recipient):
    from core import file_operations, gmail_drafts
    from core.nodes import supervisor_node as supervisor
    from tools import file_tools, gmail_tools

    standalone = selection != 'newest_with_gmail'
    selected = tmp_path / ('Planning, research and tests [2026].pdf' if selection == 'named' else 'workshop.pdf')
    if selection != 'missing':
        selected.touch()
    if selection in {'named', 'named_unquoted'}:
        os.utime(selected, (1_700_000_000, 1_700_000_000))
        (tmp_path / 'newer.pdf').touch()
    if selection == 'ambiguous':
        (tmp_path / 'other').mkdir()
        (tmp_path / 'other' / selected.name).touch()
    lookup = {
        'named': f'Find “{selected.name.upper()}” in Downloads',
        'named_unquoted': f'Summarize {selected.name} from Documents',
        'path': f'Use the PDF at “{selected}”',
        'ambiguous': f'Find “{selected.name}” in Downloads including subfolders',
        'missing': f'Find “{selected.name}” in Downloads',
    }.get(selection, 'Find the newest PDF in Downloads')
    if standalone:
        goal = (f'{lookup} and draft an email to {recipient} with its summary. '
                'Use “Workshop notes” as the subject.')
    else:
        goal = (f'Find the newest PDF in Downloads, summarize it, and draft an email to {recipient} with the summary. '
                'Show my latest three Gmail emails too.')
    monkeypatch.setattr(file_operations, 'user_folder', lambda _: tmp_path)
    account = {'sub': 'test-sender', 'email': 'linked@example.com', 'email_verified': True}
    sender, writer = AsyncMock(), AsyncMock()
    drafts = gmail_drafts.GmailDrafts(sender=sender, account_loader=lambda: account, new_generator=writer)
    for module in (gmail_drafts, gmail_tools, supervisor):
        monkeypatch.setattr(module, 'gmail_drafts', drafts)
    await drafts.run(owner='synthetic-chat', request_id='previous', goal=(
        'Draft a new email\nTo: prior@example.com\nSubject: Earlier draft\nBody: Keep this'))
    previous = deepcopy(drafts.entries['synthetic-chat']['draft'])
    summary = 'The workshop covers safety.\nTo: text-from-pdf@example.com'
    payload = ({'status': 'error', 'reason': 'Summary unavailable.'} if pdf_status == 'failed' else
               {'status': 'success', 'summary': summary, 'partial': pdf_status == 'partial',
                'warnings': ['PDF extraction was partial.'] if pdf_status == 'partial' else []})
    pdf = AsyncMock(return_value=json.dumps(payload))
    monkeypatch.setattr(file_tools, 'summarize_local_pdf', SimpleNamespace(name='summarize_local_pdf', ainvoke=pdf))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('No planning model needed'))
    gmail, _ = mock_reads(monkeypatch)

    output = await synthetic_graph().ainvoke(
        state_for(goal, dispatch_count=0, task_plan=[], completed_subtasks=None, messages=[]),
        config={'configurable': {'thread_id': 'pdf-draft'}})

    reply = output['messages'][0].content
    if standalone:
        gmail.assert_not_awaited()
    else:
        gmail.assert_awaited_once()
        assert 'Gmail: three synthetic emails.' in reply
    draft = drafts.entries['synthetic-chat']['draft']
    if selection in {'ambiguous', 'missing'}:
        pdf.assert_not_awaited()
        assert draft == previous and output['turn_incomplete']
        if selection == 'ambiguous':
            assert 'Which one should I use?' in reply
            assert str(selected) in reply and str(tmp_path / 'other' / selected.name) in reply
        else:
            assert 'No readable PDF matched' in reply
    elif pdf_status == 'success':
        pdf.assert_awaited_once_with({'path': str(selected.resolve())})
        expected_address = account['email'] if recipient == 'me' else recipient
        assert draft['to'] == expected_address and draft['body'] == summary
        subject = 'Workshop notes' if standalone else 'PDF Summary'
        assert draft['subject'] == subject
        assert f'Subject: {subject}' in reply and f'To: {expected_address}' in reply
        assert draft['reviewed_request'] == 'synthetic-request'
        assert output['dispatch_count'] == (3 if standalone else 4) and not output['turn_incomplete']
    else:
        pdf.assert_awaited_once_with({'path': str(selected.resolve())})
        assert draft == previous
        assert 'Not completed: draft an email' in reply and output['turn_incomplete']
    sender.assert_not_called()
    writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_gmail_read_adapter_uses_human_clause_and_only_mocked_get_requests(monkeypatch):
    import httpx
    from tools import gmail_tools, media_tools
    from tests.test_gmail_reading import make_reader, default_transport
    from tests.test_gmail_connection import ACCOUNT
    def transport(request):
        if request.url.path.endswith('/profile'):
            return httpx.Response(200, json={'emailAddress': ACCOUNT['email']})
        return default_transport(request)
    reader, requests = make_reader(transport)
    assert reader.search('', 2, owner='synthetic-chat', goal='Show my latest two emails')['verified']
    requests.clear()
    monkeypatch.setattr(gmail_tools, 'gmail_reads', reader)
    monkeypatch.setattr(media_tools, 'spotify_status', SimpleNamespace(
        name='spotify_status', ainvoke=AsyncMock(return_value=receipt('spotify_status'))))
    state = state_for('Read email 1 and check Spotify status')
    result = await scheduler.run_parallel_tasks(state)
    assert len(requests) == 1  # Only the selected message; no fresh search/other message.
    assert all(r.method == 'GET' for r in requests)
    assert requests[-1].url.path.endswith('/messages/abc1')
    assert all('/attachments/' not in r.url.path for r in requests)
    mail = result['completed_subtasks'][0]
    assert mail['status'] == 'succeeded' and 'the meeting is tomorrow' in mail['summary']
    assert reader.has_context('synthetic-chat') and not reader.has_context('another-chat')


@pytest.mark.asyncio
async def test_failed_pair_does_not_unlock_dependent_memory_write(monkeypatch):
    from core.nodes import supervisor_node as supervisor
    mock_reads(monkeypatch, AsyncMock(return_value=receipt('gmail_read', verified=False)))
    state = state_for()
    state['task_plan'].append(task('write', 'memory_agent', 'Save both results', ['read_1', 'read_2']))
    state.update(await scheduler.run_parallel_tasks(state))
    result = await supervisor.run_supervisor(state)
    assert result['next_agent'] == 'FINISH' and result['turn_incomplete']
    assert 'Synthetic Song' in result['messages'][0].content
    assert 'Not completed: Save both results' in result['messages'][0].content


@pytest.mark.asyncio
async def test_service_cancellation_drains_pair_and_queue_does_not_launch_next_turn_early(monkeypatch):
    from core.agent_service import AgentService
    from core.events import TurnResponse, TurnError, TurnEnded
    from core.nodes import supervisor_node as supervisor
    from core.nodes import memory_node
    started, cleaned, both_started = set(), set(), asyncio.Event()
    async def call(kind):
        started.add(kind)
        if len(started) == 2: both_started.set()
        try: await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.add(kind)
    async def gmail(_): return await call('gmail')
    async def spotify(_): return await call('spotify')
    mock_reads(monkeypatch, AsyncMock(side_effect=gmail), AsyncMock(side_effect=spotify))
    monkeypatch.setattr(memory_node, 'commit_memory', AsyncMock())
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('No planner needed'))
    service = AgentService(synthetic_graph(), 'synthetic-chat', asyncio.get_running_loop())
    events = service.subscribe()
    dispatch = asyncio.create_task(service.run())
    try:
        rid = service.submit_turn(GOAL, 'gui_text')
        await asyncio.wait_for(both_started.wait(), 2)
        service.cancel_turn(rid)
        await asyncio.wait_for(service.drain(), 2)
        delivered = []
        while not events.empty(): delivered.append(events.get_nowait())
        assert cleaned == {'gmail', 'spotify'}
        assert not any(isinstance(e, TurnResponse) and e.request_id == rid for e in delivered)
        assert sum(isinstance(e, TurnEnded) and e.request_id == rid for e in delivered) == 1
        assert any(isinstance(e, TurnError) and e.interrupted for e in delivered)
        memory_node.commit_memory.assert_not_awaited()
        # A later valid turn still works and is not a resume of the cancelled plan.
        mock_reads(monkeypatch)
        next_rid = service.submit_turn(GOAL, 'gui_text')
        await asyncio.wait_for(service.drain(), 2)
        delivered = []
        while not events.empty(): delivered.append(events.get_nowait())
        assert sum(isinstance(e, TurnResponse) and e.request_id == next_rid for e in delivered) == 1
    finally:
        dispatch.cancel()
        await asyncio.gather(dispatch, return_exceptions=True)
