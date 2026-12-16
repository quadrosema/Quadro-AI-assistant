import json
from datetime import datetime, timezone

import pytest

from core.research_requirements import research_requirements, constraint_findings, missing_requirements
from core.research_evidence import grounded_findings
from core.research_report import research_report
from core.memory_policy import is_ephemeral_query
from core.task_plan import consolidate_research_plan

NOW = datetime(2026, 10, 24, 15, tzinfo=timezone.utc)
URL = 'https://example.test/announcement'
OTHER = 'https://other.test/docs'
TASK = 'Find two AI developments reported in the past 48 hours. Distinguish new events from older events being reported again.'


def evidence(url=URL, identity='passage_1', **metadata):
    return {'tool': 'get_page_text', 'status': 'success', 'result': json.dumps({
        'url': url, 'evidence_id': identity, 'reason': 'On October 23, 2026, the laboratory released a model.',
        'publication_date': '2026-10-24', **metadata})}


def finding(**kwargs):
    return {'text': 'The laboratory released a model.', 'url': URL, 'evidence_id': 'passage_1',
            'reported_at': '2026-10-24', 'event_at': '2026-10-23', 'event_timing': 'new',
            'event_date_quote': 'On October 23, 2026, the laboratory released a model.', **kwargs}


@pytest.mark.parametrize('word,minimum,maximum', [('two', 2, 2), ('up to two', 1, 2), ('3', 3, 3), ('12', 12, 8)])
def test_exact_count_is_distinct_from_upper_bound(word, minimum, maximum):
    requirements = research_requirements(f'Find {word} AI developments in the past 48 hours.')
    assert (requirements['min_items'], requirements['max_items']) == (minimum, maximum)
    assert requirements['window_hours'] == 48


def test_compare_constraints_preserve_integration_and_official_sources():
    requirements = research_requirements('Compare SearXNG and Crawl4AI using official documentation; can they work together locally for free?')
    assert {c['id'] for c in requirements['checks']} == {'comparison', 'authority', 'integration'}
    missing = missing_requirements(requirements, {'requirement_checks': [{'id': 'comparison', 'met': 'true'}]}, [finding()])
    assert len(missing) == 3  # A string or omitted check is not an approval.


def test_source_count_is_not_mistaken_for_number_of_findings():
    requirements = research_requirements('Use two official sources to identify the release.')
    assert requirements['min_items'] == 0 and requirements['min_sources'] == 2
    assert missing_requirements(requirements, {}, [finding()])[-1]['id'] == 'source_count'


def test_latest_version_needs_current_index_not_just_a_version_specific_whats_new_page():
    requirements = research_requirements('Find Python\'s latest stable release using the official website.')
    source = evidence(reason='This is the stable release of Python 3.15.0.')
    assert not constraint_findings([finding()], [source], requirements, NOW)[0]
    assert constraint_findings([finding()], [evidence(requested_url='https://example.test/downloads/latest/')],
                               requirements, NOW)[0]
    assert constraint_findings([finding()], [evidence(requested_url='https://example.test/downloads/')],
                               requirements, NOW)[0]


def test_overlong_answer_requests_compression_without_discarding_its_facts():
    requirements = research_requirements('Compare these tools concisely.')
    facts = [finding(text='A documented fact. ' * 30)]
    assert constraint_findings(facts, [evidence()], requirements, NOW)[0] == facts
    assert missing_requirements(requirements, {}, facts)[-1]['id'] == 'brevity'


@pytest.mark.parametrize('claim', ['Their documentation does not mention direct interoperability.',
    'This is a possible workflow despite no direct integration.', 'These tools are not natively integrated.'])
def test_absence_of_an_integration_page_cannot_replace_a_functional_comparison(claim):
    requirements = research_requirements('Compare these tools and whether they work together.')
    kept, issues = constraint_findings([finding(text=claim)],
                                      [evidence()], requirements, NOW)
    assert not kept and issues
    review = {'supported_indexes': [0], 'requirement_checks': [{'id': 'integration', 'met': True}]}
    assert any(c['id'] == 'integration' for c in missing_requirements(requirements, review, [finding()]))
    review['requirement_checks'][0]['finding_indexes'] = [0]
    relational = finding(text='Tool A can feed URLs to tool B in an inferred workflow.')
    assert not any(c['id'] == 'integration' for c in missing_requirements(requirements, review, [relational]))
    assert any(c['id'] == 'integration' for c in missing_requirements(requirements, review, [finding()]))
    review['requirement_checks'][0]['finding_indexes'] = [999]
    review['supported_indexes'].append(999)
    assert any(c['id'] == 'integration' for c in missing_requirements(requirements, review, [finding()]))


def test_display_does_not_erase_a_supported_sentence_with_a_long_qualification():
    text = ('The documented workflow provides usable results under the stated input conditions and '
            'processing constraints, with the important qualification that the two components require '
            'application code to connect their outputs and inputs correctly for this particular use case.')
    assert len(text.split()) > 35
    from core.research_report import _brief
    assert 'require application code' in _brief(text)


@pytest.mark.parametrize('changes', [
    {'reported_at': '2026-10-01'}, {'reported_at': '2026-10-25'},
    {'reported_at': '2026-10-24T12:00:00Z'},  # Invented precision.
    {'event_at': '2026-10-24'}, {'event_timing': 'older'}, {'reported_at': None},
])
def test_reading_a_page_does_not_qualify_unobserved_stale_future_or_mislabelled_dates(changes):
    kept, issues = constraint_findings([finding(**changes)], [evidence()], research_requirements(TASK), NOW)
    assert not kept and issues


def test_search_and_fetch_dates_never_prove_publication():
    source = evidence(publication_date=None, fetched_at='2026-10-24T12:00:00Z')
    kept, issues = constraint_findings([finding()], [source], research_requirements(TASK), NOW)
    assert not kept and issues


def test_date_only_on_boundary_cannot_establish_hourly_freshness():
    kept, issues = constraint_findings([finding(reported_at='2026-10-22')],
        [evidence(publication_date='2026-10-22')], research_requirements(TASK), NOW)
    assert not kept and issues


def test_recent_publication_can_explicitly_report_an_older_event():
    old = finding(event_at='2026-10-01', event_timing='older',
                  event_date_quote='The model launched on October 1, 2026.')
    source = evidence(reason='The model launched on October 1, 2026. This report was published October 24, 2026.')
    kept, issues = constraint_findings([old], [source], research_requirements(TASK), NOW)
    assert kept == [old] and not issues


@pytest.mark.parametrize('relative,event_date,valid', [('today', '2026-10-24', True),
    ('yesterday', '2026-10-23', True), ('Friday', '2026-10-23', True),
    ('yesterday', '2026-10-24', False), ('today', '2026-10-23', False)])
def test_relative_event_dates_require_real_quote_and_publication_anchor(relative, event_date, valid):
    quote = f'The laboratory released its new model {relative}.'
    claim = finding(event_at=event_date, event_date_quote=quote)
    kept, issues = constraint_findings([claim], [evidence(reason=quote)], research_requirements(TASK), NOW)
    assert bool(kept) is valid
    if valid:
        claim['event_date_quote'] = 'The laboratory announced a different product today.'
        assert not constraint_findings([claim], [evidence(reason=quote)], research_requirements(TASK), NOW)[0]


def test_relative_date_cannot_invent_event_clock_time_from_publication_time():
    quote = 'The laboratory released its new model today.'
    claim = finding(event_at='2026-10-24T01:23:45Z', event_date_quote=quote)
    kept, _ = constraint_findings([claim], [evidence(reason=quote)], research_requirements(TASK), NOW)
    assert kept[0]['event_at'] == '2026-10-24'


def test_plain_label_alias_and_excess_timestamp_precision_do_not_discard_valid_event_day():
    claim = finding(event_timing='new event', event_at='2026-10-23T00:00:00Z')
    kept, issues = constraint_findings([claim], [evidence()], research_requirements(TASK), NOW)
    assert not issues and kept[0]['event_at'] == '2026-10-23' and kept[0]['event_timing'] == 'new'


def test_concise_comparison_never_silently_discards_a_requested_fourth_criterion():
    requirements = research_requirements('Compare what A and B do, their cost, and whether they can work together. Keep it concise.')
    findings = [finding(text=f'Criterion {i}') for i in range(4)]
    assert len(constraint_findings(findings, [evidence()], requirements, NOW)[0]) == 4


def test_relative_today_uses_publication_timezone_instead_of_fetch_day():
    quote = 'The laboratory released its new model today.'
    claim = finding(reported_at='2026-10-23T21:30:00-04:00', event_at='2026-10-23', event_date_quote=quote)
    kept, issues = constraint_findings([claim], [evidence(publication_date=claim['reported_at'], reason=quote)],
                                      research_requirements(TASK), NOW)
    assert kept and not issues


def test_extra_items_are_bounded_but_fewer_than_requested_stays_incomplete():
    requirements = research_requirements(TASK)
    kept, issues = constraint_findings([finding(text=str(i)) for i in range(3)], [evidence()], requirements, NOW)
    assert len(kept) == 2 and not issues
    checks = {'requirement_checks': [{'id': c['id'], 'met': True} for c in requirements['checks']]}
    assert not missing_requirements(requirements, checks, kept)
    assert missing_requirements(requirements, checks, kept[:1])[0]['id'] == 'item_count'


def test_comparative_inference_keeps_both_real_passages_and_reference_buttons():
    sources = [evidence(), evidence(OTHER, 'passage_2')]
    claim = finding(supports=[{'url': OTHER, 'evidence_id': 'passage_2'}])
    kept, rejected = grounded_findings({'findings': [claim]}, sources)
    assert kept and not rejected
    report = research_report({'summary': json.dumps({'findings': kept}), 'evidence': sources,
        'evidence_checked': True, 'research': {'audit_completed': True}})
    assert report.count('[Here]') == 2 and 'not independently confirmed' not in report
    claim['supports'][0]['url'] = 'https://invented.test/'
    assert grounded_findings({'findings': [claim]}, sources)[1]


def test_internal_citation_ids_never_leak_inside_displayed_or_spoken_text():
    from core.reply_presentation import spoken_text
    claim = finding(text='Tool A is free (passage_1). Tool B reads pages (passage_2, passage_3).')
    report = research_report({'summary': json.dumps({'findings': [claim]}), 'evidence': [evidence()],
        'evidence_checked': True, 'research': {'audit_completed': True}})
    assert 'passage_' not in report and 'passage_' not in spoken_text(report)
    assert 'Tool A is free' in report and '[Here]' in report


def test_reviewed_multi_sentence_answer_keeps_its_last_requested_criteria():
    claim = finding(text=('SearXNG is a free metasearch engine (passage_1). '
        'Crawl4AI converts web pages into useful Markdown and structured data (passage_2). '
        'Both can run locally for free, using a self-hosted instance or a Python library. '
        'An inferred workflow uses search result URLs as input to the crawler.'))
    report = research_report({'summary': json.dumps({'findings': [claim]}), 'evidence': [evidence()],
        'evidence_checked': True, 'research': {'audit_completed': True}})
    assert 'Both can run locally for free' in report
    assert 'An inferred workflow uses search result URLs as input to the crawler.' in report
    assert 'passage_' not in report


@pytest.mark.parametrize('goal,expected', [
    (TASK, True), ('Find the latest AI news', True),
    ('Find the latest stable Python release', True),
    ('Research the history of AI news coverage', False),
    ('Compare tool architecture', False),
    ('Save this report of developments in the past 48 hours', False),
])
def test_temporary_research_does_not_pollute_permanent_memory(goal, expected):
    assert is_ephemeral_query(goal) is expected


def test_pure_research_plan_consolidates_without_weakening_write_dependencies():
    plan = [{'id': 't1', 'agent': 'research_agent', 'task': 'Research A', 'depends_on': []},
            {'id': 't2', 'agent': 'research_agent', 'task': 'Compare A and B', 'depends_on': ['t1']}]
    combined = consolidate_research_plan(plan, 'Compare A and B locally for free')
    assert len(combined) == 1 and combined[0]['task'] == 'Compare A and B locally for free'
    assert not combined[0]['depends_on']
    mixed = [*plan, {'id': 't3', 'agent': 'memory_agent', 'task': 'Save results', 'depends_on': ['t2']}]
    assert consolidate_research_plan(mixed, 'Compare then save') == mixed
