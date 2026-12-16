"""Date provenance, calendar precision, and repairs from real read passages."""
from datetime import datetime, timezone
import json

import pytest

from core.research_dates import check_dates, relative_day, temporal_context, date_repair_context
from core.research_requirements import constraint_findings, research_requirements
from tests.test_research_requirements import evidence, finding, TASK, NOW


def check(claim, text, publication='2026-10-24T10:00:00Z'):
    return check_dates(claim, [{'reason': text, 'publication_date': publication}], research_requirements(TASK), NOW)


def test_copying_publication_time_does_not_supply_event_evidence():
    text = 'The laboratory released its new model today.'
    claim = finding(reported_at='2026-10-24T10:00:00Z', event_at='2026-10-24T10:00:00Z', event_date_quote=None)
    _, errors = check(claim, text)
    assert errors[0]['code'] == 'event_quote_missing'
    assert 'Do not copy publication timestamps' in errors[0]['fix']
    repaired, errors = check({**claim, 'event_date_quote': text}, text)
    assert not errors and repaired['event_at'] == '2026-10-24'
    assert repaired['reported_at'] == '2026-10-24T10:00:00Z'
    assert claim['event_at'] == '2026-10-24T10:00:00Z'  # No mutation of proposed/previous findings.


def test_event_date_in_body_cannot_override_publisher_publication_metadata():
    quote = 'The laboratory launched on October 1, 2026.'
    claim = finding(reported_at='2026-10-01', event_at='2026-10-01',
                    event_timing='older', event_date_quote=quote)
    _, errors = check(claim, quote)
    assert any(e['code'] == 'publication_unobserved' for e in errors)


def test_date_in_body_requires_a_publication_statement_when_metadata_is_missing():
    quote = 'The laboratory launched on October 23, 2026.'
    claim = finding(reported_at='2026-10-23', event_date_quote=quote)
    _, errors = check(claim, quote, None)
    assert any(e['code'] == 'publication_unobserved' for e in errors)
    _, errors = check(claim, quote + '\nPublished on October 23, 2026.', None)
    assert not errors


def test_absolute_event_quote_must_describe_the_event_not_unrelated_page_date():
    text = 'The model launched on October 1, 2026. A newsletter was published on October 23, 2026.'
    claim = finding(event_date_quote='The model launched on October 1, 2026.')
    _, errors = check(claim, text)
    assert any(e['code'] == 'event_date_unobserved' for e in errors)
    good, errors = check({**claim, 'event_at': '2026-10-01', 'event_timing': 'older'}, text)
    assert good['event_timing'] == 'older' and not errors


@pytest.mark.parametrize('relative', ['today and yesterday', 'Monday or Tuesday', 'next Friday', 'every Friday'])
def test_ambiguous_or_future_relative_references_are_not_resolved(relative):
    assert relative_day('The company announced it ' + relative + '.', '2026-10-24') is None


def test_relative_anchor_preserves_publisher_offset_when_model_uses_equivalent_utc_timestamp():
    quote = 'The company released the model today.'
    claim = finding(reported_at='2026-10-24T01:30:00Z', event_at='2026-10-23', event_date_quote=quote)
    result, errors = check(claim, quote, '2026-10-23T21:30:00-04:00')
    assert not errors and result['event_at'] == '2026-10-23'


def test_supporting_page_relative_date_uses_its_own_publication_anchor():
    quote = 'The laboratory launched its model yesterday.'
    claim = finding(reported_at='2026-10-25', event_at='2026-10-22',
                    event_timing='older', event_date_quote=quote)
    sources = [{'reason': 'Background on the earlier launch.', 'publication_date': '2026-10-25'},
               {'reason': quote, 'publication_date': '2026-10-23'}]
    now = datetime(2026, 10, 25, 15, tzinfo=timezone.utc)
    result, errors = check_dates(claim, sources, research_requirements(TASK), now)
    assert not errors and result['event_at'] == '2026-10-22'


def test_reported_window_preserves_event_day_at_cutoff_and_discloses_uncertain_recency():
    text = 'The model launched on October 22, 2026.'
    for label in ['new', 'older']:
        result, errors = check(finding(event_at='2026-10-22', event_timing=label, event_date_quote=text), text)
        assert not errors and result['event_at'] == '2026-10-22' and result['event_timing'] == 'unknown'


def test_today_near_publisher_midnight_is_not_an_event_after_publication():
    text = 'The company released the model today.'
    claim = finding(reported_at='2026-10-24T00:15:00+03:00', event_at='2026-10-24', event_date_quote=text)
    result, errors = check(claim, text, claim['reported_at'])
    assert not errors and result['event_at'] == '2026-10-24'


def test_hint_has_real_quote_calendar_day_and_no_automatic_event_assignment():
    quote = 'The company released the model yesterday.'
    hints = temporal_context({'reason': quote, 'publication_date': '2026-10-24T09:00:00Z'})
    assert hints['references'][0]['calendar_day'] == '2026-10-23'
    assert hints['references'][0]['event_date_quote'] == quote
    assert 'semantic review' in hints['references'][0]['use']
    assert 'event_at' not in hints
    assert not temporal_context({'reason': quote, 'fetched_at': '2026-10-24'})['references']


def test_structured_feedback_identifies_finding_field_and_observed_date_hints():
    quote = 'The company released the model yesterday.'
    source = evidence(reason=quote, publication_date='2026-10-24T09:00:00Z')
    claim = finding(reported_at='2026-10-24T09:00:00Z', event_at='2026-10-24T09:00:00Z', event_date_quote=None)
    repairs = date_repair_context([claim], [source], research_requirements(TASK), NOW)
    assert repairs[0]['finding_index'] == 0 and repairs[0]['evidence_id'] == 'passage_1'
    assert repairs[0]['issues'][0]['field'] == 'event_date_quote'
    assert repairs[0]['source_temporal_context']['references'][0]['calendar_day'] == '2026-10-23'
    assert not date_repair_context([claim], [{**source, 'status': 'error'}], research_requirements(TASK), NOW)


def test_false_quote_cannot_pass_using_another_date_mentioned_elsewhere():
    claim = finding(event_date_quote='A fabricated clause on October 23, 2026.')
    kept, issues = constraint_findings([claim], [evidence()], research_requirements(TASK), NOW)
    assert not kept and any('event_quote_missing' in issue for issue in issues)


def test_event_timestamp_is_kept_only_if_the_event_clause_observes_its_clock_time():
    quote = 'The service launched at 2026-10-23T18:45:00Z.'
    claim = finding(event_at='2026-10-23T18:45:00Z', event_date_quote=quote)
    kept, errors = check(claim, quote)
    assert kept['event_at'] == claim['event_at'] and not errors


def test_publication_day_can_use_its_actual_metadata_time_for_hourly_window():
    now = datetime(2026, 10, 24, 15, tzinfo=timezone.utc)
    claim = finding(reported_at='2026-10-22', event_timing='older', event_at='2026-10-01',
                    event_date_quote='The model launched on October 1, 2026.')
    kept, errors = check_dates(claim, [{'reason': claim['event_date_quote'],
        'publication_date': '2026-10-22T18:00:00Z'}], research_requirements(TASK), now)
    assert kept['reported_at'] == '2026-10-22' and not errors


def test_captured_cnet_boundary_keeps_recent_publication_and_supported_event_day():
    now = datetime(2026, 10, 30, 17, 41, tzinfo=timezone.utc)
    quote = 'The laboratory announced its model on Wednesday.'
    claim = finding(reported_at='2026-10-28T16:51:37-04:00', event_at='2026-10-28',
                    event_timing='new', event_date_quote=quote)
    source = {'reason': quote, 'publication_date': claim['reported_at']}
    result, errors = check_dates(claim, [source], research_requirements(TASK), now)
    assert not errors and result['reported_at'] == claim['reported_at']
    assert result['event_at'] == '2026-10-28' and result['event_timing'] == 'unknown'


def test_explicit_event_occurrence_window_still_rejects_boundary_ambiguity():
    text = 'The model launched on October 22, 2026.'
    req = research_requirements('Find one event that occurred in the past 48 hours.')
    assert req['publication_window_hours'] is None and req['event_window_hours'] == 48
    _, errors = check_dates(finding(event_at='2026-10-22', event_date_quote=text),
        [{'reason': text, 'publication_date': '2026-10-24'}], req, NOW)
    assert any(e['code'] == 'event_outside_window' for e in errors)


def test_missing_event_date_can_be_disclosed_but_an_asserted_false_date_cannot():
    text = 'The laboratory released a model. Its launch date was not specified.'
    claim = finding(event_at=None, event_timing='unknown', event_date_quote=None)
    result, errors = check(claim, text)
    assert not errors and 'event_at' not in result and result['event_timing'] == 'unknown'
    _, errors = check({**claim, 'event_at': '2026-10-01'}, text)
    assert any(e['code'] == 'event_quote_missing' for e in errors)
    required = research_requirements('Find one development reported in the past 48 hours with a confirmed event date.')
    assert required['event_timing'] and required['event_date_required']
    _, errors = check_dates(claim, [{'reason': text, 'publication_date': '2026-10-24'}], required, NOW)
    assert any(e['code'] == 'event_date_missing' for e in errors)


def test_planned_future_date_needs_planning_wording_and_does_not_count_as_occurred():
    quote = 'The laboratory will open its center on November 1, 2026.'
    claim = finding(text='The laboratory plans to open a center.', event_at='2026-11-01',
                    event_timing='planned', event_date_quote=quote, reported_at='2026-10-30')
    now = datetime(2026, 10, 30, 15, tzinfo=timezone.utc)
    sources = [{'reason': quote, 'publication_date': '2026-10-30'}]
    result, errors = check_dates(claim, sources, research_requirements(TASK), now)
    assert not errors and result['event_timing'] == 'planned'
    _, errors = check_dates({**claim, 'event_timing': 'new'}, sources, research_requirements(TASK), now)
    assert any(e['code'] == 'event_after_publication' for e in errors)
    _, errors = check_dates(claim, sources, research_requirements('Find an event that occurred in the past 48 hours.'), now)
    assert any(e['code'] == 'event_outside_window' for e in errors)


def test_unknown_event_label_cannot_bypass_stale_publication():
    claim = finding(reported_at='2026-10-01', event_at=None, event_timing='unknown')
    _, errors = check(claim, 'A release with no known date.', '2026-10-01')
    assert any(e['code'] == 'publication_outside_window' for e in errors)


def test_unrequested_publication_fields_do_not_impose_freshness_on_a_release_date_lookup():
    claim = finding(text='Python 3.15.2 was released on October 25, 2026.',
                    reported_at='2026-10-25T00:00:00Z', event_at='2026-10-25T00:00:00Z')
    _, errors = check_dates(claim, [{'reason': 'Release date: Oct. 25, 2026', 'publication_date': None}],
        research_requirements('Find the latest Python release version and release date.'), NOW)
    assert not errors


def test_display_separates_publication_from_unknown_event_date_or_uncertain_event_recency():
    from core.research_report import research_report
    for claim, expected in [(finding(event_at=None, event_timing='unknown'), 'event date not established'),
                            (finding(event_timing='unknown'), 'event Oct 23, 2026, recency uncertain')]:
        report = research_report({'summary': json.dumps({'findings': [claim]}), 'evidence': [evidence()],
            'evidence_checked': True, 'research': {'audit_completed': True, 'requirements': research_requirements(TASK)}})
        assert 'Reported Oct 24, 2026' in report and expected in report
