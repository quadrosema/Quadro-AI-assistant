"""Exercise actual completion/persistence paths without a live vault or desktop."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from core.research_report import research_report, research_evidence_report
from core.research_archive import save_research_archive
from core.agent_contracts import record_evidence
from core.nodes import supervisor_node as supervisor
from tools import obsidian_tools as notes


CAPTURED = '2026-10-05T12:00:00+00:00'


def result():
    entries = [{'title': 'Example laboratory announces a model',
                'snippet': 'Example news snippet dated October 5. Date needs verification.',
                'url': 'https://example.test/story'}]
    return {'agent': 'research_agent', 'task_id': 't1', 'status': 'succeeded',
            'summary': 'The laboratory announced a model. Its evaluation results are not yet independent.',
            'evidence': [{'tool': 'web_search', 'status': 'success',
                          'result': json.dumps({'status': 'success', 'reason': json.dumps(entries)})},
                         {'tool': 'get_page_text', 'status': 'success',
                          'result': json.dumps({'status': 'success', 'url': 'https://example.test/story',
                                                'reason': 'Example article text'})}]}


def state():
    return {'goal': 'Find AI research developments and open Notepad', 'session_id': 'chat_a',
            'task_plan': [{'id': 't1', 'agent': 'research_agent', 'task': 'Find AI developments', 'depends_on': []},
                          {'id': 't2', 'agent': 'os_agent', 'task': 'Open Notepad', 'depends_on': []}],
            'completed_subtasks': [result(), {'agent': 'os_agent', 'task_id': 't2', 'status': 'succeeded',
                                            'summary': 'Notepad is open, sir.'}]}


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / 'Jarvis'
    root.mkdir()
    monkeypatch.setattr(notes, 'JARVIS_ROOT', root)
    monkeypatch.setattr(notes, 'VAULT_ROOT', tmp_path)
    return root


@pytest.mark.asyncio
async def test_compound_finish_keeps_findings_sources_and_actions_without_second_model(monkeypatch):
    monkeypatch.setattr(supervisor, 'get_driver', lambda: pytest.fail('No further model compression'))
    output = await supervisor.run_supervisor(state())
    reply = output['messages'][0].content
    assert 'laboratory announced a model' in reply
    assert 'https://example.test/story' in reply and 'Notepad is open' in reply
    assert 'Search previews' not in reply  # Don't present unused hits as citations.
    assert output['archive_task']


def test_report_retains_weather_source_but_never_adds_error_or_unsafe_urls():
    research = {'summary': 'Weather is 24 C.', 'evidence': [
        {'status': 'success', 'tool': 'web_search', 'result': json.dumps({'url': 'https://example.test/weather', 'source_kind': 'weather_data'})},
        {'status': 'error', 'tool': 'get_page_text', 'result': json.dumps({'url': 'https://failed.test'})},
        {'status': 'success', 'tool': 'web_search', 'result': json.dumps({'url': 'file:///local-secret'})}]}
    reply = research_report(research)
    assert 'Weather is 24 C.' in reply and 'https://example.test/weather' in reply
    assert 'failed.test' not in reply and 'local-secret' not in reply


def test_snippet_only_report_exposes_findings_and_limits_without_claiming_page_reads():
    research = result()
    research['evidence'] = research['evidence'][:1]
    reply = research_report(research)
    assert 'Example laboratory announces a model' in reply
    assert 'Unverified search previews' in reply and 'dates are not confirmed' in reply
    assert 'https://example.test/story' in reply
    assert 'Pages read:' not in reply


def test_read_pages_do_not_turn_unused_search_hits_into_supporting_sources():
    research = result()
    payload = json.loads(research['evidence'][0]['result'])
    entries = json.loads(payload['reason'])
    entries.append({'title': 'Unrelated hit', 'snippet': 'Other topic', 'url': 'https://irrelevant.test'})
    payload['reason'] = json.dumps(entries)
    research['evidence'][0]['result'] = json.dumps(payload)
    reply = research_report(research)
    assert 'https://example.test/story' in reply
    assert 'irrelevant.test' not in reply


def test_partial_report_renders_retained_data_instead_of_escaped_tool_json():
    research = result()
    research['status'] = 'partial'
    research['summary'] = ('Incomplete task: Agent timed out. Results collected before stopping:\n'
                           'web_search: {"reason": "escaped internal payload"}')
    reply = research_report(research)
    assert 'deadline expired' in reply and 'https://example.test/story' in reply
    assert 'Example article text' not in reply
    archived = research_evidence_report(research)
    assert 'Example article text' in archived and 'not a completed answer' in archived
    assert 'escaped internal payload' not in reply and 'web_search: {' not in reply


@pytest.mark.parametrize('status', ['failed', 'partial'])
def test_error_report_does_not_expose_raw_tool_envelopes(status):
    research = {'status': status, 'summary': 'Task failed. web_search: {"reason":"raw envelope"}',
                'evidence': [{'tool': 'web_search', 'status': 'error',
                              'result': json.dumps({'status': 'error', 'reason': 'Search unavailable'})}]}
    if status == 'partial':
        research['summary'] = 'Incomplete task. Some findings.\nUnresolved: web_search: {"reason":"raw envelope"}'
    reply = research_report(research)
    assert 'Search unavailable' in reply
    assert 'raw envelope' not in reply and '"status"' not in reply


@pytest.mark.asyncio
async def test_research_final_model_explicitly_disables_tools(monkeypatch):
    from core.nodes import research_agent
    from unittest.mock import MagicMock
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(return_value=AIMessage(content='Final findings.'))
    monkeypatch.setattr(research_agent, 'get_driver', lambda: driver)
    output = await research_agent.research_model_node({'tool_calls': 8, 'messages': []})
    assert driver.bind_tools.call_args.kwargs['tool_choice'] == 'none'
    assert output['messages'][0].content == 'Final findings.'


@pytest.mark.asyncio
@pytest.mark.parametrize('text,status', [('', 200), ('   ', 200),
    ("Bloomberg. We've detected unusual activity from your computer network. Let us know you're not a robot.", 200),
    ('News page', 403)])
async def test_page_tool_does_not_record_empty_or_blocked_reads_as_success(monkeypatch, text, status):
    from tools import browser_tools
    from unittest.mock import MagicMock
    page = MagicMock()
    page.set_viewport_size = AsyncMock()
    page.goto = AsyncMock(return_value=SimpleNamespace(status=status))
    page.inner_text = AsyncMock(return_value=text)
    page.close = AsyncMock()
    browser = MagicMock()
    browser.new_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser_tools, '_browser', browser)
    output = json.loads(await browser_tools.get_page_text.ainvoke({'url': 'https://example.test/article'}))
    assert output['status'] == 'error'
    assert 'contents' in output['reason'] or 'text' in output['reason']
    page.close.assert_awaited_once()


def test_normal_article_can_discuss_robot_checks_without_being_misclassified():
    from tools.browser_tools import _page_access_error
    assert _page_access_error('An article about browser security. ' * 100 + 'verify you are human') is None


def test_source_links_survive_clipped_multilingual_page_evidence():
    evidence = record_evidence('get_page_text', 'read', {'url': 'https://example.test/arabic'},
                              json.dumps({'status': 'success', 'reason': 'مرحبا ' * 1500,
                                          'url': 'https://example.test/arabic'}))
    # The clipped raw result isn't valid JSON, but its source metadata survives.
    with pytest.raises(ValueError):
        json.loads(evidence.result)
    report = research_report({'summary': 'Article findings.', 'evidence': [evidence.model_dump()]})
    assert 'https://example.test/arabic' in report


def test_search_source_links_survive_clipped_evidence():
    entries = [{'title': 'Long search result', 'snippet': 'x' * 7000,
                'url': 'https://example.test/long'}]
    evidence = record_evidence('web_search', 'search', {},
                              json.dumps({'status': 'success', 'reason': json.dumps(entries)}))
    report = research_report({'summary': 'Findings.', 'evidence': [evidence.model_dump()]})
    assert 'https://example.test/long' in report


def test_save_verifies_full_report_and_same_request_is_idempotent(vault):
    first = save_research_archive(state(), 'req_a', CAPTURED)
    assert first['status'] == 'success'
    path = vault / first['path']
    content = path.read_text(encoding='utf-8')
    assert 'https://example.test/story' in content and 'laboratory announced a model' in content
    assert state()['goal'] in content and CAPTURED in content
    assert save_research_archive(state(), 'req_a', CAPTURED) == first
    assert len(list((vault / 'Research').rglob('*.md'))) == 1
    assert not (vault / '.history').exists()


def test_existing_changed_report_is_never_overwritten(vault):
    first = save_research_archive(state(), 'req_a', CAPTURED)
    path = vault / first['path']
    path.write_text('User edited this report', encoding='utf-8')
    second = save_research_archive(state(), 'req_a', CAPTURED)
    assert second['status'] == 'error'
    assert path.read_text(encoding='utf-8') == 'User edited this report'


def test_simultaneous_identical_archives_have_one_verified_file(vault):
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda _: save_research_archive(state(), 'req_a', CAPTURED), range(4)))
    assert all(outcome['status'] == 'success' for outcome in outcomes)
    assert len(list(vault.rglob('*.md'))) == 1


def test_request_and_session_identity_select_different_paths(vault):
    outcomes = [save_research_archive(state(), 'req_a', CAPTURED),
                save_research_archive(state(), 'req_b', CAPTURED),
                save_research_archive({**state(), 'session_id': 'chat_b'}, 'req_a', CAPTURED)]
    assert len({outcome['path'] for outcome in outcomes}) == 3


@pytest.mark.parametrize('changes', [{'turn_error': 'error'}, {'turn_incomplete': True},
    {'goal': 'What is the weather in Amman?'}, {'completed_subtasks': []}])
def test_ineligible_research_never_writes(vault, changes):
    assert save_research_archive({**state(), **changes}, 'req_a', CAPTURED)['status'] == 'skipped'
    assert not list(vault.rglob('*.md'))


@pytest.mark.parametrize('status', ['failed', 'partial', 'blocked'])
def test_incomplete_research_never_writes(vault, status):
    snapshot = state()
    snapshot['completed_subtasks'][0]['status'] = status
    assert save_research_archive(snapshot, 'req_a', CAPTURED)['status'] == 'skipped'
    assert not list(vault.rglob('*.md'))


def test_write_failure_and_write_gate_remain_effective(vault, monkeypatch):
    monkeypatch.setattr(notes, '_enforce_write_gate', lambda path: (_ for _ in ()).throw(PermissionError('Blocked')))
    outcome = save_research_archive(state(), 'req_a', CAPTURED)
    assert outcome['status'] == 'error' and 'Blocked' in outcome['reason']
    assert not list(vault.rglob('*.md'))


@pytest.mark.asyncio
@pytest.mark.parametrize('write_fails', [False, True])
async def test_service_replies_before_archive_and_records_actual_save_outcome(vault, monkeypatch, capsys, write_fails):
    from core.agent_service import AgentService, TurnRequest
    from core.events import TurnResponse
    from core.nodes import memory_agent, memory_node
    snapshot = state()
    async def unexpected_model(*args):
        pytest.fail('Automatic archiving must not invoke the memory model')
    monkeypatch.setattr(memory_agent, 'run_memory_agent', unexpected_model)
    commit = AsyncMock()
    monkeypatch.setattr(memory_node, 'commit_memory', commit)
    import core.agent_service as service_module
    monkeypatch.setattr(service_module, 'JARVIS_ROOT', vault)
    if write_fails:
        monkeypatch.setattr(notes.os, 'replace', lambda *args: (_ for _ in ()).throw(OSError('Disk failure')))
    class Graph:
        async def astream(self, inputs, config):
            yield {'supervisor_node': {'messages': [AIMessage(content='Research findings. Notepad is open.')],
                                       'archive_task': {'task': 'save', 'context': ''}}}
        def get_state(self, config):
            return SimpleNamespace(values=snapshot)
    service = AgentService(Graph(), 'chat_a', asyncio.get_running_loop())
    events = service.subscribe()
    await service._process_turn(TurnRequest('req_a', snapshot['goal'], 'gui', 'chat_a'))
    delivered = []
    while not events.empty():
        delivered.append(events.get_nowait())
    assert any(isinstance(event, TurnResponse) for event in delivered)
    # The background job hasn't had control yet; the reply already exists.
    assert not list((vault / 'Research').rglob('*.md'))
    await service.drain()
    logs = capsys.readouterr().out
    if write_fails:
        assert 'Research report error:' in logs and 'saved and verified:' not in logs
        assert not list((vault / 'Research').rglob('*.md'))
    else:
        assert 'Research report saved and verified: Research/Archives/' in logs
        assert 'https://example.test/story' in next((vault / 'Research').rglob('*.md')).read_text(encoding='utf-8')
    commit.assert_awaited_once()  # Original conversation persistence is independent.
