"""Mechanical provenance checks; source presence alone does not prove a claim.

The separate model reviewer checks the meaning of the proposed paraphrase.
Neither step establishes that a publisher's underlying assertion is true.
"""
import json
import re
from urllib.parse import urlsplit


def json_object(text):
    if not isinstance(text, str):
        return {}
    start = text.find('{')
    if start < 0:
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def normalized(text):
    # Markdown styling is not part of the publisher's wording. Keep every
    # word/number and ordinary operators; don't permit fuzzy quote matching.
    text = text.replace('`', '').replace('\\_', '_')
    text = re.sub(r'(?<![\w*])\*\*(\S(?:.*?\S)?)\*\*(?![\w*])', r'\1', text)
    text = re.sub(r'(?<!\w)\*([A-Za-z_][\w _\\]*)\*(?!\w)', r'\1', text)
    return ' '.join(text.split()).casefold()


def source_passages(evidence):
    """Only complete, successful page/data envelopes contain admissible passages."""
    passages = {}
    for entry in evidence:
        if entry.get('status') != 'success':
            continue
        payload = json_object(entry.get('result', ''))
        if entry.get('tool') != 'get_page_text' and not (
                entry.get('tool') == 'web_search' and payload.get('source_kind') == 'weather_data'):
            continue
        url, text = payload.get('url'), payload.get('reason')
        if not isinstance(url, str) or not isinstance(text, str) or not text.strip():
            continue
        try:
            valid_url = urlsplit(url).scheme in {'http', 'https'} and bool(urlsplit(url).hostname)
        except ValueError:
            valid_url = False
        if valid_url:
            passages.setdefault(url, []).append(text)
    return passages


def identified_passages(evidence):
    """Resolve runtime-issued passage IDs only from successful read envelopes."""
    passages = {}
    for entry in evidence:
        if entry.get('status') != 'success':
            continue
        payload = json_object(entry.get('result', ''))
        if entry.get('tool') != 'get_page_text' and not (
                entry.get('tool') == 'web_search' and payload.get('source_kind') == 'weather_data'):
            continue
        identity = payload.get('evidence_id')
        url, text = payload.get('url'), payload.get('reason')
        if (isinstance(identity, str) and isinstance(url, str)
                and url in source_passages([entry]) and text):
            passages[identity] = payload
    return passages


def grounded_findings(value, evidence, limit=8):
    """Resolve a read passage, or validate a legacy quote, never search previews."""
    candidates = value.get('findings', [])
    if not isinstance(candidates, list):
        return [], ['Final answer has no findings list']
    passages = source_passages(evidence)
    identified = identified_passages(evidence)
    findings, rejected, seen = [], [], set()
    for index, item in enumerate(candidates[:limit]):
        if not isinstance(item, dict):
            rejected.append('Invalid finding')
            continue
        text, url, quote = (item.get(key) for key in ('text', 'url', 'quote'))
        identity = item.get('evidence_id')
        if identity is not None:
            source = identified.get(identity) if isinstance(identity, str) else None
            if (not isinstance(text, str) or not text.strip() or len(text) > 2500
                    or not source or url != source.get('url')):
                if source and isinstance(url, str) and url != source.get('url'):
                    rejected.append(f'Finding {index}: {identity} belongs to URL {source["url"]}, '
                                    f'not {url}. Set url to that exact final source URL; a requested '
                                    'redirect alias is not the citation URL. Do not invent a new passage ID.')
                else:
                    rejected.append(f'Finding {index}: invalid passage ID, source URL, or finding text')
                continue
            key = (normalized(text), url)
            if key not in seen:
                supports = item.get('supports', [])
                if not isinstance(supports, list) or len(supports) > 4 or any(
                        not isinstance(s, dict) or not isinstance(s.get('evidence_id'), str)
                        or s['evidence_id'] not in identified
                        or s.get('url') != identified[s['evidence_id']]['url'] for s in supports):
                    rejected.append(f'Finding {index}: invalid supporting passage')
                    continue
                seen.add(key)
                finding = {'text': text.strip(), 'url': url, 'evidence_id': identity}
                if supports:
                    finding['supports'] = [{'evidence_id': s['evidence_id'], 'url': s['url']} for s in supports]
                for field in ('reported_at', 'event_at', 'event_timing'):
                    if isinstance(item.get(field), str) and len(item[field]) <= 40:
                        finding[field] = item[field]
                if isinstance(item.get('event_date_quote'), str) and len(item['event_date_quote']) <= 600:
                    finding['event_date_quote'] = item['event_date_quote']
                findings.append(finding)
            continue
        if not all(isinstance(v, str) and v.strip() for v in (text, url, quote)):
            rejected.append('A finding lacks its source passage')
            continue
        quote = quote.strip()
        if len(text) > 2500 or not 12 <= len(quote) <= 600:
            rejected.append('A finding or supporting passage exceeds its size limits')
            continue
        if not any(normalized(quote) in normalized(p) for p in passages.get(url, [])):
            rejected.append(f'Finding {index}: supporting quote not observed at {url}: {quote}')
            continue
        key = (normalized(text), url)
        if key not in seen:
            seen.add(key)
            findings.append({'text': text.strip(), 'url': url, 'quote': quote})
    if len(candidates) > limit:
        rejected.append('Too many findings')
    return findings, rejected


def parse_questions(value, task, maximum=5):
    candidates = value.get('questions', [])
    questions = []
    if isinstance(candidates, list):
        for item in candidates[:maximum]:
            if isinstance(item, str) and item.strip():
                question = item.strip()[:500]
                if question not in questions:
                    questions.append(question)
    return [{'id': f'q{i+1}', 'question': question} for i, question in enumerate(questions or [task[:1000]])]


def reviewed_findings(review, candidates, questions):
    """Malformed or missing review fields fail closed; no invented source IDs."""
    keep = review.get('supported_indexes', [])
    if not isinstance(keep, list):
        keep = []
    indexes = {i for i in keep if type(i) is int and 0 <= i < len(candidates)}
    rejections = review.get('rejections', [])
    if isinstance(rejections, list):
        # A contradictory keep/reject decision is not a reliable approval.
        indexes -= {r['index'] for r in rejections if isinstance(r, dict)
                    and type(r.get('index')) is int}
    accepted = [f for i, f in enumerate(candidates) if i in indexes]
    coverage = review.get('coverage', [])
    answered = set()
    if isinstance(coverage, list):
        for item in coverage:
            if not isinstance(item, dict):
                continue
            refs = item.get('finding_indexes')
            if (isinstance(item.get('question_id'), str) and isinstance(refs, list) and refs
                    and all(type(i) is int and i in indexes for i in refs)):
                answered.add(item.get('question_id'))
    missing = [q for q in questions if q['id'] not in answered]
    return accepted, [q['id'] for q in questions if q['id'] in answered], missing
