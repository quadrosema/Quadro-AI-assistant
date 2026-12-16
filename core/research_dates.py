"""Publication/event checks and bounded repair context from actually read pages.

Calendar arithmetic is deterministic; deciding WHICH event a dated clause
describes remains the semantic reviewer's responsibility. No date is inferred
from search snippets, URLs, access time or the current day.
"""
import re
from datetime import datetime, timedelta, timezone

from core.research_evidence import normalized

WEEKDAYS = 'monday tuesday wednesday thursday friday saturday sunday'.split()
RELATIVE = re.compile(r'\b(today|yesterday|' + '|'.join(WEEKDAYS) + r')\b', re.I)


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T[\d:.+-]+Z?)?', value):
        return None
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date
    except ValueError:
        return None


def date_in_text(value, text):
    parsed = parse_date(value)
    if not parsed:
        return False
    if len(value) > 10:
        return value in text
    forms = [value, parsed.strftime('%B {day}, %Y').format(day=parsed.day),
             parsed.strftime('%b {day}, %Y').format(day=parsed.day),
             parsed.strftime('%b. {day}, %Y').format(day=parsed.day),
             parsed.strftime('{day} %B %Y').format(day=parsed.day),
             parsed.strftime('%B {day} %Y').format(day=parsed.day)]
    body = normalized(text)
    return any(re.search(r'(?<!\w)' + re.escape(normalized(form)) + r'(?!\w)', body) for form in forms)


def relative_day(quote, publication):
    """A single unambiguous relative reference, anchored in publisher timezone."""
    anchor = parse_date(publication)
    matches = list(RELATIVE.finditer(quote))
    if not anchor or len(matches) != 1:
        return None
    match = matches[0]
    prefix = quote[max(0, match.start()-12):match.start()].casefold()
    if re.search(r'\b(next|this coming|following|every|each)\s*$', prefix):
        return None
    word = match[0].casefold()
    if word in {'today', 'yesterday'}:
        return (anchor.date() - timedelta(days=word == 'yesterday')).isoformat()
    ago = (anchor.weekday() - WEEKDAYS.index(word)) % 7
    if ago == 0 and re.search(r'\blast\s*$', prefix):
        ago = 7
    return (anchor.date() - timedelta(days=ago)).isoformat()


def temporal_context(source):
    """Hints are quoted candidates, never assignments of dates to findings."""
    publication = source.get('publication_date')
    result = {'publication_date': publication,
              'publication_role': 'publisher publication metadata, not event evidence',
              'references': []}
    if not parse_date(publication):
        return result
    for paragraph in source.get('reason', '').splitlines():
        for quote in re.split(r'(?<=[.!?])\s+', paragraph):
            quote = quote.strip()
            if not 12 <= len(quote) <= 450 or not RELATIVE.search(quote):
                continue
            day = relative_day(quote, publication)
            if day:
                result['references'].append({'event_date_quote': quote, 'calendar_day': day,
                    'use': 'Only if this clause describes your finding; semantic review is still required.'})
            if len(result['references']) == 2:
                return result
    return result


def check_dates(finding, sources, requirements, now):
    """Return a qualified copy plus actionable issues; never silently assign an event."""
    source = sources[0]
    result = dict(finding)
    errors = []
    reported_value = finding.get('reported_at')
    reported = parse_date(reported_value)
    metadata = parse_date(source.get('publication_date'))
    observed = bool(reported and metadata and (reported == metadata if len(reported_value) > 10
                     else reported_value == source['publication_date'][:10]))
    if not metadata and reported:
        observed = any(re.search(r'\b(published|posted|publication date|reported on)\b', line, re.I)
                       and date_in_text(reported_value, line)
                       for line in source.get('reason', '').splitlines() if len(line) <= 600)
    hours = requirements.get('window_hours')
    cutoff = now - timedelta(hours=hours) if hours is not None else None
    publication_hours = requirements.get('publication_window_hours', hours)
    publication_cutoff = now - timedelta(hours=publication_hours) if publication_hours is not None else None
    occurrence_hours = requirements.get('event_window_hours')
    occurrence_cutoff = now - timedelta(hours=occurrence_hours) if occurrence_hours is not None else None
    # Relative dates use the original publisher offset even if the model emits
    # the same publication instant in UTC. Date-only values cannot add precision.
    publication_required = publication_hours is not None or bool(requirements.get('event_timing') and reported_value)
    anchor = source['publication_date'] if metadata and (observed or not publication_required) else reported_value if observed else None
    publication = parse_date(anchor)
    if publication_required:
        if not observed:
            errors.append({'code': 'publication_unobserved', 'field': 'reported_at',
                'fix': 'Use the cited page publication_date or an actual publication statement. Search/fetch dates do not qualify.'})
        elif publication_cutoff and not publication_cutoff <= publication <= now:
            errors.append({'code': 'publication_outside_window', 'field': 'reported_at',
                'fix': 'This observed publication date cannot establish the requested window. Find another recent source; do not change its date.'})
    if not requirements.get('event_timing'):
        return result, errors
    event_value = finding.get('event_at')
    timing = {'new event': 'new', 'older event': 'older', 'old event': 'older',
              'uncertain': 'unknown', 'planned event': 'planned'}.get(
        finding.get('event_timing'), finding.get('event_timing'))
    # Unknown is an explicit disclosure, never a way to retain an invented
    # date. Any asserted nonempty date still goes through quotation checks.
    unknown_value = event_value is None or isinstance(event_value, str) and event_value.casefold() in {'', 'unknown', 'not established'}
    if timing == 'unknown' and unknown_value and not requirements.get('event_date_required') and occurrence_cutoff is None:
        result.pop('event_at', None)
        result.pop('event_date_quote', None)
        result['event_timing'] = 'unknown'
        return result, errors
    event = parse_date(event_value)
    quote = finding.get('event_date_quote')
    quoted_sources = ([s for s in sources if normalized(quote) in normalized(s.get('reason', ''))]
                      if isinstance(quote, str) and 12 <= len(quote) <= 600 else [])
    quote_observed = bool(quoted_sources)
    if not event:
        errors.append({'code': 'event_date_missing', 'field': 'event_at',
            'fix': 'Provide a supported event date or seek another source. If this task permits an unknown '
                   'event date, explicitly set event_timing=unknown and omit event_at rather than inventing a date.'})
    if not quote_observed:
        errors.append({'code': 'event_quote_missing', 'field': 'event_date_quote',
            'fix': 'Include an exact clause from a cited read passage describing THIS event and its date. '
                   'For today/yesterday/a weekday, use the publisher calendar day and YYYY-MM-DD. '
                   'Do not copy publication timestamps into event_at. No supporting clause means another source is needed.'})
    if not event or not quote_observed:
        return result, errors
    # A supporting page's "yesterday" belongs to THAT page's publication,
    # never the primary article's date. Prefer the primary if it contains the
    # quote; conflicting supporting anchors cannot establish one event day.
    quote_anchors = ([anchor] if source in quoted_sources else
                     [s.get('publication_date') for s in quoted_sources])
    resolved = {relative_day(quote, value) for value in quote_anchors}
    relative = next(iter(resolved)) if len(resolved) == 1 and None not in resolved else None
    event_zone = parse_date(quote_anchors[0]) if relative else publication
    explicit = date_in_text(event_value, quote)
    day = relative or (event_value[:10] if date_in_text(event_value[:10], quote) else None)
    if not explicit and day != event_value[:10]:
        errors.append({'code': 'event_date_unobserved', 'field': 'event_at',
            'fix': 'The quoted event clause does not support event_at. '
                   'Resolve relative wording against the cited publication date; never against fetch/current time.'})
        return result, errors
    if not explicit:
        result['event_at'] = day  # Remove unsupported clock precision only.
        event = parse_date(day)
    result['event_timing'] = timing
    # For a date-only event, compare the whole calendar day in its anchor zone.
    # A day overlapping the cutoff cannot prove either side of an hourly window.
    if len(result['event_at']) == 10:
        event = event.replace(tzinfo=event_zone.tzinfo if event_zone else timezone.utc)
        end = event + timedelta(days=1)
        expected = 'new' if cutoff and event >= cutoff else 'older' if cutoff and end <= cutoff else None
        future = event.date() > (publication or now).astimezone(event.tzinfo).date()
    else:
        expected = 'new' if cutoff and event >= cutoff else 'older' if cutoff else None
        future = event > (publication or now)
    if timing == 'planned':
        if not re.search(r'\b(?:will|plans?|planned|scheduled|set to|due to)\b', quote, re.I):
            errors.append({'code': 'plan_unobserved', 'field': 'event_timing',
                'fix': 'A planned event needs an observed planning/future statement, not merely a future date.'})
        if publication and ((len(result['event_at']) == 10 and end <= publication) or
                            (len(result['event_at']) > 10 and event < publication)):
            errors.append({'code': 'plan_date_before_publication', 'field': 'event_at',
                'fix': 'The claimed plan date predates this publication; check the event identity and date.'})
    elif future or event > now:
        errors.append({'code': 'event_after_publication', 'field': 'event_at',
            'fix': 'An already-occurred event cannot be after publication/current time. '
                   'If the source describes a plan, say so in the finding and use event_timing=planned.'})
    if occurrence_cutoff is not None:
        if timing == 'planned' or event < occurrence_cutoff or event > now:
            errors.append({'code': 'event_outside_window', 'field': 'event_at',
                'fix': 'This task explicitly requires an event that occurred within the window; '
                       'an older, planned or cutoff-ambiguous event does not establish that.'})
    if cutoff and expected is None and timing in {'new', 'older', 'unknown'} and occurrence_cutoff is None:
        # The reporting window is already checked above. Preserve a supported
        # event day while disclosing that it cannot prove exact-hour recency.
        result['event_timing'] = 'unknown'
    elif timing not in {'new', 'older', 'unknown', 'planned'} or (cutoff and timing in {'new', 'older'} and timing != expected):
        errors.append({'code': 'event_classification', 'field': 'event_timing',
            'fix': (f'The supported event date requires event_timing={expected}; publication recency does not make an old event new.'
                    if expected else 'Use unknown for uncertain event recency; do not invent clock precision. '
                    'An explicit event-occurrence window still requires adequate timing evidence.')})
    return result, errors


def date_repair_context(findings, evidence, requirements, now):
    from core.research_evidence import identified_passages
    passages = identified_passages(evidence)
    repairs = []
    if requirements.get('window_hours') is None and not requirements.get('event_timing'):
        return repairs
    for index, finding in enumerate(findings[:8]):
        source = passages.get(finding.get('evidence_id'))
        if not source:
            continue
        sources = [source, *[passages[s['evidence_id']] for s in finding.get('supports', [])
                             if s.get('evidence_id') in passages]]
        _, errors = check_dates(finding, sources, requirements, now)
        if errors:
            repairs.append({'finding_index': index, 'evidence_id': finding['evidence_id'],
                'url': finding['url'], 'reported_at': finding.get('reported_at'),
                'event_at': finding.get('event_at'), 'issues': errors,
                'source_temporal_context': temporal_context(source)})
    return repairs
