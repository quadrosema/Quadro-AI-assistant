"""Plain-text forwarding drafts, reviewed source fingerprints and local edits."""
import asyncio
import json
import re

from core.agent_contracts import within_budget
from core.gmail_downloads import manifest
from core.gmail_reading import clean, ordinal, reply_selection, request_text


def instruction_head(goal):
    goal = request_text(goal)
    return re.split(r'\b(?:with\s+(?:a\s+)?note|saying|note\s*:)', goal, maxsplit=1, flags=re.I)[0]


def requested(goal):
    if not isinstance(goal, str): return False
    head = re.split(r'\bto\b', instruction_head(goal), maxsplit=1, flags=re.I)[0]
    head = re.sub(r'https?://\S+|[A-Za-z]:[\\/][^\r\n]*', ' ', head)
    if re.search(r'\b(?:whatsapp|telegram|slack|discord|browser|file|spotify)\b', head, re.I): return False
    return bool(re.match(r'^\s*(?:please\s+)?(?:(?:draft|prepare|compose|write)\s+'
        r'(?:(?:a|an|the|local|gmail|email)\s+)*)?forward(?:ing)?\b', head, re.I))


def note_edit(goal):
    return bool(isinstance(goal, str) and re.match(r'^\s*(?:please\s+)?(?:add|change|set|replace|remove|clear)\s+'
        r'(?:(?:a|the|my|forward|forwarding)\s+)*note\b', goal, re.I))


def fields_from(goal, *, starting=False):
    goal = request_text(goal)
    fields = {}
    note = re.search(r'\bwith\s+(?:a\s+)?note\s*:?\s*(.*)$|\bsaying\s+(?:exactly\s*:?[ \t]*)?(.+)$', goal, re.I | re.S)
    if note: fields['note'] = (note[1] if note[1] is not None else note[2]).strip()
    head = instruction_head(goal)
    match = re.match(r'^\s*(?:please\s+)?(?:change|set|update)\s+(?:(?:the|my|forward|forwarding)\s+)?'
        r'(recipient|address|subject)\s+to\s*:\s*(.+)$', goal, re.I | re.S)
    if match: fields['subject' if match[1].lower() == 'subject' else 'to'] = match[2].strip()
    elif starting or re.match(r'^\s*(?:to|recipient)\s*:', goal, re.I):
        target = re.search(r'\b(?:to|recipient)\s*:?\s+(.+?)\s*$', head, re.I)
        if target: fields['to'] = target[1].strip()
    note_change = re.match(r'^\s*(?:please\s+)?(?:add|change|set|replace)\s+(?:(?:a|the|my|forward|forwarding)\s+)*note'
        r'(?:\s+(?:to|with))?\s*:\s*(.*)$', goal, re.I | re.S)
    if note_change: fields['note'] = note_change[1].strip()
    if re.fullmatch(r'\s*(?:please\s+)?(?:remove|clear)\s+(?:(?:the|my|forward|forwarding)\s+)*note[.!]?\s*', goal, re.I):
        fields['note'] = ''
    return fields


def source_choice(goal):
    head = re.split(r'\bto\b', instruction_head(goal), maxsplit=1, flags=re.I)[0]
    phrase = reply_selection(head)
    if phrase: return ordinal(phrase)
    return ordinal(goal) if re.fullmatch(r'\s*(?:(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)'
        r'(?:\s+(?:one|email|message))?|(?:number\s+)?\d{1,2})[.!?]?\s*', goal, re.I) else None


def pending_followup(goal, pending):
    if fields_from(goal) or note_edit(goal): return True
    if pending.get('waiting_for') == 'source': return source_choice(goal) is not None
    if pending.get('waiting_for') == 'recipient':
        # Names are accepted only as a failed clarification, never looked up.
        return bool(re.fullmatch(r'\s*[^\s<>@,;]+@[^\s<>@,;]+\s*', goal))
    return False


def ask(pending, problem=''):
    from core.gmail_drafts import outcome
    if not pending.get('source'):
        pending['waiting_for'] = 'source'
        question = 'Which Gmail email should I forward? Search in this chat, then choose its displayed number.'
    elif not pending['fields'].get('to'):
        pending['waiting_for'] = 'recipient'
        question = 'What single email address should this forwarding draft go to?'
    else:
        pending['waiting_for'] = 'fields'
        question = 'Use “Change the recipient to: address@example.com” or “Change the note to: ...”.'
    return outcome((problem + ' ' if problem else '') + question, code='forward_' + pending['waiting_for'])


def blocked_send():
    return {'operation': 'gmail_draft', 'status': 'success', 'verified': True,
        'local_only': True, 'draft_only': True, 'code': 'forward_sending_disabled',
        'display': 'Forward sending is not enabled for this runtime. The draft stays inside Jarvis; nothing was sent.'}


def original_text(source):
    message = source['message']
    return ('---------- Forwarded message ----------\n'
        f'From: {message["sender"]}\nTo: {message.get("to") or "(unavailable)"}\n'
        f'Date: {message.get("date_header") or "(unavailable)"}\nSubject: {message["subject"]}\n\n'
        + (message['text'] or '[No readable inline text was available.]'))


def body(source, note):
    return (note + '\n\n' if note else '') + original_text(source)


def preview(draft):
    source, note = draft['forward_source'], draft['note']
    message = source['message']
    warnings = []
    if message.get('shortened'): warnings.append('Source email text is incomplete; only the retrieved excerpt is preserved.')
    if source['attachments_partial']: warnings.append('The original attachment list is partial because inspection limits were reached.')
    complete = not message.get('shortened') and bool(message.get('text', '').strip()) and not source['attachments_partial']
    complete = complete and all(item.get('sha256') for item in source['attachments'])
    lines = ['Local Gmail forward draft — not saved to Gmail or sent.',
        f'From: {draft["account"]["email"]}', f'To: {draft["to"]}', f'Subject: {draft["subject"]}']
    if warnings: lines.extend(warnings)
    lines.extend(['', 'Your note:', note or '(no added note)'])
    original = original_text(source)
    lines.extend(['', 'Original message (plain text):', original])
    lines.extend(['', 'Original attachments (not uploaded; files not opened):'])
    if not source['attachments']: lines.append('(none found in inspected parts)')
    for number, item in enumerate(source['attachments'], 1):
        name = clean(item['name'], 180).replace('\n', ' ').replace('\t', ' ')
        lines.append(f'{number}. {name} · {item["type"]} · {item["size"]} bytes')
    lines.append('\nReview the complete draft, then say “Send it” in a separate message.' if complete else
        '\nSending blocked: the original source or attachment checks are incomplete. Prepare a complete source again.')
    result = {'operation': 'gmail_draft', 'status': 'success', 'verified': True, 'local_only': True,
        'draft_only': True, 'code': 'forward_ready', 'preview_id': draft['preview_id'],
        'review_complete': bool(complete), 'display': '\n'.join(lines)}
    if len(json.dumps(result, ensure_ascii=False)) > 5500:
        result['review_complete'] = False
        result['display'] = 'Sending blocked: the complete forwarding preview exceeds the display limit.\n' + result['display']
    if not result['review_complete']: result['code'] = 'forward_incomplete'
    while len(json.dumps(result, ensure_ascii=False)) > 5500:
        result['display'] = result['display'][:len(result['display']) * 3 // 4] + '\n[Preview shortened; sending is blocked.]'
    return result


def fetch_source(reads, owner, selection):
    with reads.opener() as api:
        if api.record['account']['sub'] != selection['sub']: raise ValueError('account_changed')
        message = api.read(selection['id'])
        files, partial = manifest(api, selection['id'])
        account = {key: api.record['account'][key] for key in ('sub', 'email', 'email_verified')}
        from core.gmail_forward_sending import fingerprint_files
        if not partial and not message.get('shortened') and message.get('text', '').strip():
            files, frozen = fingerprint_files(api, selection['id'], files)
            del frozen
    if reads.attachment_selection(owner) != selection: raise ValueError('selection_changed')
    # Retrieval references are unnecessary for a metadata-only forwarding draft.
    files = [{key: item[key] for key in ('name', 'type', 'size', 'part_id', 'position', 'sha256') if key in item} for item in files]
    return {'message': message, 'attachments': files, 'attachments_partial': partial, 'account': account,
        'selection': dict(selection)}


async def prepare(entry, goal, reads, owner, *, starting=False):
    from core.gmail_drafts import address, valid_text, MAX_BODY, MAX_SUBJECT, outcome, revised
    if entry.get('draft'): entry['draft'].update(reviewed_request='', reviewed_signature='')
    pending = {'waiting': 'forward_fields', 'fields': {'note': ''}, 'source': None} if starting else entry['pending']
    entry['pending'] = pending
    try:
        updates = fields_from(goal, starting=starting)
        if not updates and not starting and pending.get('waiting_for') == 'recipient': updates['to'] = goal.strip()
        pending['fields'].update(updates)
        fields = pending['fields']
        number = source_choice(goal) if starting or not updates else None
        if starting or number is not None:
            pending['source'] = reads.attachment_selection(owner, f'email {number}' if number is not None else '', select=True)
        if re.search(r'\b(?:cc|bcc)\s*:|\b(?:with|add|include)\s+(?:a\s+)?(?:cc|bcc)\b', instruction_head(goal), re.I):
            return ask(pending, 'This stage supports one recipient, without CC/BCC.')
        if fields.get('to'):
            try: fields['to'] = address(fields['to'])
            except ValueError:
                fields.pop('to', None)
                return ask(pending, 'Use one complete email address; names and multiple recipients are not supported.')
        if fields.get('note') and not valid_text(fields['note'], MAX_BODY):
            fields['note'] = ''
            return ask(pending, 'Use a note of at most 1,800 characters.')
        if not pending['source'] or not fields.get('to'): return ask(pending)
        if reads.attachment_selection(owner) != pending['source']:
            pending['source'] = None
            return ask(pending, 'The source selection changed; choose the source again.')
        source = await within_budget(asyncio.to_thread(fetch_source, reads, owner, pending['source']), 38, reserve=5)
        subject = fields.get('subject') or source['message']['subject']
        if not re.match(r'^\s*fw(?:d)?\s*:', subject, re.I): subject = 'Fwd: ' + subject
        if not valid_text(subject, MAX_SUBJECT, multiline=False): raise ValueError('invalid_subject')
        if reads.attachment_selection(owner) != pending['source']: raise ValueError('selection_changed')
        candidate = revised({'kind': 'forward', 'to': fields['to'], 'subject': subject,
            'note': fields.get('note', ''), 'body': body(source, fields.get('note', '')),
            'account': source['account'], 'forward_source': source})
        if preview(candidate).get('review_complete'):
            from core.gmail_forward_sending import validate
            validate(candidate)
        entry['draft'], entry['pending'], entry['attachment_pending'] = candidate, None, None
        return preview(candidate)
    except asyncio.CancelledError: raise
    except Exception:
        pending['source'] = None
        return outcome('The forwarding draft could not be prepared safely. The previous draft was kept; nothing was sent. Select and list the source email again.', code='forward_failed', error=True)


def edit(entry, goal):
    from core.gmail_drafts import address, valid_text, MAX_BODY, MAX_SUBJECT, exact_body, revised, outcome
    draft = entry['draft']
    updates = fields_from(goal)
    exact = exact_body(goal)
    if exact is not None: updates['note'] = exact
    if not updates:
        return outcome('Edit the forwarding note with “Change the note to: ...”, set the recipient/subject explicitly, or show/cancel the draft. The original message stays unchanged.', code='forward_edit_required')
    try:
        if 'to' in updates: updates['to'] = address(updates['to'])
        if 'subject' in updates and not valid_text(updates['subject'], MAX_SUBJECT, multiline=False): raise ValueError('subject')
        if updates.get('note') and not valid_text(updates['note'], MAX_BODY): raise ValueError('note')
        candidate = revised(draft, **updates)
        candidate['body'] = body(candidate['forward_source'], candidate['note'])
        entry['draft'] = candidate
        return preview(candidate)
    except ValueError:
        return outcome('Use one complete recipient address, a single-line subject up to 200 characters, or a note up to 1,800 characters. The previous draft was kept.', code='forward_edit_invalid')
