"""Request constraints and conservative date checks, independent of model wording.

Semantic relevance, authority and event identity still need the evidence reviewer.
These checks cannot establish that a publisher's assertion is true.
"""
import re
from datetime import datetime, timezone

from core.research_evidence import identified_passages, normalized
from core.research_dates import check_dates


def research_requirements(task):
    text = ' '.join(task.casefold().split())
    numbers = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
               'six': 6, 'seven': 7, 'eight': 8}
    count = re.search(r'\b(?:(up to|at most)\s+)?(\d+|' + '|'.join(numbers) +
                      r')\s+(?:\w+\s+){0,2}(?:developments?|stories|articles?|items?|examples?|sources?|reasons?|recommendations?)\b', text)
    minimum, maximum = 0, 8
    source_minimum = 0
    if count:
        number = numbers.get(count[2], int(count[2]) if count[2].isdigit() else 0)
        # Requirements above the bounded answer capacity remain unresolved.
        minimum, maximum = (1 if count[1] else number), min(number, 8)
        if re.search(r'\bsources?\b', count[0]):
            source_minimum, minimum, maximum = minimum, 0, 8
    window = re.search(r'\b(?:past|last|previous)\s+(\d+)\s*(hours?|days?|weeks?)\b', text)
    hours = int(window[1]) * (24 if window[2].startswith('day') else
                             168 if window[2].startswith('week') else 1) if window else None
    comparison = bool(re.search(r'\b(compare|comparison|versus)\b', text))
    integration = comparison and bool(re.search(r'\b(work together|used together|integrat\w*|interoperab\w*)\b', text))
    checks = []
    if comparison:
        checks.append({'id': 'comparison', 'question':
            'Answer the requested comparison, including relationships/integration and every explicitly requested criterion.'})
    if integration:
        checks.append({'id': 'integration', 'question':
            'Explain whether/how the tools can work together, citing their documented functions. Absence of an integration page is not an answer.'})
    if re.search(r'\bofficial\s+(?:documentation|website|sources?|documents?)\b', text):
        checks.append({'id': 'authority', 'question':
            'Use the actual official documentation/website of each requested subject for its claims.'})
    latest_release = bool(re.search(r'\b(?:latest|newest)\s+(?:stable\s+)?(?:\w+\s+){0,2}(?:release|version)\b', text))
    if latest_release:
        checks.append({'id': 'latest_release', 'question':
            'Establish the current full stable version, including patch releases, from a current release index/latest-release redirect; version-specific documentation alone is insufficient.'})
    occurrence_window = hours if hours is not None and re.search(
        r'\b(?:occurred|happened|took place|launched|released)\b.{0,45}'
        r'\b(?:past|last|previous)\s+\d+\s*(?:hours?|days?|weeks?)\b', text) else None
    publication_window = hours if occurrence_window is None or re.search(r'\b(?:reported|published)\b', text) else None
    if publication_window is not None:
        checks.append({'id': 'freshness', 'question':
            f'Every listed item is a specific development reported within the past {publication_window} hours; '
            'this window applies to publication, not automatically to when its event occurred.'})
    event_timing = occurrence_window is not None or bool(re.search(r'\b(?:older events|new events|when .*happened|event dates?)\b', text))
    event_date_required = occurrence_window is not None or bool(re.search(
        r'\b(?:exact|confirmed|verified|known)\s+event dates?\b|\bevent dates?\s+must\s+be\s+(?:known|confirmed|verified)\b', text))
    if event_timing:
        checks.append({'id': 'event_timing', 'question':
            'Keep publication dates separate from supported event dates. State unknown event dates or uncertain '
            'event recency explicitly, without inventing time precision; distinguish planned from completed events.'})
    if occurrence_window is not None:
        checks.append({'id': 'event_occurrence', 'question':
            f'Each event must actually have occurred within the past {occurrence_window} hours; '
            'publication recency alone and planned/uncertain events do not satisfy this.'})
    return {'min_items': minimum, 'max_items': maximum, 'min_sources': source_minimum,
            'window_hours': hours, 'latest_release': latest_release,
            'publication_window_hours': publication_window, 'event_window_hours': occurrence_window,
            'event_date_required': event_date_required,
            'max_words': max(80, minimum * 25),
            'event_timing': event_timing, 'checks': checks}


def constraint_findings(findings, evidence, requirements, now=None):
    """Reject unobserved/out-of-window dates before model semantic approval."""
    now = now or datetime.now(timezone.utc)
    passages = identified_passages(evidence)
    kept, issues = [], []
    current_index = any(re.search(r'(?:^|/)latest(?:/|$)|/(?:releases|downloads)/?$',
                                   str(s.get('requested_url', s.get('url', ''))).split('?')[0]) or
                        re.search(r'\blatest\s+(?:stable\s+)?(?:release|version)\b', s.get('reason', ''), re.I)
                        for s in passages.values())
    for index, finding in enumerate(findings):
        source = passages.get(finding.get('evidence_id'), {})
        sources = [source, *[passages[s['evidence_id']] for s in finding.get('supports', [])
                              if s.get('evidence_id') in passages]]
        if requirements.get('latest_release') and not current_index:
            issues.append('Read a current release index or latest-release redirect to establish the full current version, not just a major-version What\'s New page.')
            continue
        absence = re.search(
                r'\b(?:does? not|do not|doesn.t|don.t|neither)\b.{0,70}\b(?:mention|document)\w*\b'
                r'|\bno\b.{0,50}\b(?:mention|documentation)\b'
                r'|\b(?:no|without|lacks?|lacking|absence of)\s+(?:(?:direct|native|official|documented)\s+)?integration\b'
                r'|\bnot\s+(?:directly\s+|natively\s+|officially\s+)?integrated\b', finding['text'], re.I)
        explicit_negative = absence and any(normalized(absence[0]) in normalized(s.get('reason', '')) for s in sources)
        if any(c['id'] == 'integration' for c in requirements['checks']) and absence and not explicit_negative:
            issues.append('A lack of documentation mentioning both tools does not answer how their functions can work together.')
            continue
        finding, date_issues = check_dates(finding, sources, requirements, now)
        if date_issues:
            issues.extend(f'Finding {index} ({finding.get("evidence_id", finding["url"])}), '
                          f'{issue["field"]} [{issue["code"]}]: {issue["fix"]}' for issue in date_issues)
            continue
        kept.append(finding)
    return kept[:requirements['max_items']], list(dict.fromkeys(issues))


def missing_requirements(requirements, review, findings, candidates=None):
    checks = review.get('requirement_checks', [])
    passed = {c.get('id') for c in checks if isinstance(c, dict) and
              c.get('met') is True and isinstance(c.get('id'), str)} if isinstance(checks, list) else set()
    # Integration approval must identify an actually accepted answer, rather
    # than a free-floating yes beside two unrelated definitions.
    if isinstance(checks, list):
        supported = review.get('supported_indexes', [])
        candidates = findings if candidates is None else candidates
        candidate_count = len(candidates)
        supported = {i for i in supported if type(i) is int and 0 <= i < candidate_count} if isinstance(supported, list) else set()
        rejected = review.get('rejections', [])
        if isinstance(rejected, list):
            supported -= {r.get('index') for r in rejected if isinstance(r, dict) and type(r.get('index')) is int}
        integration = next((c for c in checks if isinstance(c, dict) and c.get('id') == 'integration'), {})
        refs = integration.get('finding_indexes', [])
        if not isinstance(refs, list) or not refs or any(type(i) is not int or i not in supported for i in refs):
            passed.discard('integration')
        elif not any(re.search(
                r'\b(?:workflow|pipeline|work together|can work|cannot work|compatible|incompatible|'
                r'interoperab\w*|combin\w*|feed\w*|connect\w*|then|pass\w*\s+.{0,50}\bto)\b',
                candidates[i]['text'], re.I) for i in refs):
            # A reviewer cannot satisfy a relationship question with an index
            # pointing only to definitions or a shared cost statement.
            passed.discard('integration')
    missing = [dict(c) for c in requirements['checks'] if c['id'] not in passed]
    if len(findings) < requirements['min_items']:
        missing.append({'id': 'item_count', 'question':
            f"Find {requirements['min_items']} distinct supported items; only {len(findings)} qualified."})
    urls = {f['url'] for f in findings}
    urls.update(s['url'] for f in findings for s in f.get('supports', []))
    if len(urls) < requirements.get('min_sources', 0):
        missing.append({'id': 'source_count', 'question':
            f"Use at least {requirements['min_sources']} distinct read sources; only {len(urls)} support the answer."})
    if requirements.get('max_words') and sum(len(f['text'].split()) for f in findings) > requirements['max_words']:
        missing.append({'id': 'brevity', 'question':
            f"Combine the findings into at most {requirements['max_words']} words while retaining every requested fact and supporting passage."})
    return missing
