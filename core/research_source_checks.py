"""Cheap checks on each read excerpt, before the next research decision.

These establish availability and date-evidence gaps, never truth, relevance,
official-source status or semantic support. Final finding review still applies.
"""
import json
import re

from core.research_dates import check_dates, parse_date, temporal_context

DATE_CLUE = re.compile(
    r'\b\d{4}-\d{2}-\d{2}\b|\b(?:today|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b'
    r'|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|'
    r'Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2}\b', re.I)


def assess_source(payload, requirements, now):
    """An adverse check means obtain more evidence, not silently reject a page."""
    result = {'evidence_id': payload.get('evidence_id'), 'url': payload.get('url'),
              'status': 'candidate', 'issues': [],
              'checked_at': now.isoformat(),
              'window_hours': requirements.get('publication_window_hours', requirements.get('window_hours')),
              'publication_date': payload.get('publication_date'),
              'has_more': payload.get('has_more') is True}
    def issue(code, reason):
        result['issues'].append({'code': code, 'reason': reason})
    text = payload.get('reason', '')
    if payload.get('status') != 'success' or not isinstance(text, str) or not text.strip():
        result['status'] = 'unavailable'
        issue('read_failed', text if isinstance(text, str) and text else 'No readable source text was returned.')
        result['next_action'] = 'Use another readable source; this response contains no usable article passage.'
        return result

    hours = requirements.get('publication_window_hours', requirements.get('window_hours'))
    publication = parse_date(payload.get('publication_date'))
    if hours is not None:
        if not publication:
            issue('publication_missing', 'No usable publisher publication metadata in this read. '
                  'Find an explicit publication statement or another source; search/fetch dates cannot replace it.')
        else:
            _, errors = check_dates({'reported_at': payload['publication_date']}, [payload],
                                    {'window_hours': hours, 'event_timing': False}, now)
            for error in errors:
                issue(error['code'], error['fix'])
    clues = []
    if requirements.get('event_timing'):
        for match in DATE_CLUE.finditer(text):
            start = max(text.rfind('\n', 0, match.start()) + 1, match.start()-160)
            end = text.find('\n', match.end())
            end = min(end if end >= 0 else len(text), start + 450)
            clause = text[start:end].strip()
            if len(clause) >= 12 and clause not in clues:
                clues.append(clause)
            if len(clues) == 3:
                break
        if not clues:
            issue('event_date_not_in_excerpt', 'No explicit event-date wording was found in the current excerpt. '
                  'Publication time alone does not date the reported event. Unless an exact date is required, '
                  'an otherwise supported finding may explicitly disclose an unknown event date.')
    result['date_clues'] = clues
    if requirements.get('event_timing') and publication:
        result['temporal_context'] = temporal_context(payload)
    if result['issues']:
        result['status'] = 'needs_more_evidence'
        result['next_action'] = ('Read a relevant remaining section from this snapshot, or find an original/alternative '
            'source now. Do not draft an answer treating these missing dates as established.' if result['has_more'] else
            'Find an original/alternative source or an explicit publication statement now; do not reuse search dates.')
    else:
        result['next_action'] = (
            'Candidate only: match each date clue to the actual event, verify relevance and source '
            'authority, then cite its passage. Date mentions and readable pages are not approved findings.'
            if hours is not None or requirements.get('event_timing') else
            'Readable candidate: assess relevance, source authority and requested coverage. '
            'There is no extra article-freshness or event-timing qualification. Retain any date facts '
            'the user explicitly requested. This is not approval of its claims.')
    return result


def log_diagnostic(label, **fields):
    # JSON keeps source/reviewer-controlled newlines and terminal escapes inert.
    # Do not dump prompts, credentials or full page bodies to the console.
    print('[Research:' + label + '] ' + json.dumps(fields, ensure_ascii=True, default=str), flush=True)


def log_review_rejections(provenance, constraints, candidates, review, accepted, missing, audit_completed,
                          *, proposed=(), grounded=()):
    def context(reason, values):
        match = re.match(r'Finding (\d+)\b', reason)
        index = int(match[1]) if match else -1
        if not 0 <= index < len(values) or not isinstance(values[index], dict):
            return {}
        return {'finding_index': index, **{key: values[index].get(key) for key in
            ('url', 'evidence_id', 'reported_at', 'event_at', 'event_timing')}}
    for reason in provenance:
        log_diagnostic('reject', stage='provenance', reason=reason, **context(reason, proposed))
    for reason in constraints:
        log_diagnostic('reject', stage='constraints', reason=reason, **context(reason, grounded))
    supplied = review.get('rejections', [])
    supplied = supplied if isinstance(supplied, list) else []
    accepted_keys = {(f['text'], f['url']) for f in accepted}
    for index, finding in enumerate(candidates):
        if (finding['text'], finding['url']) in accepted_keys:
            continue
        rejection = next((r for r in supplied if isinstance(r, dict) and type(r.get('index')) is int
                          and r['index'] == index), {})
        log_diagnostic('reject', stage='meaning', finding_index=index, url=finding['url'],
            evidence_id=finding.get('evidence_id'), reason=rejection.get('reason') or
            ('Reviewer did not approve this finding and supplied no reason.' if audit_completed else
             'No completed semantic review approved this finding.'))
    for requirement in missing:
        log_diagnostic('missing', requirement_id=requirement.get('id'), reason=requirement.get('question'))


def compact_checks(checks):
    """Keep diagnostics in the result without copying source paragraphs twice."""
    return [{key: check.get(key) for key in ('evidence_id', 'url', 'status', 'issues', 'publication_date',
                                            'checked_at', 'window_hours')}
            for check in checks[-8:]]
