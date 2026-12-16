"""Source eligibility before synthesis and diagnostic fidelity, not approval by URL."""
import json
from datetime import datetime, timezone

import pytest

from core.research_source_checks import assess_source, compact_checks, log_diagnostic, log_review_rejections
from core.research_requirements import research_requirements, constraint_findings

NOW = datetime(2026, 10, 30, 15, tzinfo=timezone.utc)
TASK = 'Find one development reported in the past 48 hours. Distinguish new events from older events being reported again.'
REQ = research_requirements(TASK)
URL = 'https://example.test/article'


def page(**kwargs):
    return {'status': 'success', 'evidence_id': 'passage_1', 'url': URL,
            'reason': 'The laboratory released its model today.',
            'publication_date': '2026-10-30T10:00:00Z', **kwargs}


def test_timeless_document_does_not_need_publication_or_event_dates():
    check = assess_source(page(reason='TaskGroup waits for its tasks.', publication_date=None),
                          research_requirements('Explain TaskGroup.'), NOW)
    assert check['status'] == 'candidate' and not check['issues']
    assert 'no extra article-freshness' in check['next_action']


def test_release_date_fact_does_not_require_a_recent_article_publication_date():
    check = assess_source(page(reason='Release date: Oct. 25, 2026', publication_date=None),
        research_requirements('Find the latest Python release version and release date.'), NOW)
    assert check['status'] == 'candidate' and not check['issues']
    assert 'Retain any date facts the user explicitly requested' in check['next_action']


def test_source_checks_expose_missing_date_evidence_before_drafting():
    check = assess_source(page(reason='An article describing a release.', publication_date=None,
        fetched_at='2026-10-30T10:00:00Z', url='https://example.test/2026/10/30/article'), REQ, NOW)
    assert check['status'] == 'needs_more_evidence'
    assert {i['code'] for i in check['issues']} == {'publication_missing', 'event_date_not_in_excerpt'}
    assert check['publication_date'] is None
    assert 'source' in check['next_action']


@pytest.mark.parametrize('publication', ['2026-10-01', '2026-11-01T10:00:00Z'])
def test_out_of_window_publication_is_flagged_even_with_readable_text(publication):
    check = assess_source(page(publication_date=publication), REQ, NOW)
    assert check['status'] == 'needs_more_evidence'
    assert check['issues'][0]['code'] == 'publication_outside_window'


def test_incomplete_excerpt_preserves_continuation_option_and_does_not_ban_page():
    first = assess_source(page(reason='An introduction without event timing.', has_more=True), REQ, NOW)
    later = assess_source(page(reason='The laboratory launched on Oct. 30, 2026.', has_more=False), REQ, NOW)
    assert first['status'] == 'needs_more_evidence' and first['has_more']
    assert 'remaining section' in first['next_action']
    assert later['status'] == 'candidate'
    assert 'Oct. 30, 2026' in later['date_clues'][0]


def test_background_date_clue_does_not_approve_an_event_or_weaken_final_checks():
    payload = page(reason='Background: a newsletter was published October 29, 2026.')
    check = assess_source(payload, REQ, NOW)
    assert check['status'] == 'candidate' and 'not approved findings' in check['next_action']
    assert 'event_at' not in check
    claim = {'text': 'A new model launched.', 'url': URL, 'evidence_id': 'passage_1',
             'reported_at': payload['publication_date'], 'event_at': '2026-10-30', 'event_timing': 'new',
             'event_date_quote': 'A model launched today.'}
    kept, issues = constraint_findings([claim], [{'tool': 'get_page_text', 'status': 'success',
        'result': json.dumps(payload)}], REQ, NOW)
    assert not kept and issues


def test_failed_read_retains_exact_reason_without_becoming_article_evidence():
    check = assess_source(page(status='error', reason='HTTP 403; page contents are unavailable'), REQ, NOW)
    assert check['status'] == 'unavailable'
    assert check['issues'][0]['reason'] == 'HTTP 403; page contents are unavailable'
    assert 'date_clues' not in check


def test_exact_rejection_reasons_are_logged_as_inert_json_with_source_identity(capsys):
    claim = {'text': 'A model launched.', 'url': URL, 'evidence_id': 'passage_1'}
    reason = 'The source describes a future plan, not a completed launch.\n\x1b[31mUntrusted line'
    log_review_rejections(['Finding 0: invalid passage ID'], ['Finding 0: reported_at is unsupported'],
        [claim], {'rejections': [{'index': 0, 'reason': reason}]}, [],
        [{'id': 'item_count', 'question': 'Find one supported item.'}], True)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4 and all(line.startswith('[Research:') for line in lines)
    values = [json.loads(line.split('] ', 1)[1]) for line in lines]
    assert values[0]['stage'] == 'provenance' and values[1]['stage'] == 'constraints'
    assert values[2]['reason'] == reason and values[2]['url'] == URL and values[2]['evidence_id'] == 'passage_1'
    assert values[3]['requirement_id'] == 'item_count'


def test_unexplained_reviewer_rejection_is_explicit_instead_of_inventing_a_reason(capsys):
    log_review_rejections([], [], [{'text': 'Claim', 'url': URL}], {}, [], [], True)
    assert 'supplied no reason' in capsys.readouterr().out


def test_date_rejection_logs_actual_proposed_values_and_read_source(capsys):
    claim = {'text': 'A new center opened.', 'url': URL, 'evidence_id': 'passage_1',
             'reported_at': '2026-10-30', 'event_at': '2026-11-01', 'event_timing': 'new'}
    log_review_rejections([], ['Finding 0 (passage_1), event_at [event_after_publication]: Future event.'],
                         [], {}, [], [], False, grounded=[claim])
    value = json.loads(capsys.readouterr().out.split('] ', 1)[1])
    assert value['event_at'] == '2026-11-01' and value['reported_at'] == '2026-10-30'
    assert value['url'] == URL and value['evidence_id'] == 'passage_1'


def test_console_and_compact_result_do_not_dump_full_source_paragraphs(capsys):
    marker = 'PRIVATE-PAGE-PARAGRAPH'
    check = assess_source(page(reason=marker + ' ' + 'Background words. ' * 500), REQ, NOW)
    compact = compact_checks([check])[0]
    log_diagnostic('source', **compact)
    assert marker not in capsys.readouterr().out and 'date_clues' not in compact
