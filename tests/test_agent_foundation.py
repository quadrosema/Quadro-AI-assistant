"""Regression scenarios through the real coordinator and specialist subgraphs.

Providers and OS tools are replaced; no desktop actions, network or real vault writes.
"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import StateGraph, END
from core.state import JarvisState
from core.agent_contracts import record_evidence, AgentResult, Execution, current_execution
from core.nodes._base_agent import run_agent_subgraph
from core.nodes import supervisor_node as supervisor, research_agent as research, os_agent as os_node, memory_agent as memory_node
from core.utils import is_affirmation
from core.task_plan import validate_plan


def model(*responses):
    driver = MagicMock()
    driver.bind.return_value = driver
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=responses)
    return driver


def tool(name, result):
    fn = MagicMock()
    fn.name = name
    fn.ainvoke = AsyncMock(return_value=json.dumps(result))
    return fn


def task(id, agent, description, deps=()):
    return {'id':id, 'agent':agent, 'task':description, 'depends_on':list(deps)}


@pytest.mark.parametrize('text', ["yes, but don't close it", 'yes; actually no',
    'sure, wait', 'yes if it has saved', 'confirm unless it is busy', 'yes, never mind'])
@pytest.mark.asyncio
async def test_withdrawn_confirmation_never_runs_destructive_tool(text):
    fn = tool('kill_process', {'status':'success'})
    assert not is_affirmation(text)
    result = await os_node.safe_os_tool_call(fn, fn.name,
        {'process_name':'notepad', 'confirmation':True}, {'user_goal':text})
    assert 'CONFIRM_REQUIRED' in result
    fn.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_turn_veto_consumes_pending_action(monkeypatch):
    driver = model(AIMessage(content='{"next":"FINISH","synthesis":"Cancelled, sir."}'))
    monkeypatch.setattr(supervisor, 'get_driver', lambda:driver)
    output = await supervisor.run_supervisor({'goal':"yes, but don't close it", 'turn_count':2,
        'pending_confirmation':{'tool':'kill_process', 'args':{'process_name':'notepad'}, 'turn':1}})
    assert output['next_agent'] == 'FINISH'
    assert output['pending_confirmation'] is None
    assert not output.get('confirmed_action')


@pytest.mark.parametrize('reply', ['yes, open Calculator', 'yes, kill Chrome', 'yes, leave it open'])
def test_new_command_or_changed_target_is_not_a_pending_confirmation(reply):
    assert not is_affirmation(reply)


@pytest.mark.asyncio
async def test_supervisor_consolidates_fragmented_comparison_before_execution(monkeypatch):
    plan = [task('t1', 'research_agent', 'Research SearXNG'),
            task('t2', 'research_agent', 'Research Crawl4AI'),
            task('t3', 'research_agent', 'Compare them', ['t1', 't2'])]
    driver = model(AIMessage(content=json.dumps({'next': 'research_agent', 'task_id': 't2',
        'task': plan[1]['task'], 'plan': plan})))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: driver)
    goal = 'Deep research: compare SearXNG and Crawl4AI using official documentation, including local/free operation.'
    output = await supervisor.run_supervisor({'goal': goal})
    assert len(output['task_plan']) == 1
    assert output['supervisor_task'] == goal and output['supervisor_task_id'] == 't1'


@pytest.mark.asyncio
async def test_supervisor_consolidates_browser_open_and_download_before_execution(monkeypatch):
    plan = [task('t1', 'os_agent', 'Open http://127.0.0.1:8766/ in the background browser'),
            task('t2', 'os_agent', r'Download the test file to D:\Example\download.txt', ['t1'])]
    driver = model(AIMessage(content=json.dumps({'next': 'os_agent', 'task_id': 't1',
                                                'task': plan[0]['task'], 'plan': plan})))
    monkeypatch.setattr(supervisor, 'get_driver', lambda: driver)
    goal = r'In your background browser open http://127.0.0.1:8766/ and download the test file to D:\Example\download.txt'
    output = await supervisor.run_supervisor({'goal': goal})
    assert output['task_plan'] == [{**plan[0], 'task': goal}]
    assert output['supervisor_task'] == goal


def test_browser_consolidation_preserves_mixed_and_desktop_dependencies():
    from core.task_plan import consolidate_browser_plan
    mixed = [task('t1', 'research_agent', 'Find a website'),
             task('t2', 'os_agent', 'Open the website', ['t1'])]
    desktop = [task('t1', 'os_agent', 'Open Notepad'),
               task('t2', 'os_agent', 'Download from the website', ['t1'])]
    assert consolidate_browser_plan(mixed, 'Find a website and open it') == mixed
    assert consolidate_browser_plan(desktop, 'Open Notepad and download from the website') == desktop


def test_dispatch_always_includes_original_request_and_completed_results():
    plan = [task('t1', 'os_agent', 'Create a folder'), task('t2', 'os_agent', 'Create its file', ['t1'])]
    state = {'goal': 'Create folder D:\\Example then create its file',
             'completed_subtasks': [{'task_id': 't1', 'agent': 'os_agent', 'status': 'succeeded',
                                     'summary': 'Created and verified D:\\Example'}]}
    output = supervisor._dispatch(plan[1], plan, state, context='Nonempty original context')
    assert 'Current user request: ' + state['goal'] in output['supervisor_context']
    assert 'Created and verified' in output['supervisor_context']
    assert 'Nonempty original context' in output['supervisor_context']
    assert 'fresh live control references' in output['supervisor_context']


@pytest.mark.asyncio
async def test_compound_request_runs_research_and_os_before_finishing(monkeypatch):
    plan = [task('news', 'research_agent', 'Search latest AI news'), task('open', 'os_agent', 'Open Notepad')]
    coordinator = model(AIMessage(content=json.dumps({'next':'research_agent',
        'task_id':'news', 'task':plan[0]['task'], 'plan':plan})),
        AIMessage(content='{"next":"FINISH","synthesis":"News found. Notepad is open, sir."}'))
    search = tool('web_search', {'status':'success', 'results':[{'title':'Model announced', 'url':'https://example.test/news', 'snippet':'A model announcement.'}]})
    read = tool('get_page_text', {'status':'success', 'reason':'A model announcement.', 'url':'https://example.test/news'})
    opening = tool('open_application', {'status':'success', 'reason':'Window verified'})
    researcher = model(AIMessage(content='{"questions":["What is the latest AI news?"]}'),
                       AIMessage(content='', tool_calls=[{'id':'s', 'name':'web_search', 'args':{'query':'latest AI news'}}]),
                       AIMessage(content='', tool_calls=[{'id':'r', 'name':'get_page_text', 'args':{'url':'https://example.test/news'}}]),
                       AIMessage(content='{"findings":[{"text":"A model was announced.","url":"https://example.test/news","quote":"A model announcement."}]}'),
                       AIMessage(content='{"supported_indexes":[0],"coverage":[{"question_id":"q1","finding_indexes":[0]}]}'))
    executor = model(AIMessage(content='', tool_calls=[{'id':'o', 'name':'open_application', 'args':{'app_name':'Notepad'}}]),
                     AIMessage(content='Notepad is open.'))
    monkeypatch.setattr(supervisor, 'get_driver', lambda:coordinator)
    monkeypatch.setattr(research, 'get_driver', lambda:researcher)
    monkeypatch.setattr(os_node, 'get_driver', lambda:executor)
    monkeypatch.setattr(research, 'RESEARCH_TOOLS', [search, read])
    monkeypatch.setattr(os_node, 'OS_TOOLS', [opening])
    graph = StateGraph(JarvisState)
    graph.add_node('supervisor', supervisor.run_supervisor)
    graph.add_node('research_agent', research.run_research_agent)
    graph.add_node('os_agent', os_node.run_os_agent)
    graph.set_entry_point('supervisor')
    graph.add_conditional_edges('supervisor', lambda s:s['next_agent'],
        {'research_agent':'research_agent','os_agent':'os_agent','FINISH':END})
    graph.add_edge('research_agent','supervisor')
    graph.add_edge('os_agent','supervisor')
    output = await graph.compile().ainvoke({'goal':'Search latest AI news and open Notepad',
        'messages':[HumanMessage(content='Search latest AI news and open Notepad')], 'completed_subtasks':None})
    assert [r['task_id'] for r in output['completed_subtasks']] == ['news','open']
    for result in output['completed_subtasks']:
        assert AgentResult.model_validate(result).status == 'succeeded'
        assert result['evidence'][0]['status'] == 'success'
    search.ainvoke.assert_awaited_once()
    read.ainvoke.assert_awaited_once()
    opening.ainvoke.assert_awaited_once()
    assert 'https://example.test/news' in output['messages'][-1].content
    assert 'Notepad is open.' in output['messages'][-1].content
    assert coordinator.ainvoke.await_count == 1  # plan only; preserve specialist report


@pytest.mark.asyncio
async def test_failed_research_blocks_dependent_save_but_runs_independent_open(monkeypatch):
    monkeypatch.setattr(supervisor, 'get_driver', lambda:pytest.fail('runtime must schedule from plan'))
    plan = [task('news','research_agent','Find news'), task('save','memory_agent','Save findings',['news']),
            task('open','os_agent','Open Notepad')]
    state = {'goal':'Find news then save findings and open Notepad', 'task_plan':plan,
        'completed_subtasks':[{'agent':'research_agent','task_id':'news','status':'failed',
            'summary':'Search unavailable', 'error':'Provider failed'}]}
    output = await supervisor.run_supervisor(state)
    assert output['next_agent'] == 'os_agent'
    state['completed_subtasks'].append({'agent':'os_agent','task_id':'open','status':'succeeded','summary':'Notepad open'})
    output = await supervisor.run_supervisor(state)
    assert output['next_agent'] == 'FINISH' and output['turn_incomplete']
    assert 'Not completed: Save findings' in output['messages'][0].content
    assert output['archive_task'] is None


@pytest.mark.asyncio
async def test_timeout_preserves_sources_and_drains_cancelled_work():
    cancelled = False
    class App:
        async def ainvoke(self, state):
            nonlocal cancelled
            record_evidence('web_search','source',{},json.dumps({'status':'success','url':'https://example.test/source','reason':'Found source'}))
            try:
                await asyncio.sleep(2)
            finally:
                cancelled = True
    output = await run_agent_subgraph(App(), {'supervisor_task_id':'news'}, 'research_agent', '', .02)
    result = output['completed_subtasks'][0]
    assert cancelled and result['status'] == 'partial' and not result.get('error')
    assert 'https://example.test/source' in result['summary']
    assert result['remaining_work'] == ['Agent timed out']


@pytest.mark.asyncio
async def test_repair_timeout_retains_checked_partial_findings_without_claiming_success():
    from core.research_evidence import json_object
    class App:
        async def ainvoke(self, state):
            record_evidence('get_page_text', 'read', {'url': 'https://example.test/source'},
                json.dumps({'status': 'success', 'url': 'https://example.test/source',
                            'reason': 'The first fact is documented.', 'evidence_id': 'passage_1'}))
            current_execution.get().checked_research_answer = json.dumps({
                'findings': [{'text': 'The first fact is documented.', 'url': 'https://example.test/source',
                              'evidence_id': 'passage_1'}],
                'research': {'audit_completed': True, 'missing_questions': [{'id': 'q2', 'question': 'Second fact?'}]}})
            await asyncio.sleep(2)
    output = await run_agent_subgraph(App(), {}, 'research_agent', '', .02)
    result = output['completed_subtasks'][0]
    assert result['status'] == 'partial' and 'Agent timed out' in result['remaining_work']
    assert json_object(result['summary'])['findings'][0]['text'] == 'The first fact is documented.'


@pytest.mark.asyncio
async def test_batch_over_limit_executes_nothing_and_never_leaks_tool_json(monkeypatch):
    calls = [{'id':str(i),'name':'web_search','args':{'query':str(i)}} for i in range(9)]
    driver = model(AIMessage(content='{"questions":["Find news"]}'), AIMessage(content='',tool_calls=calls))
    fn = tool('web_search', {'status':'success'})
    monkeypatch.setattr(research,'get_driver',lambda:driver)
    monkeypatch.setattr(research,'RESEARCH_TOOLS',[fn])
    result = (await research.run_research_agent({'goal':'Find news'}))['completed_subtasks'][0]
    assert result['status'] == 'failed'
    assert 'not executed' in result['summary']
    assert '"args"' not in result['summary']
    fn.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_memory_batch_reads_before_write_and_retains_verified_write_on_later_error(monkeypatch):
    order = []
    read = tool('read_note', {})
    write = tool('write_note', {})
    async def reading(args):
        order.append('read')
        return 'ORIGINAL VERSION'
    async def writing(args):
        assert order == ['read']
        order.append('write')
        return {'status':'success','path':'Sessions/test.md'}
    read.ainvoke.side_effect = reading
    write.ainvoke.side_effect = writing
    driver = model(AIMessage(content='',tool_calls=[
        {'id':'r','name':'read_note','args':{'path':'Sessions/test.md'}},
        {'id':'w','name':'write_note','args':{'title':'test','content':'UPDATED VERSION'}}]),
        RuntimeError('Model synthesis failed'))
    monkeypatch.setattr(memory_node,'get_driver',lambda:driver)
    monkeypatch.setattr(memory_node,'MEMORY_TOOLS',[read,write])
    result = (await memory_node.run_memory_agent({'goal':'Read then update note'}))['completed_subtasks'][0]
    assert order == ['read','write']
    assert result['status'] == 'partial'
    assert [e['tool'] for e in result['evidence']] == ['read_note','write_note']
    assert 'Sessions/test.md' in result['summary']


@pytest.mark.asyncio
async def test_unverified_launch_report_stays_partial(monkeypatch):
    fn = tool('open_application', {'status':'requested','reason':'Launch sent; no verified window'})
    driver = model(AIMessage(content='',tool_calls=[{'id':'o','name':'open_application','args':{'app_name':'ChatGPT'}}]),
                   AIMessage(content='Launch requested. Window not verified.'))
    monkeypatch.setattr(os_node,'get_driver',lambda:driver)
    monkeypatch.setattr(os_node,'OS_TOOLS',[fn])
    result = (await os_node.run_os_agent({'goal':'Open ChatGPT'}))['completed_subtasks'][0]
    assert result['status'] == 'partial' and result['remaining_work']
    assert not result.get('error')


@pytest.mark.parametrize('plan', [
    [task('a','os_agent','Open A',['b']),task('b','os_agent','Open B',['a'])],
    [task('a','os_agent','Open A'),task('a','os_agent','Open B')],
    [task('a','unapproved','Run something')],
    [task('a','os_agent','Open A',['missing'])],
])
def test_invalid_plans_rejected(plan):
    with pytest.raises(ValueError):
        validate_plan(plan, {'os_agent','research_agent','memory_agent'})


def test_incomplete_turn_is_not_committed_even_with_success_words(monkeypatch):
    from core import memory
    monkeypatch.setattr(memory,'get_collection',lambda:pytest.fail('no storage access for incomplete work'))
    assert not memory.should_commit({'completed_subtasks':[{'status':'partial','summary':'Successfully written'}]})
    assert not memory.should_commit({'turn_incomplete':True})


@pytest.mark.asyncio
async def test_dispatch_uses_canonical_plan_instead_of_duplicate_task_field(monkeypatch):
    canonical = task('t1','os_agent','Open Notepad')
    driver = model(AIMessage(content=json.dumps({'next':'os_agent','task_id':'t1',
        'task':'A different instruction that must be ignored', 'plan':[canonical]})))
    monkeypatch.setattr(supervisor,'get_driver',lambda:driver)
    result = await supervisor.run_supervisor({'goal':'Open Notepad'})
    assert result['supervisor_task'] == 'Open Notepad'


@pytest.mark.asyncio
async def test_agent_cannot_claim_completed_action_without_evidence():
    class App:
        async def ainvoke(self, state):
            return {'messages':[AIMessage(content='Notepad is now open.') ]}
    result = (await run_agent_subgraph(App(), {}, 'os_agent', '', 1))['completed_subtasks'][0]
    assert result['status'] == 'failed'
    assert 'No tool evidence' in result['summary']
    assert 'Notepad is now open' not in result['summary']


@pytest.mark.asyncio
async def test_page_read_deadline_cancels_body_and_closes_page(monkeypatch):
    from tools import browser_tools
    cancelled = False
    async def stalled_body(*args):
        nonlocal cancelled
        try:
            await asyncio.sleep(2)
        finally:
            cancelled = True
    page = MagicMock()
    page.set_viewport_size = AsyncMock()
    page.goto = AsyncMock()
    page.inner_text = AsyncMock(side_effect=stalled_body)
    page.close = AsyncMock()
    browser = MagicMock()
    browser.new_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser_tools,'_browser',browser)
    token = current_execution.set(Execution(time.monotonic()+6.05,3))
    try:
        output = json.loads(await browser_tools.get_page_text.ainvoke({'url':'https://example.test/slow'}))
    finally:
        current_execution.reset(token)
    assert output['status'] == 'error' and cancelled
    page.close.assert_awaited_once()
    assert page.goto.await_args.kwargs['timeout'] < 100


@pytest.mark.asyncio
async def test_search_deadline_cancels_request_without_retry(monkeypatch):
    from tools import browser_tools
    from core import search_adapter
    attempts, cancelled = [], []
    async def stalled(*args, **kwargs):
        attempts.append('started')
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.append(True)
    monkeypatch.setattr(search_adapter, 'fetch_json', stalled)
    token = current_execution.set(Execution(time.monotonic()+6.05,3))
    try:
        result = json.loads(await browser_tools.web_search.ainvoke({'query':'latest AI news'}))
    finally:
        current_execution.reset(token)
    assert result['status'] == 'error' and 'deadline' in result['reason']
    assert attempts == ['started'] and cancelled == [True]
