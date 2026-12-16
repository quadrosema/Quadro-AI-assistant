"""Invocation-local rejected-finding signatures, tied to cited evidence content.

No semantic equivalence claim: changed wording is still reviewed normally.
Refreshing an ID or reading an unrelated page does not make a rejected answer new.
"""
import hashlib
import json
from datetime import timezone

from core.research_evidence import identified_passages, normalized
from core.research_dates import parse_date


def finding_key(item, evidence):
    if not isinstance(item, dict):
        return None
    passages = identified_passages(evidence)
    def reference(value):
        source = passages.get(value.get('evidence_id')) if isinstance(value.get('evidence_id'), str) else None
        if value.get('evidence_id') is None:
            source = next((s for s in reversed(list(passages.values())) if s['url'] == value.get('url')), None)
        if not source:
            return {'url': value.get('url'), 'missing_id': value.get('evidence_id')}
        return {'url': source['url'], 'text': normalized(source['reason']),
                'publication_date': source.get('publication_date')}
    supports = item.get('supports', [])
    supports = supports if isinstance(supports, list) else []
    fields = {k: item.get(k) for k in ('url', 'reported_at', 'event_at', 'event_timing')}
    fields['event_timing'] = {'new event': 'new', 'older event': 'older', 'old event': 'older',
                              'uncertain': 'unknown', 'planned event': 'planned'}.get(
                                  fields['event_timing'], fields['event_timing']) if isinstance(fields['event_timing'], str) else fields['event_timing']
    for name in ('reported_at', 'event_at'):
        value = fields[name]
        date = parse_date(value)
        if date and len(value) > 10:
            fields[name] = date.astimezone(timezone.utc).isoformat()
    if fields['event_timing'] == 'unknown' and isinstance(fields['event_at'], str) and fields['event_at'].casefold() in {'', 'unknown', 'not established'}:
        fields['event_at'] = None
    fields.update(text=normalized(item.get('text', '')) if isinstance(item.get('text'), str) else '',
                  quote=normalized(item.get('quote', '')) if isinstance(item.get('quote'), str) else '',
                  event_date_quote=normalized(item.get('event_date_quote', '')) if isinstance(item.get('event_date_quote'), str) else '',
                  source=reference(item), supports=[reference(s) for s in supports[:4] if isinstance(s, dict)])
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def remember_rejections(items, accepted, evidence, previous, *, mechanical_failure, audit_completed, admissible=()):
    saved = dict(previous)
    accepted_keys = {(normalized(f['text']), f['url']) for f in accepted}
    admissible_keys = {(normalized(f['text']), f['url']) for f in admissible}
    if not mechanical_failure and not audit_completed:
        return saved  # An unavailable review is not a finding rejection.
    for item in items[:8]:
        if not isinstance(item, dict):
            continue
        text = item.get('text', '')
        key_fields = (normalized(text) if isinstance(text, str) else '', str(item.get('url')))
        if key_fields in accepted_keys or not audit_completed and key_fields in admissible_keys:
            continue
        key = finding_key(item, evidence)
        if key:
            saved[key] = {'text': str(text)[:300], 'url': item.get('url'),
                          'reported_at': item.get('reported_at'), 'event_at': item.get('event_at')}
    return saved


def remove_repeated_rejections(items, evidence, rejected):
    fresh, repeated = [], []
    for item in items:
        if finding_key(item, evidence) in rejected:
            repeated.append(item)
        else:
            fresh.append(item)
    return fresh, repeated
