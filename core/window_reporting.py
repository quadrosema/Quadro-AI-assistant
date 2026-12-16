"""Compact, complete inspection evidence and factual editor-read summaries."""
import json
import re

_TEXT_REQUEST = re.compile(r'\b(?:editor|document)\s+text\b|\bread\b.{0,100}\btext\b', re.I | re.S)
_NO_TEXT_REQUEST = re.compile(
    r"\b(?:do\s+not|don't|never)\s+(?:read|collect|extract|include|return|show)\b[^.!?\n]{0,80}\b(?:text|content)\b"
    r'|\bwithout\s+(?:reading|collecting|extracting)\b[^.!?\n]{0,80}\b(?:text|content)\b'
    r'|\b(?:metadata|controls?)[ -]only\b', re.I)
_NAMED_CONTROLS = {'Button', 'MenuItem', 'CheckBox', 'ComboBox', 'List', 'TabItem'}
_EDITOR_CHANGE = re.compile(r'\b(?:replace|update|overwrite|set|write|append|insert|edit|change)\b[^.!?\n]{0,160}\b(?:editor|notepad|document|text)\b', re.I)
_EDIT_VETO = re.compile(r"\b(?:do not|don't|never)\s+(?:click\s+or\s+)?(?:edit|change|modify|write|replace)\b|\bread[ -]only\b", re.I)


def editor_change_requested(goal):
    return bool(_EDITOR_CHANGE.search(goal)) and not _EDIT_VETO.search(goal)


def editor_text_forbidden(goal):
    return bool(_NO_TEXT_REQUEST.search(goal))


def editor_text_requested(goal):
    return bool(_TEXT_REQUEST.search(goal)) and not editor_text_forbidden(goal)


def _readings(payload):
    values = payload.get('text_readings')
    if values is None:
        values = [control for control in payload.get('controls', []) if 'text' in control]
    return [dict(value) for value in values if value.get('text_scope_verified') is True and isinstance(value.get('text'), str)]


def compact_inspection_evidence(value):
    """Keep valid JSON and diagnostics instead of slicing a large control tree mid-JSON."""
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return value
    if not isinstance(data, dict) or data.get('status') != 'success':
        return value
    keep = ('status', 'action', 'window_id', 'title', 'control_count', 'truncated', 'depth_limited',
            'provider_errors', 'redacted_controls', 'read_only', 'focus_unchanged')
    result = {key: data[key] for key in keep if key in data}
    result['editors'] = data.get('editors', [])[:8]
    result['editors_is_partial'] = len(data.get('editors', [])) > 8
    result['editor_omissions'] = data.get('editor_omissions', [])[:6]
    readings = _readings(data)
    budget = 2600
    result['text_readings'] = []
    for reading in readings:
        if budget <= 0:
            break
        text = reading['text'][:budget]
        result['text_readings'].append({key: reading.get(key) for key in ('id', 'control_type', 'text_scope_verified')}
            | {'text': text, 'text_truncated': reading.get('text_truncated', False) or len(text) < len(reading['text'])})
        budget -= len(text)
    result['text_omissions'] = data.get('text_omissions', [])[:6]
    controls = data.get('controls', [])
    named = [c for c in controls if c.get('control_type') in _NAMED_CONTROLS and c.get('name')]
    result['controls_excerpt'] = [{key: c.get(key) for key in ('id', 'control_type', 'name', 'protection')}
                                  for c in named[:12]]
    result['controls_excerpt_is_partial'] = len(named) > len(result['controls_excerpt'])
    encoded = json.dumps(result, ensure_ascii=False)
    while len(encoded) > 5800 and result['editors']:
        result['editors'].pop()
        result['editors_is_partial'] = True
        encoded = json.dumps(result, ensure_ascii=False)
    while len(encoded) > 5800 and result['controls_excerpt']:
        result['controls_excerpt'].pop()
        result['controls_excerpt_is_partial'] = True
        encoded = json.dumps(result, ensure_ascii=False)
    while len(encoded) > 5800 and result['text_omissions']:
        result['text_omissions'].pop()
        encoded = json.dumps(result, ensure_ascii=False)
    while len(encoded) > 5800 and result['text_readings']:
        largest = max(result['text_readings'], key=lambda reading: len(reading['text']))
        if not largest['text']:
            result['text_readings'].remove(largest)
        else:
            largest['text'] = largest['text'][:len(largest['text']) // 2]
            largest['text_truncated'] = True
        encoded = json.dumps(result, ensure_ascii=False)
    return encoded


def summarize_editor_inspection(record, goal):
    """For explicit editor reads, report tool facts; never invent a protection reason."""
    evidence = record.get('evidence', [])
    if (record.get('window_edit_checked') or not editor_text_requested(goal) or not evidence or
            any(e.get('tool') not in {'list_windows', 'inspect_window'} or e.get('status') != 'success' for e in evidence)):
        return
    inspections = []
    for entry in evidence:
        if entry.get('tool') != 'inspect_window':
            continue
        try:
            data = json.loads(entry['result'])
        except (ValueError, TypeError):
            continue
        inspections.append(data)
    if not inspections:
        record.update(status='partial', summary='The window was found, but no editor text was inspected.', inspection_checked=True)
        record.setdefault('remaining_work', []).append('Editor text was not read.')
        return
    data = inspections[-1]
    readings = _readings(data)
    parts = []
    if readings:
        seen = set()
        for reading in readings:
            text = reading['text']
            if text in seen:
                continue
            seen.add(text)
            clipped = len(text) > 600 or reading.get('text_truncated', False)
            parts.append(('Editor excerpt: ' if clipped else 'Editor text: ') + ('"' + text[:600] + '".' if text else '(empty).'))
    else:
        reasons = list(dict.fromkeys(item.get('text_omitted_reason', '') for item in data.get('text_omissions', []) if item.get('text_omitted_reason')))
        parts.append('Editor text was not read. ' + ('; '.join(reasons[:3]) if reasons else
                     'The scan did not expose a readable editor. Increase the inspection limits if the tree was incomplete.'))
        record['status'] = 'partial'
        record.setdefault('remaining_work', []).append('Editor text was not read.')
    if re.search(r'\bcontrols?\b', goal, re.I):
        match = re.search(r'\b(\d{1,2})\s+controls?\b', goal, re.I)
        count = min(10, max(1, int(match[1]))) if match else 3
        names = list(dict.fromkeys(c.get('name', '') for c in data.get('controls_excerpt', []) if c.get('name')))
        if names:
            parts.append('Observed controls: ' + ', '.join('"' + name + '"' for name in names[:count]) + '.')
    if data.get('truncated') or data.get('depth_limited'):
        parts.append('Other parts of the control tree were only partially inspected.')
    record['summary'] = '\n'.join(parts)
    record['inspection_checked'] = True


def summarize_editor_edit(record, goal):
    """Never equate discovery, a requested write or a timeout with a verified edit."""
    edits = [e for e in record.get('evidence', []) if e.get('tool') == 'replace_editor_text']
    if not edits:
        if editor_change_requested(goal) and any(e.get('tool') == 'inspect_window' for e in record.get('evidence', [])):
            reasons = []
            for evidence in record['evidence']:
                if evidence.get('tool') == 'inspect_window':
                    try:
                        reasons += [item['reason'] for item in json.loads(evidence['result']).get('editor_omissions', [])]
                    except (ValueError, TypeError, KeyError):
                        pass
            record.update(status='partial', window_edit_checked=True,
                          summary='The window was inspected, but its editor text was not replaced.' +
                          ('\n' + '; '.join(dict.fromkeys(reasons)) if reasons else ''))
            record.setdefault('remaining_work', []).append('Requested editor replacement was not performed.')
        return
    parts = []
    for evidence in edits:
        try:
            data = json.loads(evidence['result'])
        except (ValueError, TypeError):
            data = {'outcome_unknown': True}
        if data.get('status') == 'success' and data.get('verified') is True and data.get('focus_unchanged') is True:
            text = data.get('verified_text', '')
            if data.get('attempted') is False:
                summary = 'The editor already contained the requested text; no change was needed. Foreground stayed unchanged.'
            elif data.get('attempted') is True:
                summary = 'Editor text replaced and read back successfully; foreground stayed unchanged.'
            else:
                summary = 'Requested editor text verified; foreground stayed unchanged.'
            parts.append(summary +
                         ('\nVerified text: "' + text[:600] + '"' + (' (excerpt).' if len(text) > 600 else '.') if text else '\nThe editor is empty.'))
        elif data.get('text_verified') is True and data.get('focus_unchanged') is False:
            record['status'] = 'partial'
            target = 'Notepad came to the foreground' if data.get('foreground_is_target') else 'the foreground changed'
            parts.append('Editor text was verified, but ' + target + '. The background-mode requirement failed; the edit will not be repeated automatically.')
        elif data.get('outcome_unknown'):
            record['status'] = 'partial'
            parts.append('The editor change could not be verified and may already have happened. Inspect again before deciding what to do; it will not be retried automatically.')
        else:
            record['status'] = 'blocked' if data.get('status') == 'blocked' else 'partial'
            parts.append('Editor text was not replaced. ' + data.get('reason', 'No verified edit result was returned.'))
    record['summary'] = '\n'.join(parts)
    record['window_edit_checked'] = True
