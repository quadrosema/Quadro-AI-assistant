"""Keep research content and observed source URLs through final presentation.

This formats reference data; it does not certify that a snippet is current or
that a generated claim is entailed by its sources.
"""
import json
import re
from datetime import datetime
from urllib.parse import urlsplit
from core.reply_presentation import reference_parts, web_reference


def _web_url(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        return urlsplit(value).scheme in {'http', 'https'} and bool(urlsplit(value).netloc)
    except ValueError:
        return False


def observed_source_urls(value, arguments=None):
    """Extract links BEFORE evidence clipping can truncate a JSON envelope."""
    urls = []
    def add(url):
        if _web_url(url) and url not in urls:
            urls.append(url)
    add((arguments or {}).get('url'))
    try:
        payload = json.loads(value) if isinstance(value, str) else value
        if isinstance(payload, dict):
            add(payload.get('url'))
            entries = payload.get('results', payload.get('reason', ''))
            entries = json.loads(entries) if isinstance(entries, str) else entries
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        add(entry.get('url'))
    except (ValueError, TypeError):
        pass
    return urls[:6]


def research_evidence_report(result):
    """Preserve the specialist answer, with bounded, explicitly labeled evidence."""
    summary = result.get('summary', '').strip()
    errors = []
    for evidence in result.get('evidence', []):
        if evidence.get('status') != 'error':
            continue
        raw = evidence.get('result', '')
        try:
            payload = json.loads(raw)
            reason = payload.get('reason', 'Tool failed') if isinstance(payload, dict) else 'Tool failed'
        except (ValueError, TypeError):
            reason = raw if not raw.lstrip().startswith('{') else 'Unusable tool response'
        error = f"{evidence.get('tool', 'Research')}: {str(reason)[:300]}"
        if error not in errors:
            errors.append(error)
    if result.get('status') == 'failed' and errors:
        summary = 'Research could not be completed. ' + '; '.join(errors)
    # The shared runner retains raw evidence on a failed/expired graph. Render
    # that evidence below instead of exposing escaped JSON as the user answer.
    if summary.startswith('Incomplete task:') and 'Results collected before stopping:' in summary:
        summary = summary.split('Results collected before stopping:', 1)[0].strip()
    if result.get('status') == 'partial' and '\nUnresolved:' in summary:
        summary = summary.split('\nUnresolved:', 1)[0].strip()
    if result.get('status') == 'partial' and errors:
        summary += '\nUnresolved: ' + '; '.join(errors)
    parts = [summary]
    read_urls, search_urls, visited_urls, previews = [], [], [], []
    for evidence in result.get('evidence', []):
        if evidence.get('status') != 'success':
            continue
        kind = evidence.get('tool')
        urls = (read_urls if kind == 'get_page_text' else
                visited_urls if kind == 'navigate_to' else search_urls)
        if kind not in {'get_page_text', 'navigate_to', 'web_search'}:
            continue
        for url in evidence.get('source_urls', []):
            if _web_url(url) and url not in urls:
                urls.append(url)
        try:
            payload = json.loads(evidence.get('result', ''))
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        url = payload.get('url')
        if _web_url(url) and url not in urls:
            urls.append(url)
        if kind == 'get_page_text' and result.get('status') != 'succeeded':
            text = payload.get('reason', '')
            if isinstance(text, str) and text.strip():
                parts.append('Collected page excerpt (not a completed answer):\n' + text[:1000])
        if evidence.get('tool') != 'web_search':
            continue
        # SearXNG has structured results; retain older saved DDGS envelopes.
        try:
            entries = payload.get('results', payload.get('reason', ''))
            entries = json.loads(entries) if isinstance(entries, str) else entries
        except (ValueError, TypeError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries[:3]:
            if not isinstance(entry, dict) or not _web_url(entry.get('url')):
                continue
            if entry['url'] not in urls:
                urls.append(entry['url'])
            title = ' '.join(str(entry.get('title', '')).split())[:180]
            snippet = ' '.join(str(entry.get('snippet', '')).split())[:350]
            date = entry.get('published_date')
            date_label = f" [Search date: {date}; unverified]" if date else ''
            kind = entry.get('source_kind')
            kind_label = f" [{kind}; requires corroboration]" if kind in {'user_post', 'press_release'} else ''
            preview = f"{title}{date_label}{kind_label}: {snippet}\n{entry['url']}"
            if (title or snippet) and preview not in previews:
                previews.append(preview)
        if payload.get('degraded_coverage'):
            warning = 'Search coverage was reduced because one or more search engines failed.'
            if warning not in parts:
                parts.append(warning)
    if previews:
        # Once pages have been read, retain the agent's actual findings and the
        # read-page links. Unused search hits are not supporting citations.
        if not read_urls:
            parts.append('Search previews (snippets; publication dates not independently verified):\n' +
                         '\n\n'.join(previews[:3]))
    missing = [url for url in read_urls[:6] if url not in '\n'.join(parts)]
    if missing:
        parts.append('Pages read:\n' + '\n'.join(missing))
    if not read_urls and not previews:
        missing = [url for url in search_urls[:3] if url not in '\n'.join(parts)]
        if missing:
            parts.append('Search sources (page contents not verified):\n' + '\n'.join(missing))
    if not read_urls and visited_urls:
        parts.append('Pages opened (titles only; contents not read):\n' + '\n'.join(visited_urls[:3]))
    if not any([read_urls, search_urls, visited_urls]):
        parts.append('No source URL was retained in the tool evidence.')
    return '\n\n'.join(part for part in parts if part)


def detail_requested(text):
    return bool(re.search(r'\b(elaborate|detailed|thorough|comprehensive|in detail|more detail|step.by.step|explain fully)\b', text, re.I))


def research_sources(result):
    """Observed pages/previews only; never trust source claims in model prose."""
    reads, entries, direct, errors = [], [], [], []
    degraded = False
    for evidence in result.get('evidence', []):
        try:
            payload = json.loads(evidence.get('result', ''))
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if evidence.get('status') != 'success':
            reason = payload.get('reason', 'A source could not be checked')
            if isinstance(reason, str) and reason not in errors:
                errors.append(reason)
            continue
        urls = list(evidence.get('source_urls', []))
        for value in (payload.get('url'), evidence.get('arguments', {}).get('url')):
            if web_reference(value or '') and value not in urls:
                urls.append(value)
        urls = [u for u in urls if web_reference(u)]
        if evidence.get('tool') == 'get_page_text':
            reads.extend(u for u in urls if u not in reads)
        elif evidence.get('tool') == 'web_search':
            values = payload.get('results', payload.get('reason', []))
            if isinstance(values, str):
                try:
                    values = json.loads(values)
                except ValueError:
                    values = []
            if isinstance(values, list):
                for item in values:
                    if isinstance(item, dict) and web_reference(item.get('url', '')) and not any(e['url'] == item['url'] for e in entries):
                        entries.append(item)
            # Weather data has a direct response rather than a search preview.
            if payload.get('source_kind') == 'weather_data':
                direct.extend(urls)
            # Source metadata survives old evidence envelopes clipped by the ledger.
            for url in urls:
                if not any(e['url'] == url for e in entries):
                    entries.append({'url': url, 'title': 'Search result', 'snippet': ''})
            degraded |= bool(payload.get('degraded_coverage'))
    return reads, entries, direct, errors, degraded


def parsed_findings(summary):
    """Parse a bounded model answer; provenance is checked separately below."""
    start = summary.find('{')
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(summary[start:])
        if not isinstance(value, dict) or not isinstance(value.get('findings'), list):
            return None
        findings = []
        for item in value['findings'][:8]:
            if (isinstance(item, dict) and isinstance(item.get('text'), str)
                    and isinstance(item.get('url'), str) and item['text'].strip()):
                findings.append({'text': item['text'].strip()[:2500], 'url': item['url']})
        return findings
    except (ValueError, TypeError):
        return None


def _brief(text, maximum=35):
    """Keep complete sentences. Don't cut off a qualification mid-sentence."""
    text = ' '.join(text.split())
    if len(text.split()) <= maximum:
        return text
    sentences = re.split(r'(?<=[.!?。])\s+', text)
    kept = []
    for sentence in sentences:
        if len(' '.join([*kept, sentence]).split()) > maximum:
            break
        kept.append(sentence)
    # A longer first sentence can carry an essential exception. The research
    # repair enforces the overall word budget; display must not erase a fact.
    return ' '.join(kept) if kept else sentences[0]


def _display_date(value):
    try:
        day = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return f'{day:%b} {day.day}, {day.year}'
    except (ValueError, TypeError, AttributeError):
        return str(value)[:40]


def finding_text(text):
    """Hide internal citation syntax without changing the reviewed wording."""
    text = re.sub(r'\(\s*passage_\d+(?:\s*,\s*passage_\d+)*\s*\)', '', text)
    text = re.sub(r'\bpassage_\d+\b', '', text)
    visible, _ = reference_parts(text)
    return ' '.join(visible.split())


def research_report(result):
    """Short user reply with reference links; evidence stays out of TTS/chat.

    Source reads are not independent fact checking. Model findings must cite an
    observed source. Unread-source claims are replaced by observed preview titles.
    """
    reads, entries, direct, errors, degraded = research_sources(result)
    summary = result.get('summary', '').strip()
    detailed = result.get('detail_requested', False)
    requirements = (result.get('research') or {}).get('requirements', {})
    limit = requirements.get('max_items', 8 if detailed or result.get('evidence_checked') else 2)
    limit = max(1, min(8, limit)) if type(limit) is int else 2
    findings = parsed_findings(summary)
    if result.get('evidence_checked'):
        from core.research_evidence import json_object, grounded_findings
        # New research requires passage grounding and a completed review.
        # Old saved replies retain their compatibility rendering above.
        findings, _ = grounded_findings(json_object(summary), result.get('evidence', []))
        if not result.get('research', {}).get('audit_completed'):
            findings = []
    if result.get('recovered_tool_errors'):
        errors = []  # Full attempt history remains available in the evidence archive.
    known = set(reads + direct + [e['url'] for e in entries])
    checked = set(reads + direct)
    parts, used, preview_only, weak = [], [], False, False
    if findings is not None:
        for finding in findings:
            url = finding['url']
            if url not in checked:
                continue
            text = finding_text(finding['text'])
            text = text if detailed or result.get('evidence_checked') else _brief(text)
            if not text:
                continue
            if finding.get('reported_at') and (requirements.get('window_hours') is not None or requirements.get('event_timing')):
                timing = f"Reported {_display_date(finding['reported_at'])}"
                if finding.get('event_at'):
                    label = finding.get('event_timing', 'event')
                    if label == 'unknown':
                        timing += f"; event {_display_date(finding['event_at'])}, recency uncertain"
                    else:
                        timing += f"; {label} event {_display_date(finding['event_at'])}"
                elif requirements.get('event_timing'):
                    timing += '; event date not established'
                text += ' (' + timing + ')'
            citations = [url, *[s['url'] for s in finding.get('supports', [])]]
            links = []
            for reference in citations:
                if reference in checked and reference not in used:
                    links.append(f'[Here]({reference})')
                    used.append(reference)
            parts.append(text + (' ' + ' '.join(links) if links else ''))
            weak |= any(e['url'] == url and e.get('source_kind') in {'user_post', 'press_release'} for e in entries)
            if len(parts) == limit:
                break
    elif not result.get('structured_answer') and checked:
        # Compatibility for old saved plaintext results and external callers.
        text = summary.split('\nUnresolved:', 1)[0]
        if 'Results collected before stopping:' in text:
            text = ''
        text, cited = reference_parts(text)
        text = text if detailed else _brief(text)
        if text and not text.lstrip().startswith('{') and not any(u not in known for u in cited):
            parts.append(text)
            used.extend(reads[:limit] or direct[:limit])
            parts[-1] += ' ' + ' '.join(f'[Here]({u})' for u in used)
    if not parts:
        # Don't recycle unverified model claims, including a malformed final JSON.
        preview_only = bool(entries)
        if result.get('evidence_checked') and (reads or entries):
            preview_only = not reads
            used = reads[:2] or [e['url'] for e in entries[:2]]
            parts.append(('I read sources, but could not verify findings that meet your request. ' if reads else '') +
                         ' '.join(f'[Here]({url})' for url in used))
        else:
            for entry in entries[:8 if detailed else 2]:
                text = str(entry.get('title') or 'Search result')
                text = text if detailed else _brief(text)
                if text:
                    parts.append(f'{text} [Here]({entry["url"]})')
                    used.append(entry['url'])
        if not parts and reads:
            parts = ['I read a source, but could not produce a reliable short summary. ' +
                     ' '.join(f'[Here]({u})' for u in reads[:limit])]
            used = reads[:limit]
    if preview_only:
        parts.insert(0, 'Unverified search previews; findings and dates are not confirmed.')
    elif used and not direct and (weak or not result.get('evidence_checked')):
        parts.insert(0, 'Source pages read; claims not independently confirmed.' if not weak else
                     'Uncorroborated claims from user-posted material or a press release.')
    if not parts:
        reason = errors[0] if errors else 'No usable sources were found.'
        parts = ['Research could not be completed. ' + str(reason)[:200]]
    elif errors:
        if all('HTTP 4' in e or 'blocked' in e.casefold() for e in errors):
            parts.append('Some source pages blocked access.')
        else:
            parts.append('Some source checks failed.')
    if 'Agent timed out' in summary or result.get('error') == 'Agent timed out':
        parts.append('The research deadline expired.')
    if degraded:
        parts.append('Search coverage was reduced.')
    missing = result.get('research', {}).get('missing_questions', [])
    if missing and parts:
        if any(q.get('id') == 'item_count' for q in missing):
            found = len(findings or [])
            parts.append(f"I could verify only {found} of {requirements.get('min_items')} requested items.")
        else:
            parts.append('Still missing: ' + '; '.join(q['question'][:120] for q in missing[:2]))
    return '\n\n'.join(parts).strip()


def completed_research_reply(results):
    """Avoid a second model compression dropping a compound request's findings."""
    research = [research_report(r) for r in results if r.get('agent') == 'research_agent']
    # Legacy/mixed plans can still have multiple research results. Repeat a
    # confidence notice only once; never remove distinct findings or gaps.
    notices = {'Source pages read; claims not independently confirmed.',
               'Uncorroborated claims from user-posted material or a press release.',
               'Unverified search previews; findings and dates are not confirmed.'}
    seen = set()
    cleaned = []
    for report in research:
        paragraphs = []
        for paragraph in report.split('\n\n'):
            if paragraph in notices:
                if paragraph in seen:
                    continue
                seen.add(paragraph)
            paragraphs.append(paragraph)
        cleaned.append('\n\n'.join(paragraphs))
    actions = [r.get('summary', '') for r in results if r.get('agent') != 'research_agent']
    return '\n\n'.join(part for part in [*cleaned, *actions] if part.strip())
