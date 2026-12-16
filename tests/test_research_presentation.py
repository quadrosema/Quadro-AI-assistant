import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from core.research_report import research_report, research_sources
from core.reply_presentation import reference_parts, spoken_text
from core.nodes import research_agent

URL = 'https://example.test/story'
OTHER = 'https://example.test/other'


def search_evidence():
    return {'tool': 'web_search', 'status': 'success', 'result': json.dumps({
        'status': 'success', 'results': [{'title': 'Laboratory releases a model',
        'snippet': 'The laboratory says it released a model.', 'url': URL},
        {'title': 'Other development', 'snippet': 'An unrelated snippet', 'url': OTHER}]})}


def answer(*findings, read=False, **kwargs):
    evidence = [search_evidence()]
    if read:
        evidence.append({'tool': 'get_page_text', 'status': 'success',
                         'arguments': {'url': URL}, 'result': json.dumps({'url': URL, 'reason': 'Actual page excerpt'})})
    return {'agent': 'research_agent', 'status': 'succeeded', 'structured_answer': True,
            'summary': json.dumps({'findings': list(findings)}), 'evidence': evidence, **kwargs}


def test_unread_model_claim_is_replaced_by_preview_and_never_looks_verified():
    result = answer({'text': 'The laboratory definitely earned one billion dollars.', 'url': URL})
    report = research_report(result)
    assert 'Unverified search previews' in report and 'Laboratory releases a model' in report
    assert 'billion' not in report and report.count(URL) == 1
    assert 'Sources:' not in report and 'snippet' not in report


def test_read_findings_keep_one_citation_without_repeating_unused_search_material():
    report = research_report(answer({'text': 'The laboratory reports a model release.', 'url': URL}, read=True))
    assert 'The laboratory reports a model release.' in report
    assert report.count(URL) == 1 and f'[Here]({URL})' in report
    assert OTHER not in report and 'Other development' not in report
    assert 'not independently confirmed' in report
    assert len(spoken_text(report).split()) < 35 and 'https' not in spoken_text(report)


def test_fabricated_url_never_becomes_a_button_or_supported_claim():
    report = research_report(answer({'text': 'Invented claim', 'url': 'https://invented.test/'}, read=True))
    assert 'invented.test' not in report and 'Invented claim' not in report


def test_detail_expansion_preserves_full_explanation_and_still_does_not_speak_references():
    text = 'A useful explanation with qualifications. ' * 18
    default = research_report(answer({'text': text, 'url': URL}, read=True))
    detailed = research_report(answer({'text': text, 'url': URL}, read=True, detail_requested=True))
    assert len(spoken_text(default).split()) < 50
    assert text.strip() in detailed and len(spoken_text(detailed)) > len(spoken_text(default))
    assert URL not in spoken_text(detailed)


def test_speech_preserves_uncertainty_and_independent_action_but_removes_old_references():
    legacy = ('Unverified preview: a model was announced.\nSources:\n'
              '* Announcement [Here](https://example.test/story)\n'
              'Search previews (snippets; unverified):\nLong repeated headline\nhttps://example.test/story\n\n'
              'I opened Notepad.')
    spoken = spoken_text(legacy)
    assert spoken == 'Unverified preview: a model was announced. I opened Notepad.'
    assert spoken_text('Sources disagree about the announcement.') == 'Sources disagree about the announcement.'


def test_reference_extraction_preserves_unicode_order_and_escapes_are_not_html_links():
    visible, urls = reference_parts('مرحبا. [Here](https://example.test/عربي)\n'
                                    'Hola. [Here](https://example.test/other)\nhttps://example.test/other')
    assert visible == 'مرحبا.\nHola.' and urls == ['https://example.test/عربي', OTHER]
    visible, urls = reference_parts('[Here](javascript:alert(1)) <script>bad</script>')
    assert not urls and '<script>' in visible


@pytest.mark.asyncio
async def test_actual_research_graph_cannot_finish_after_only_search_previews(monkeypatch):
    search = MagicMock(name='search'); search.name = 'web_search'
    search.ainvoke = AsyncMock(return_value=search_evidence()['result'])
    read = MagicMock(name='read'); read.name = 'get_page_text'
    read.ainvoke = AsyncMock(return_value=json.dumps({'status': 'success', 'url': URL, 'reason': 'A model release was announced.'}))
    final = json.dumps({'findings': [{'text': 'The laboratory announced a model.', 'url': URL,
                                    'quote': 'A model release was announced.'}]})
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='{"questions":["What model news is available?"]}'),
        AIMessage(content='', tool_calls=[{'id': 's', 'name': 'web_search', 'args': {'query': 'model release'}}]),
        AIMessage(content=final), AIMessage(content=final),
        AIMessage(content='{"supported_indexes":[0],"coverage":[{"question_id":"q1","finding_indexes":[0]}]}')])
    monkeypatch.setattr(research_agent, 'get_driver', lambda: driver)
    monkeypatch.setattr(research_agent, 'RESEARCH_TOOLS', [search, read])
    output = (await research_agent.run_research_agent({'goal': 'Find model news'}))['completed_subtasks'][0]
    search.ainvoke.assert_awaited_once(); read.ainvoke.assert_awaited_once()
    assert output['status'] == 'succeeded' and output['verification_level'] == 'source_pages_read'
    assert len(output['evidence']) == 2 and read.ainvoke.await_args.args[0]['url'] == URL
    assert '[Here]' in research_report(output)


@pytest.mark.asyncio
async def test_blocked_reads_stay_partial_without_repeating_the_same_url(monkeypatch):
    search = MagicMock(); search.name = 'web_search'
    search.ainvoke = AsyncMock(return_value=search_evidence()['result'])
    read = MagicMock(); read.name = 'get_page_text'
    read.ainvoke = AsyncMock(return_value=json.dumps({'status': 'error', 'reason': 'HTTP 403; page contents are unavailable'}))
    driver = MagicMock(); driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='{"questions":["What model news is available?"]}'),
        AIMessage(content='', tool_calls=[{'id': 's', 'name': 'web_search', 'args': {'query': 'model news'}}]),
        *[AIMessage(content='{"findings":[]}') for _ in range(4)]])
    monkeypatch.setattr(research_agent, 'get_driver', lambda: driver)
    monkeypatch.setattr(research_agent, 'RESEARCH_TOOLS', [search, read])
    output = (await research_agent.run_research_agent({'goal': 'Find model news'}))['completed_subtasks'][0]
    assert output['status'] == 'partial' and len(output['evidence']) == 3
    assert [call.args[0]['url'] for call in read.ainvoke.await_args_list] == [URL, OTHER]
    report = research_report(output)
    assert 'Unverified search previews' in report and 'blocked access' in report
    assert '{"findings"' not in report and 'HTTP 403' not in report
