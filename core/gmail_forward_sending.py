"""Reviewed Gmail source/attachment snapshots. No sending, model or file UI."""
import hashlib
import json
import re

from core.gmail_auth import checked_account
from core.gmail_downloads import manifest, selected_bytes, MAX_FILES, MAX_BYTES
from core.gmail_reading import ID

SOURCE_FIELDS = ('id', 'sender', 'to', 'date_header', 'subject', 'text', 'shortened')
PART_FIELDS = ('name', 'type', 'size', 'part_id', 'position')
MAX_BODY = 12000


class ForwardChanged(ValueError):
    pass


def fingerprint_files(api, mid, files):
    total = sum(item['size'] for item in files)
    if total > MAX_BYTES: raise ValueError('forward_total_size')
    result, frozen = [], []
    for item in files:
        raw = selected_bytes(api, mid, item)
        result.append({**{key: item[key] for key in PART_FIELDS}, 'sha256': hashlib.sha256(raw).hexdigest()})
        frozen.append(raw)
    return result, frozen


def validate(draft):
    from core.gmail_drafts import address, valid_text, MAX_BODY as MAX_NOTE, MAX_SUBJECT
    from core.gmail_forwarding import body
    if draft.get('kind') != 'forward' or 'attachment' in draft or draft.get('attachments'):
        raise ValueError('forward_kind')
    account = checked_account(draft['account'])
    address(draft['to'])
    if not valid_text(draft['subject'], MAX_SUBJECT, multiline=False): raise ValueError('forward_subject')
    note = draft.get('note')
    if not isinstance(note, str) or note and not valid_text(note, MAX_NOTE): raise ValueError('forward_note')
    source = draft['forward_source']
    if source['account'] != account: raise ValueError('forward_account')
    message, files = source['message'], source['attachments']
    if not isinstance(message.get('id'), str) or not ID.fullmatch(message['id']): raise ValueError('forward_source_id')
    if message.get('shortened') is not False or source.get('attachments_partial') is not False:
        raise ValueError('incomplete_forward_source')
    if not valid_text(message.get('text'), 8000): raise ValueError('unreadable_forward_source')
    if not isinstance(files, list) or len(files) > MAX_FILES: raise ValueError('forward_files')
    seen, total = set(), 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {*PART_FIELDS, 'sha256'}: raise ValueError('forward_file_metadata')
        if (not valid_text(item.get('name'), 180, multiline=False) or any(c in item['name'] for c in '/\\')
                or not isinstance(item.get('type'), str) or not re.fullmatch(r'[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+', item['type'])
                or type(item.get('size')) is not int or not 0 <= item['size'] <= MAX_BYTES
                or not isinstance(item.get('part_id'), str) or len(item['part_id']) > 200
                or not isinstance(item.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', item['sha256'])
                or not isinstance(item.get('position'), (list, tuple)) or len(item['position']) > 12
                or any(type(i) is not int or i < 0 or i > 199 for i in item['position'])):
            raise ValueError('forward_file_metadata')
        position = tuple(item['position'])
        if position in seen: raise ValueError('forward_file_duplicate')
        seen.add(position); total += item['size']
    if total > MAX_BYTES: raise ValueError('forward_total_size')
    if not valid_text(draft.get('body'), MAX_BODY) or draft['body'] != body(source, note):
        raise ValueError('forward_body')
    for field in ('message_id', 'thread_id', 'rfc_message_id', 'references', 'source_subject'):
        if draft.get(field) is not None: raise ValueError('unexpected_forward_reply_anchor')
    from core.gmail_forwarding import preview
    if not preview(draft).get('review_complete'): raise ValueError('incomplete_forward_preview')
    return source


def canonical(draft):
    source = validate(draft)
    return {'kind': 'forward', 'to': draft['to'], 'subject': draft['subject'], 'body': draft['body'],
        'account': {'sub': draft['account']['sub'], 'email': draft['account']['email'].casefold()},
        'source_id': source['message']['id'], 'attachments': source['attachments']}


def freeze(api, draft):
    """Recheck only the pinned source; fresh retrieval references are not fingerprints."""
    source = validate(draft)
    try:
        message = api.read(source['message']['id'])
        if any(message.get(key) != source['message'].get(key) for key in SOURCE_FIELDS): raise ForwardChanged()
        files, partial = manifest(api, source['message']['id'])
        if partial or len(files) != len(source['attachments']): raise ForwardChanged()
        for current, old in zip(files, source['attachments']):
            if any(json.dumps(current[key]) != json.dumps(old[key]) for key in PART_FIELDS): raise ForwardChanged()
        fingerprinted, frozen = fingerprint_files(api, source['message']['id'], files)
        if fingerprinted != source['attachments']:
            # JSON snapshots convert structural position tuples into lists.
            if json.dumps(fingerprinted, sort_keys=True) != json.dumps(source['attachments'], sort_keys=True): raise ForwardChanged()
        return frozen
    except ForwardChanged: raise
    except Exception:
        raise ForwardChanged() from None


def build(draft, msg, frozen):
    source = validate(draft)
    if not isinstance(frozen, (tuple, list)) or len(frozen) != len(source['attachments']):
        raise ValueError('forward_frozen_bytes')
    for item, raw in zip(source['attachments'], frozen):
        if not isinstance(raw, bytes) or len(raw) != item['size'] or hashlib.sha256(raw).hexdigest() != item['sha256']:
            raise ValueError('forward_frozen_bytes')
        maintype, subtype = item['type'].split('/', 1)
        msg.add_attachment(raw, maintype=maintype, subtype=subtype, filename=item['name'], disposition='attachment')
