import json

from core.research_repairs import finding_key, remember_rejections, remove_repeated_rejections


URL = 'https://example.test/launch'


def source(identity='passage_1', text='The laboratory published a report about a model.'):
    return {'tool': 'get_page_text', 'status': 'success', 'result': json.dumps({
        'url': URL, 'reason': text, 'publication_date': '2026-10-30', 'evidence_id': identity})}


def claim(**fields):
    return {'text': 'The laboratory launched a model.', 'url': URL, 'evidence_id': 'passage_1',
            'reported_at': '2026-10-30', 'event_at': '2026-10-30', 'event_timing': 'new', **fields}


def test_new_passage_id_same_content_and_cosmetic_changes_do_not_unlock_rejected_finding():
    original = claim()
    evidence = [source(), source('passage_2')]
    saved = remember_rejections([original], [], evidence, {}, mechanical_failure=True, audit_completed=False)
    repeated = claim(text='THE laboratory   launched a model.', evidence_id='passage_2', event_timing='new event')
    fresh, blocked = remove_repeated_rejections([repeated], evidence, saved)
    assert not fresh and blocked == [repeated]


def test_unrelated_new_read_does_not_unlock_old_cited_evidence():
    evidence = [source()]
    previous = finding_key(claim(), evidence)
    evidence.append({'tool': 'get_page_text', 'status': 'success', 'result': json.dumps({
        'url': 'https://other.test/', 'reason': 'An unrelated article.', 'evidence_id': 'passage_2'})})
    assert finding_key(claim(), evidence) == previous


def test_equivalent_timestamp_serialization_is_still_the_same_rejected_finding():
    a = claim(reported_at='2026-10-30T10:00:00Z', event_at='2026-10-30T10:00:00Z')
    b = claim(reported_at='2026-10-30T06:00:00-04:00', event_at='2026-10-30T10:00:00+00:00')
    assert finding_key(a, [source()]) == finding_key(b, [source()])
    assert finding_key(a, [source()]) != finding_key({**a, 'event_at': '2026-10-30'}, [source()])


def test_changed_relevant_cited_passage_or_corrected_fields_can_be_reviewed_again():
    evidence = [source()]
    previous = finding_key(claim(), evidence)
    evidence.append(source('passage_2', 'The laboratory launched a model today.'))
    assert finding_key(claim(evidence_id='passage_2'), evidence) != previous
    assert finding_key(claim(event_timing='unknown', event_at=None), evidence) != previous
    assert finding_key(claim(event_date_quote='The laboratory launched a model today.'), evidence) != previous


def test_review_timeout_is_not_a_finding_rejection_and_accepted_facts_are_preserved():
    evidence = [source()]
    assert not remember_rejections([claim()], [], evidence, {}, mechanical_failure=False, audit_completed=False)
    assert not remember_rejections([claim()], [claim()], evidence, {}, mechanical_failure=False, audit_completed=True)
    rejected = remember_rejections([claim()], [], evidence, {}, mechanical_failure=False, audit_completed=True)
    assert finding_key(claim(), evidence) in rejected


def test_malformed_model_fields_do_not_crash_rejection_tracking():
    bad = {'text': ['not text'], 'url': ['not a URL'], 'evidence_id': []}
    saved = remember_rejections([bad], [], [], {}, mechanical_failure=True, audit_completed=False)
    assert saved


def test_one_mechanical_failure_does_not_blacklist_another_claim_when_review_times_out():
    valid, invalid = claim(), claim(text='A different unsupported claim.')
    evidence = [source()]
    saved = remember_rejections([valid, invalid], [], evidence, {},
        mechanical_failure=True, audit_completed=False, admissible=[valid])
    assert finding_key(invalid, evidence) in saved
    assert finding_key(valid, evidence) not in saved
