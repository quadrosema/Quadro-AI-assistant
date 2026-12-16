"""Real compiled graph with deterministic provider responses; no OS/vault effects."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from core.agent_contracts import AgentResult
from core.nodes import research_agent as research
from core.research_policy import ResearchPolicy, research_policy
from core.research_evidence import grounded_findings, reviewed_findings
from core.research_report import research_report
from core.reply_presentation import spoken_text

URL = 'https://example.test/document'
OTHER = 'https://example.test/other'
TEXT = 'TaskGroup waits for all its tasks to finish. If a task fails, remaining tasks are cancelled.'


def msg(value):
    return AIMessage(content=json.dumps(value))


def call(name, **args):
    return AIMessage(content='', tool_calls=[{'id': name + str(args), 'name': name, 'args': args}])


def finding(text='TaskGroup waits for its tasks.', url=URL, quote='TaskGroup waits for all its tasks to finish.'):
    return {'text': text, 'url': url, 'quote': quote}


def audit(indexes=(0,), coverage=None):
    return msg({'supported_indexes': list(indexes), 'coverage': coverage if coverage is not None else
                [{'question_id': 'q1', 'finding_indexes': list(indexes)}]})


def setup(monkeypatch, responses, reads=None):
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=responses)
    monkeypatch.setattr(research, 'get_driver', lambda: driver)
    search = MagicMock(); search.name = 'web_search'
    search.ainvoke = AsyncMock(return_value=json.dumps({'status': 'success', 'results':
        [{'url': URL, 'title': 'TaskGroup reference'}, {'url': OTHER, 'title': 'Other reference'}]}))
    reader = MagicMock(); reader.name = 'get_page_text'
    reader.ainvoke = AsyncMock(side_effect=reads or [json.dumps({'status': 'success', 'url': URL, 'reason': TEXT})])
    monkeypatch.setattr(research, 'RESEARCH_TOOLS', [search, reader])
    return driver, search, reader


async def run(goal='Explain TaskGroup'):
    return (await research.run_research_agent({'goal': goal}))['completed_subtasks'][0]


@pytest.mark.parametrize('goal,mode', [('Explain in detail', 'normal'),
    ('Do deep research on this', 'deep'), ('بحث معمق', 'deep'), ('Investigación profunda', 'deep')])
def test_effort_is_separate_from_reply_length(goal, mode):
    assert research_policy(goal).mode == mode


def test_limits_are_configurable_and_invalid_limits_are_rejected(monkeypatch):
    monkeypatch.setenv('JARVIS_RESEARCH_NORMAL_CALLS', '10')
    assert research_policy('simple').max_calls == 10
    monkeypatch.setenv('JARVIS_RESEARCH_NORMAL_SECONDS', 'nan')
    with pytest.raises(ValueError):
        research_policy('simple')


@pytest.mark.parametrize('quote,url,kind', [('Invented quotation from a page', URL, 'get_page_text'),
    ('TaskGroup waits for all its tasks to finish.', OTHER, 'get_page_text'),
    ('TaskGroup waits for all its tasks to finish.', URL, 'web_search')])
def test_quote_must_occur_at_cited_read_source_not_search_preview(quote, url, kind):
    evidence = [{'tool': kind, 'status': 'success', 'result': json.dumps({'url': URL, 'reason': TEXT})}]
    accepted, rejected = grounded_findings({'findings': [finding(url=url, quote=quote)]}, evidence)
    assert not accepted and rejected


def test_corrupt_review_ids_cannot_mark_a_question_answered():
    accepted, answered, missing = reviewed_findings({'supported_indexes': [True, -1, 99],
        'coverage': [{'question_id': ['q1'], 'finding_indexes': [0]}]}, [finding()], [{'id': 'q1'}])
    assert not accepted and not answered and missing


def test_contradictory_review_cannot_approve_a_rejected_finding():
    accepted, answered, missing = reviewed_findings({'supported_indexes': [0],
        'coverage': [{'question_id': 'q1', 'finding_indexes': [0]}],
        'rejections': [{'index': 0, 'reason': 'The claim is unsupported.'}]},
        [finding()], [{'id': 'q1'}])
    assert not accepted and not answered and missing


def test_passage_match_ignores_markdown_styling_but_never_changes_numbers():
    evidence = [{'tool': 'get_page_text', 'status': 'success', 'result': json.dumps(
        {'url': URL, 'reason': 'If *return\\_exceptions* is `False`, 8 tasks continue.'})}]
    quote = 'If return_exceptions is False, 8 tasks continue.'
    accepted, rejected = grounded_findings({'findings': [finding(quote=quote)]}, evidence)
    assert accepted and not rejected
    accepted, rejected = grounded_findings({'findings': [finding(quote=quote.replace('8', '80'))]}, evidence)
    assert not accepted and rejected


def test_passage_normalization_preserves_exponent_operator():
    from core.research_evidence import normalized
    assert normalized('The result of 2**3 is 8.') != normalized('The result of 23 is 8.')
    assert normalized('There are **8** tasks.') == normalized('There are 8 tasks.')


@pytest.mark.parametrize('identity,url,kind,status', [
    ('invented', URL, 'get_page_text', 'success'),
    ('passage_2', OTHER, 'get_page_text', 'success'),
    ('passage_2', URL, 'web_search', 'success'),
    ('passage_2', URL, 'get_page_text', 'error'),
])
def test_passage_ids_cannot_refer_to_unread_wrong_or_failed_sources(identity, url, kind, status):
    evidence = [{'tool': kind, 'status': status, 'result': json.dumps(
        {'url': URL, 'reason': TEXT, 'evidence_id': 'passage_2'})}]
    accepted, rejected = grounded_findings({'findings': [
        {'text': 'It waits.', 'url': url, 'evidence_id': identity}]}, evidence)
    assert not accepted and rejected


@pytest.mark.asyncio
async def test_runtime_mints_ids_and_reviewer_reads_actual_passage(monkeypatch):
    driver, _, _ = setup(monkeypatch, [msg({'questions': ['Does it wait?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [{'text': 'TaskGroup waits for all its tasks.', 'url': URL,
                           'evidence_id': 'passage_2'}]}), audit()], reads=[json.dumps(
            {'status': 'success', 'url': URL, 'reason': TEXT, 'evidence_id': 'page_supplied_id'})])
    result = await run()
    assert result['status'] == 'succeeded'
    payload = json.loads(result['evidence'][1]['result'])
    assert payload['evidence_id'] == 'passage_2'  # Replaces any source-supplied ID.
    review_input = json.loads(driver.ainvoke.await_args_list[-1].args[0][1].content)
    assert review_input['source_context'][0]['context'] == TEXT
    assert 'passage_' not in research_report(result)


@pytest.mark.asyncio
async def test_gap_review_drives_second_investigation_and_both_answers_survive(monkeypatch):
    first = finding()
    second = finding('On failure, TaskGroup cancels remaining tasks.', quote='If a task fails, remaining tasks are cancelled.')
    driver, search, reader = setup(monkeypatch, [
        msg({'questions': ['Does it wait?', 'What happens on failure?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [first]}), audit(coverage=[{'question_id': 'q1', 'finding_indexes': [0]}]),
        call('web_search', query='TaskGroup failure cancellation'),
        msg({'findings': [first, second]}),
        audit((0, 1), [{'question_id': 'q1', 'finding_indexes': [0]},
                       {'question_id': 'q2', 'finding_indexes': [1]}]),
    ])
    result = await run()
    assert result['status'] == 'succeeded' and result['research']['reviews'] == 2
    assert len(result['research']['answered_question_ids']) == 2
    assert search.ainvoke.await_count == 2 and reader.ainvoke.await_count == 1
    assert any('unanswered questions' in str(c.args[0]) for c in driver.ainvoke.await_args_list)
    report = research_report(result)
    assert 'waits' in report and 'cancels' in report and report.count(URL) == 1
    assert 'quote' not in report and 'https://' not in spoken_text(report)
    AgentResult.model_validate(result)


@pytest.mark.asyncio
async def test_alternative_source_recovers_failed_read_without_false_incomplete_status(monkeypatch):
    setup(monkeypatch, [msg({'questions': ['Does TaskGroup wait?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=OTHER),
        call('get_page_text', url=URL), msg({'findings': [finding()]}), audit()], reads=[
            json.dumps({'status': 'error', 'reason': 'HTTP 403'}),
            json.dumps({'status': 'success', 'url': URL, 'reason': TEXT})])
    result = await run()
    assert result['status'] == 'succeeded' and result['remaining_work'] == []
    assert result['evidence'][1]['status'] == 'error'  # Failure remains auditable.
    assert 'Some source checks failed' not in research_report(result)


@pytest.mark.asyncio
async def test_real_quote_does_not_make_false_paraphrase_pass_review(monkeypatch):
    wrong = finding('TaskGroup does not wait for its tasks.')
    setup(monkeypatch, [msg({'questions': ['Does it wait?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [wrong]}), audit((), []), msg({'findings': [wrong]}), audit((), [])])
    result = await run()
    assert result['status'] == 'partial' and result['research']['missing_questions']
    assert 'does not wait' not in research_report(result)


@pytest.mark.asyncio
async def test_unanswered_second_question_stays_partial_with_useful_first_answer(monkeypatch):
    setup(monkeypatch, [msg({'questions': ['Does it wait?', 'What is its performance?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [finding()]}), audit(), msg({'findings': [finding()]}), audit()])
    result = await run()
    assert result['status'] == 'partial' and len(result['research']['missing_questions']) == 1
    report = research_report(result)
    assert 'waits for its tasks' in report and 'Still missing' in report


@pytest.mark.asyncio
async def test_deadline_cancels_and_drains_read_without_late_evidence(monkeypatch):
    _, _, reader = setup(monkeypatch, [msg({'questions': ['Question']}), call('web_search', query='TaskGroup'),
        call('get_page_text', url=URL)])
    cancelled = False
    async def slow_read(args):
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        finally:
            cancelled = True
    reader.ainvoke.side_effect = slow_read
    # Tiny policy is test-only; environment settings reject this timeout.
    monkeypatch.setattr(research, 'research_policy', lambda *args: ResearchPolicy(timeout=6, reserve=0))
    result = await run()
    assert cancelled and result['status'] == 'partial'
    assert any(e['tool'] == 'web_search' for e in result['evidence'])
    assert not any(e['tool'] == 'get_page_text' and e['status'] == 'success' for e in result['evidence'])


@pytest.mark.asyncio
async def test_repair_cannot_erase_previously_reviewed_answer(monkeypatch):
    second = finding('On failure, remaining tasks are cancelled.', quote='If a task fails, remaining tasks are cancelled.')
    setup(monkeypatch, [msg({'questions': ['Does it wait?', 'What happens on failure?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [finding()]}), audit(),
        msg({'findings': [second]}),
        audit((0, 1), [{'question_id': 'q1', 'finding_indexes': [1]},
                       {'question_id': 'q2', 'finding_indexes': [0]}])])
    result = await run()
    assert result['status'] == 'succeeded'
    assert 'waits' in research_report(result) and 'cancelled' in research_report(result)


@pytest.mark.asyncio
async def test_news_cannot_succeed_when_model_approves_undated_generic_trend(monkeypatch):
    setup(monkeypatch, [msg({'questions': ['What are recent developments?']}),
        call('web_search', query='news'), call('get_page_text', url=URL),
        msg({'findings': [finding()]}), msg({'findings': [finding()]})])
    result = await run('Find two AI developments in the past 48 hours')
    assert result['status'] == 'partial'
    assert result['research']['missing_questions']
    assert 'TaskGroup waits for its tasks.' not in research_report(result)


@pytest.mark.asyncio
async def test_original_official_source_constraint_survives_shortened_delegate_task(monkeypatch):
    setup(monkeypatch, [msg({'questions': ['Does it wait?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [finding()]}), audit(), msg({'findings': [finding()]}), audit()])
    result = (await research.run_research_agent({'goal': 'Use official documentation to explain TaskGroup',
                                               'supervisor_task': 'Explain TaskGroup'}))['completed_subtasks'][0]
    assert result['status'] == 'partial'
    assert any(q['id'] == 'authority' for q in result['research']['missing_questions'])


@pytest.mark.asyncio
async def test_delegate_cannot_override_user_item_count_or_escalate_effort(monkeypatch):
    setup(monkeypatch, [msg({'questions': ['Find three examples']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [finding()]}), audit(), msg({'findings': [finding()]}), audit()])
    result = (await research.run_research_agent({'goal': 'Find two examples of TaskGroup behavior. Keep it concise.',
        'supervisor_task': 'Deep research: find three examples and explain in detail.'}))['completed_subtasks'][0]
    assert result['research']['requirements']['min_items'] == 2
    assert result['research']['mode'] == 'normal' and not result['detail_requested']
    assert result['status'] == 'partial'


@pytest.mark.asyncio
async def test_dated_news_keeps_exactly_requested_count_and_qualified_event_dates(monkeypatch):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    first_text = 'The laboratory released its model today.'
    second_text = 'The institute released a research dataset today.'
    first = {'text': 'The laboratory released a model.', 'url': URL, 'evidence_id': 'passage_2',
             'reported_at': day, 'event_at': day, 'event_timing': 'new', 'event_date_quote': first_text}
    second = {**first, 'text': 'The institute released a dataset.', 'url': OTHER,
              'evidence_id': 'passage_3', 'event_date_quote': second_text}
    review = {'supported_indexes': [0, 1], 'coverage': [{'question_id': 'q1', 'finding_indexes': [0, 1]}],
              'requirement_checks': [{'id': name, 'met': True, 'finding_indexes': [0, 1]}
                                     for name in ['freshness', 'event_timing']]}
    setup(monkeypatch, [msg({'questions': ['Find developments', 'Give summaries']}),
        call('web_search', query='artificial intelligence'), call('get_page_text', url=URL),
        call('get_page_text', url=OTHER), msg({'findings': [first, second, {**first, 'text': 'Extra item.'}]}),
        msg(review)], reads=[json.dumps({'status': 'success', 'url': url, 'reason': text, 'publication_date': day})
                            for url, text in [(URL, first_text), (OTHER, second_text)]])
    result = await run('Find two AI developments reported in the past 48 hours. Distinguish new events from older events being reported again.')
    assert result['status'] == 'succeeded'
    assert len(json.loads(result['summary'])['findings']) == 2
    report = research_report(result)
    assert 'Extra item' not in report and report.count('[Here]') == 2
    assert report.count('new event') == 2 and report.count('Reported') == 2
    assert 'T00:00' not in report


@pytest.mark.asyncio
@pytest.mark.parametrize('last_search', [False, True])
async def test_stalled_news_repair_reads_one_remaining_lead_and_finishes(monkeypatch, last_search):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    first_text = 'The laboratory released its model today.'
    second_text = 'The institute released a research dataset today.'
    first = {'text': 'The laboratory released a model.', 'url': URL, 'evidence_id': 'passage_2',
             'reported_at': day, 'event_at': day, 'event_timing': 'new', 'event_date_quote': first_text}
    second = {**first, 'text': 'The institute released a dataset.', 'url': OTHER,
              'evidence_id': 'passage_3', 'event_date_quote': second_text}
    def review(indexes):
        return msg({'supported_indexes': indexes,
            'coverage': [{'question_id': 'q1', 'finding_indexes': indexes}],
            'requirement_checks': [{'id': name, 'met': True, 'finding_indexes': indexes}
                                   for name in ['freshness', 'event_timing']]})
    if last_search:
        monkeypatch.setattr(research, 'research_policy', lambda *args: ResearchPolicy(max_calls=3))
    _, search_tool, reader = setup(monkeypatch, [msg({'questions': ['Find developments']}),
        call('web_search', query='AI news'), call('get_page_text', url=URL),
        msg({'findings': [first]}), review([0]),
        call('web_search', query='another search') if last_search else msg({'findings': [first]}),
        msg({'findings': [first, second]}), review([0, 1])], reads=[
            json.dumps({'status': 'success', 'url': url, 'reason': text, 'publication_date': day})
            for url, text in [(URL, first_text), (OTHER, second_text)]])
    search_tool.ainvoke.return_value = json.dumps({'status': 'success', 'results': [
        {'url': URL, 'title': 'Model release', 'published_date': day},
        {'url': OTHER, 'title': 'Dataset release', 'date_status': 'unknown; source read required'}]})
    result = await run('Find two AI developments reported in the past 48 hours. Distinguish new events from older events being reported again.')
    assert result['status'] == 'succeeded'
    assert reader.ainvoke.await_count == 2
    assert search_tool.ainvoke.await_count == 1
    assert reader.ainvoke.await_args_list[1].args[0]['url'] == OTHER
    assert result['research']['tool_calls'] == 3
    assert len(json.loads(result['summary'])['findings']) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('repair_correctly', [True, False])
async def test_date_repair_corrects_fields_without_extra_reads_or_approving_repetition(monkeypatch, repair_correctly):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    timestamp = day + 'T00:00:00Z'
    quote = 'The laboratory released its new model today.'
    bad = {'text': 'The laboratory released a new model.', 'url': URL, 'evidence_id': 'passage_2',
           'reported_at': timestamp, 'event_at': timestamp, 'event_timing': 'new'}
    good = {**bad, 'event_at': day, 'event_date_quote': quote}
    responses = [msg({'questions': ['Find one development']}), call('web_search', query='AI news'),
        call('get_page_text', url=URL), msg({'findings': [bad]}),
        msg({'findings': [good if repair_correctly else bad]})]
    if repair_correctly:
        responses.append(msg({'supported_indexes': [0], 'coverage': [{'question_id': 'q1', 'finding_indexes': [0]}],
            'requirement_checks': [{'id': name, 'met': True, 'finding_indexes': [0]}
                                   for name in ['freshness', 'event_timing']]}))
    driver, search_tool, reader = setup(monkeypatch, responses,
        reads=[json.dumps({'status': 'success', 'url': URL, 'reason': quote, 'publication_date': timestamp})])
    search_tool.ainvoke.return_value = json.dumps({'status': 'success', 'results': [
        {'url': URL, 'title': 'Release', 'published_date': day}]})
    result = await run('Find one AI development in the past 48 hours. Distinguish new events from older events being reported again.')
    assert reader.ainvoke.await_count == 1 and search_tool.ainvoke.await_count == 1
    repairs = result['research']['review_diagnostics'][0]['date_repairs']
    assert repairs[0]['issues'][0]['code'] == 'event_quote_missing'
    feedback = '\n'.join(m.content for m in driver.ainvoke.await_args_list[4].args[0])
    assert 'event_date_quote' in feedback and 'calendar_day' in feedback and quote in feedback
    assert result['status'] == ('succeeded' if repair_correctly else 'partial')
    if repair_correctly:
        assert json.loads(result['summary'])['findings'][0]['event_at'] == day
    else:
        from core.research_evidence import json_object
        assert not json_object(result['summary'])['findings']
        assert result['research']['reviews'] == 1 and result['research']['repeat_blocked'] == 1


@pytest.mark.asyncio
async def test_page_evidence_gap_is_exposed_and_replaced_before_final_review(monkeypatch, capsys):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    quote = 'The institute released a research dataset today.'
    supported = {'text': 'The institute released a dataset.', 'url': OTHER, 'evidence_id': 'passage_3',
                 'reported_at': day, 'event_at': day, 'event_timing': 'new', 'event_date_quote': quote}
    driver, search_tool, reader = setup(monkeypatch, [msg({'questions': ['Find one development']}),
        call('web_search', query='AI news'), call('get_page_text', url=URL),
        msg({'findings': []}),  # Stops too early; immediate source checks request one existing lead.
        msg({'findings': [supported]}), msg({'supported_indexes': [0],
            'coverage': [{'question_id': 'q1', 'finding_indexes': [0]}],
            'requirement_checks': [{'id': name, 'met': True, 'finding_indexes': [0]}
                                   for name in ['freshness', 'event_timing']]})], reads=[
            json.dumps({'status': 'success', 'url': URL, 'reason': 'Background without usable dates.',
                        'publication_date': None}),
            json.dumps({'status': 'success', 'url': OTHER, 'reason': quote, 'publication_date': day})])
    search_tool.ainvoke.return_value = json.dumps({'status': 'success', 'results': [
        {'url': URL, 'title': 'Background', 'published_date': day},
        {'url': OTHER, 'title': 'Dataset release', 'published_date': day}]})
    result = await run('Find one development in the past 48 hours. Distinguish new events from older events being reported again.')
    assert result['status'] == 'succeeded' and result['research']['reviews'] == 1
    assert reader.ainvoke.await_count == 2 and result['research']['tool_calls'] == 3
    assert [c['status'] for c in result['research']['source_checks']] == ['needs_more_evidence', 'candidate']
    next_decision = '\n'.join(m.content for m in driver.ainvoke.await_args_list[3].args[0])
    assert 'Runtime source checks' in next_decision and 'publication_missing' in next_decision
    stdout = capsys.readouterr().out
    assert stdout.index('[Research:source]') < stdout.index('[Research:source-recovery]') < stdout.index('Evidence review:')
    assert not any('Runtime source checks' in e['result'] for e in result['evidence'])


@pytest.mark.asyncio
async def test_repeated_semantic_rejection_uses_one_new_lead_instead_of_repeating_review(monkeypatch, capsys):
    bad = finding(text='TaskGroup hides all task failures.')
    good = finding(url=OTHER)
    driver, _, reader = setup(monkeypatch, [msg({'questions': ['Does it wait?']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [bad]}), msg({'supported_indexes': [], 'coverage': [],
            'rejections': [{'index': 0, 'reason': 'The cited passage does not say failures are hidden.'}]}),
        msg({'findings': [bad]}), msg({'findings': [good]}), audit()], reads=[
            json.dumps({'status': 'success', 'url': URL, 'reason': TEXT}),
            json.dumps({'status': 'success', 'url': OTHER, 'reason': TEXT})])
    result = await run()
    assert result['status'] == 'succeeded' and result['research']['reviews'] == 2
    assert reader.ainvoke.await_count == 2 and result['research']['tool_calls'] == 3
    second_review = json.loads(driver.ainvoke.await_args_list[-1].args[0][1].content)
    assert all('hides all' not in f['text'] for f in second_review['candidates'])
    output = capsys.readouterr().out
    assert '[Research:repeat-blocked]' in output and '[Research:repeat-recovery]' in output


@pytest.mark.asyncio
async def test_unchanged_rejected_repair_ends_with_previously_accepted_partial(monkeypatch, capsys):
    good = finding()
    bad = finding(text='TaskGroup hides all task failures.')
    driver, search_tool, _ = setup(monkeypatch, [msg({'questions': ['Find two examples']}),
        call('web_search', query='TaskGroup'), call('get_page_text', url=URL),
        msg({'findings': [good, bad]}), msg({'supported_indexes': [0],
            'coverage': [{'question_id': 'q1', 'finding_indexes': [0]}],
            'rejections': [{'index': 1, 'reason': 'Unsupported claim about hidden failures.'}]}),
        msg({'findings': [good, bad]})])
    search_tool.ainvoke.return_value = json.dumps({'status': 'success', 'results': [{'url': URL, 'title': 'TaskGroup'}]})
    result = await run('Find two examples of TaskGroup behavior.')
    assert result['status'] == 'partial' and result['research']['reviews'] == 1
    assert result['research']['audit_completed'] and result['research']['repeat_blocked'] == 1
    assert driver.ainvoke.await_count == 6
    report = research_report(result)
    assert 'waits' in report and 'hides all' not in report
    assert '[Research:repair-stopped]' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_exhausted_tool_budget_still_allows_one_corrected_text_only_answer(monkeypatch, capsys):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    bad = {'text': 'The laboratory released a model.', 'url': URL, 'evidence_id': 'passage_2',
           'reported_at': day, 'event_at': day, 'event_timing': 'new'}
    good = {**bad, 'event_at': None, 'event_timing': 'unknown'}
    monkeypatch.setattr(research, 'research_policy', lambda *args: ResearchPolicy(max_calls=2))
    driver, _, reader = setup(monkeypatch, [msg({'questions': ['What happened?']}),
        call('web_search', query='AI news'), call('get_page_text', url=URL),
        msg({'findings': [bad]}), msg({'findings': [good]}),
        msg({'supported_indexes': [0], 'coverage': [{'question_id': 'q1', 'finding_indexes': [0]}],
             'requirement_checks': [{'id': name, 'met': True, 'finding_indexes': [0]}
                                    for name in ['freshness', 'event_timing']]})], reads=[json.dumps({
            'status': 'success', 'url': URL, 'reason': 'The laboratory released a model; its exact launch date was not specified.',
            'publication_date': day})])
    result = await run('Find one development reported in the past 48 hours. Distinguish publication dates from event dates.')
    assert result['status'] == 'succeeded' and result['research']['tool_calls'] == 2
    assert result['research']['reviews'] == 2 and result['research']['text_only_repair']
    assert reader.ainvoke.await_count == 1
    assert any(c.kwargs.get('tool_choice') == 'none' for c in driver.bind_tools.call_args_list)
    assert 'event date not established' in research_report(result)
    assert '[Research:text-repair]' in capsys.readouterr().out
