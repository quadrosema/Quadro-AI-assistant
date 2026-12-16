"""One-attempt reviewed Gmail submission with an encrypted durable journal."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate

from core.gmail_auth import (CredentialStore, GmailAuthError, SEND_SCOPE, http_client,
    checked_account, normalized_scopes, protect, unprotect, valid_record)
from core.gmail_reading import API, ID, GmailAPI, message_metadata
from core.local_attachments import MAX_ATTACHMENT_BYTES, attachment_snapshot
from core.gmail_forward_sending import ForwardChanged

JOURNAL_PATH = Path(__file__).resolve().parents[1] / 'data' / 'gmail_send_journal.dpapi'
FIELDS = ('to', 'subject', 'body', 'account', 'message_id', 'thread_id', 'rfc_message_id', 'references', 'source_subject')
STATES = {'started', 'accepted', 'unknown', 'rejected'}
MSG_ID = re.compile(r'<[^\s<>@]+@[^\s<>@]+>')
MAX_MIME_BYTES = 25 * 1024 * 1024
ATTACHMENT_FIELDS = {'path', 'name', 'size_bytes', 'mime_type', 'kind', 'modified_ns', 'sha256'}


class AttachmentChanged(ValueError):
    pass


def attachment_info(draft):
    from core.gmail_drafts import valid_text
    if draft.get('attachments'): raise ValueError('one_attachment_only')
    if 'attachment' not in draft: return None
    info = draft['attachment']
    if (not isinstance(info, dict) or set(info) != ATTACHMENT_FIELDS
            or not valid_text(info.get('path'), 1024, multiline=False)
            or not valid_text(info.get('name'), 255, multiline=False)
            or any(c in info['name'] for c in '/\\')
            or type(info.get('size_bytes')) is not int or not 0 < info['size_bytes'] <= MAX_ATTACHMENT_BYTES
            or type(info.get('modified_ns')) is not int or info['modified_ns'] < 0
            or info.get('kind') not in {'photo', 'document'}
            or not isinstance(info.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', info['sha256'])
            or not isinstance(info.get('mime_type'), str)
            or not re.fullmatch(r'[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+', info['mime_type'])):
        raise ValueError('attachment_metadata')
    return info


def freeze_attachment(info):
    try:
        current, data = attachment_snapshot(info['path'], with_bytes=True)
        if current != info: raise ValueError('changed')
        return data
    except Exception:
        raise AttachmentChanged('The attachment changed or could not be checked.') from None


def signature(draft):
    if draft.get('kind') == 'forward':
        from core.gmail_forward_sending import canonical
        return hashlib.sha256(json.dumps(canonical(draft), sort_keys=True,
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    data = {k: draft.get(k) for k in FIELDS}
    # Preserve existing reply journal keys across this upgrade.
    if draft.get('kind') == 'new': data['kind'] = 'new'
    if 'attachment' in draft:
        info = attachment_info(draft)
        data['attachment'] = {k: info[k] for k in ('name', 'size_bytes', 'mime_type', 'sha256')}
    account = draft.get('account') or {}
    data['account'] = {'sub': account.get('sub'), 'email': str(account.get('email', '')).casefold()}
    return hashlib.sha256(json.dumps(data, sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def review_signature(draft):
    """Review also binds the selected local path/metadata; the journal binds content."""
    key = signature(draft)
    if 'attachment' not in draft: return key
    return hashlib.sha256((key + json.dumps(attachment_info(draft), sort_keys=True,
        ensure_ascii=False, separators=(',', ':'))).encode()).hexdigest()


def receipt(code, display, *, accepted=False, attempted=False, unknown=False, sent_copy=False):
    return {'operation': 'gmail_send', 'status': 'success' if accepted else 'error', 'verified': accepted,
        'code': code, 'submitted': accepted, 'attempted': attempted, 'outcome_unknown': unknown,
        'sent_copy_verified': sent_copy, 'delivery_checked': False, 'read_checked': False,
        'display': display}


def unknown_receipt():
    return receipt('outcome_unknown', 'Gmail did not confirm the outcome. This email may have been sent. Check Gmail Sent before doing anything else; I will not resend it automatically.', unknown=True, attempted=True)


def draft_account(*, store=None, client=None):
    """Verify only the linked identity for a new-email preview, without mail reads."""
    store = store if store is not None else CredentialStore()
    with store.locked():
        if client is None:
            with http_client() as owned: record = valid_record(owned, store)
        else: record = valid_record(client, store)
    return checked_account(record['account'])


class SendJournal:
    def __init__(self, path=JOURNAL_PATH):
        self.path = Path(path)

    def locked(self): return CredentialStore(self.path).locked()

    def load(self):
        try:
            with self.path.open('rb') as stream: encrypted = stream.read(2_000_001)
        except FileNotFoundError: return {}
        if len(encrypted) > 2_000_000: raise ValueError('journal_size')
        data = json.loads(unprotect(encrypted))
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('entries'), dict): raise ValueError('journal_shape')
        entries = data['entries']
        if len(entries) > 5000: raise ValueError('journal_capacity')
        for key, value in entries.items():
            if (not re.fullmatch('[a-f0-9]{64}', key) or not isinstance(value, dict)
                    or value.get('state') not in STATES or not re.fullmatch('[a-f0-9]{32}', value.get('operation_id', ''))
                    or set(value) - {'state', 'operation_id', 'gmail_id'}
                    or value.get('gmail_id') is not None and not ID.fullmatch(value['gmail_id'])): raise ValueError('journal_entry')
        return entries

    def save(self, entries):
        encrypted = protect(json.dumps({'version': 1, 'entries': entries}, separators=(',', ':')).encode())
        if len(entries) > 5000 or len(encrypted) > 2_000_000: raise ValueError('journal_capacity')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.gmail-send-', delete=False) as stream:
                temporary = Path(stream.name); stream.write(encrypted); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary: temporary.unlink(missing_ok=True)


def rfc_id(value):
    if not isinstance(value, str) or len(value) > 998 or not value.isascii() or not MSG_ID.fullmatch(value):
        raise ValueError('message_anchor')
    return value


def base_message(draft):
    from core.gmail_drafts import address, valid_text, MAX_BODY, MAX_SUBJECT
    if draft.get('kind') not in (None, 'reply', 'new', 'forward'): raise ValueError('draft_kind')
    forward = draft.get('kind') == 'forward'
    if 'forward_source' in draft and not forward: raise ValueError('forward_kind')
    if forward:
        from core.gmail_forward_sending import validate, MAX_BODY as FORWARD_BODY
        validate(draft)
    is_new = draft.get('kind') in {'new', 'forward'}
    sender, recipient = address(draft['account']['email']), address(draft['to'])
    if not is_new and sender.casefold() == recipient.casefold(): raise ValueError('self_reply')
    if not valid_text(draft['subject'], MAX_SUBJECT, multiline=False) or not valid_text(draft['body'], FORWARD_BODY if forward else MAX_BODY): raise ValueError('message_text')
    reply_headers = {}
    if is_new:
        checked_account(draft['account'])
        if any(draft.get(k) is not None for k in ('message_id', 'thread_id', 'rfc_message_id', 'references', 'source_subject')):
            raise ValueError('unexpected_reply_anchor')
    else:
        parent = rfc_id(draft['rfc_message_id'])
        if not isinstance(draft.get('thread_id'), str) or not ID.fullmatch(draft['thread_id']): raise ValueError('thread')
        if not isinstance(draft.get('message_id'), str) or not ID.fullmatch(draft['message_id']): raise ValueError('source_id')
        refs = draft.get('references') or ''
        refs = [rfc_id(item) for item in refs.split()] if isinstance(refs, str) and len(refs) <= 4000 else []
        refs = list(dict.fromkeys([*refs[-19:], parent]))
        reply_headers = {'In-Reply-To': parent, 'References': ' '.join(refs)}
    if not re.fullmatch('[a-f0-9]{32}', draft.get('operation_id', '')): raise ValueError('operation_id')
    mid = f'<jarvis-{draft["operation_id"]}@jarvis.local>'
    msg = EmailMessage(policy=SMTP)
    for name, value in {'From': sender, 'To': recipient, 'Subject': draft['subject'],
            'Message-ID': mid, 'Date': formatdate(usegmt=True), **reply_headers}.items(): msg[name] = value
    msg.set_content(draft['body'], charset='utf-8')
    # Preserve an edited subject exactly; Gmail may start a new thread for it.
    def normalized_subject(value): return re.sub(r'^(?:\s*re\s*:\s*)+', '', value, flags=re.I).strip()
    same_subject = not is_new and normalized_subject(draft['subject']) == normalized_subject(draft['source_subject'])
    return msg, ({'threadId': draft['thread_id']} if same_subject else {}), mid


def build_message(draft, *, attachment_bytes=None, forward_bytes=None):
    msg, thread, mid = base_message(draft)
    info = attachment_info(draft)
    if draft.get('kind') == 'forward':
        if attachment_bytes is not None: raise ValueError('unexpected_local_attachment')
        from core.gmail_forward_sending import build
        build(draft, msg, forward_bytes)
    elif forward_bytes is not None: raise ValueError('unexpected_forward_bytes')
    elif info:
        if (not isinstance(attachment_bytes, bytes) or len(attachment_bytes) != info['size_bytes']
                or hashlib.sha256(attachment_bytes).hexdigest() != info['sha256']):
            raise ValueError('verified_attachment_bytes_required')
        maintype, subtype = info['mime_type'].split('/', 1)
        msg.add_attachment(attachment_bytes, maintype=maintype, subtype=subtype,
            filename=info['name'], disposition='attachment')
    elif attachment_bytes is not None: raise ValueError('unexpected_attachment_bytes')
    encoded = msg.as_bytes()
    if len(encoded) > MAX_MIME_BYTES: raise ValueError('message_size')
    return {'raw': base64.urlsafe_b64encode(encoded).decode('ascii'), **thread}, mid


def send_draft(draft, *, store=None, client=None, journal=None, deadline=None):
    """Internal frozen snapshot only. Never takes a model/user-provided raw MIME."""
    store, journal = store or CredentialStore(), journal or SendJournal()
    deadline = min(deadline, time.monotonic() + 45) if deadline else time.monotonic() + 45
    attempted = False
    try:
        forward = draft.get('kind') == 'forward'
        info = attachment_info(draft)
        # Validate text/headers before provider access. Attachment bytes are read
        # only after identity/source checks and the durable duplicate lookup.
        if info or forward:
            _, _, own_message_id = base_message(draft)
            payload = None
        else: payload, own_message_id = build_message(draft)
        key, operation = signature(draft), draft['operation_id']
        with journal.locked():
            entries = journal.load()
            prior = entries.get(key)
            if prior:
                if prior['state'] == 'accepted':
                    return receipt('already_submitted', 'This exact email was already submitted to Gmail. I did not send it again. Delivery/read status has not been checked.', accepted=True)
                if prior['state'] in {'started', 'unknown'}: return unknown_receipt()
                if prior['operation_id'] == operation:
                    return receipt('already_rejected', 'Gmail rejected this attempt. No automatic retry was made. Fix the cause, then prepare and review a new draft.')
            if len(entries) >= 5000 and key not in entries: raise ValueError('journal_capacity')
            def perform(transport):
                nonlocal attempted, payload, own_message_id
                from core.gmail_drafts import reply_target
                with store.locked():
                    record = valid_record(transport, store)
                    if SEND_SCOPE not in normalized_scopes(record['scope']):
                        return receipt('send_permission_required', 'Gmail sending permission is not enabled. Run tools/link_gmail.py --send-replies manually, then show and review your draft again.')
                    if record['account']['sub'] != draft['account']['sub'] or record['account']['email'].casefold() != draft['account']['email'].casefold():
                        return receipt('account_changed', 'The linked Gmail account changed. Nothing was sent; prepare and review a new draft for the current account.')
                    api = GmailAPI(transport, record, deadline=deadline)
                    if draft.get('kind') not in {'new', 'forward'}:
                        source = api.get('/messages/' + draft['message_id'], {'format': 'metadata',
                            'metadataHeaders': ['From', 'To', 'Reply-To', 'Subject', 'Message-ID', 'References'],
                            'fields': 'id,threadId,payload(headers)'})
                        current = reply_target({'message': message_metadata(source, draft['message_id']), 'account': record['account']})
                        for field in ('to', 'message_id', 'thread_id', 'rfc_message_id', 'references', 'source_subject'):
                            if current.get(field) != draft.get(field):
                                return receipt('source_changed', 'The reply address or original email details changed. Nothing was sent; prepare and review a new draft.')
                    if forward:
                        from core.gmail_forward_sending import freeze
                        frozen = freeze(api, draft)
                        payload, own_message_id = build_message(draft, forward_bytes=frozen)
                        del frozen
                    elif info:
                        frozen = freeze_attachment(info)
                        payload, own_message_id = build_message(draft, attachment_bytes=frozen)
                        # Recheck the on-disk version after encoding. The payload
                        # always contains the frozen, reviewed bytes, never a
                        # second file read chosen after confirmation.
                        try:
                            if attachment_snapshot(info['path']) != info: raise ValueError('changed')
                        except Exception: raise AttachmentChanged() from None
                        del frozen
                    if payload is None: raise ValueError('missing_payload')
                    if time.monotonic() >= deadline - 1:
                        return receipt('preflight_timeout', 'The Gmail pre-send checks timed out. Nothing was sent. Show and review the draft again before another request.')
                    # Durable reservation BEFORE the only submission. A crash leaves
                    # started/unknown, which blocks a retry even in a new process.
                    entries[key] = {'state': 'started', 'operation_id': operation}
                    journal.save(entries)
                    remaining = deadline - time.monotonic()
                    if remaining < 0.2:
                        entries[key]['state'] = 'rejected'; journal.save(entries)
                        return receipt('preflight_timeout', 'The send deadline expired before submission. Nothing was sent.')
                    attempted = True
                    with transport.stream('POST', API + '/messages/send', json=payload,
                            headers={'Authorization': 'Bearer ' + record['access_token']},
                            timeout=min(25 if info or forward else 10, remaining), follow_redirects=False) as response:
                        if response.status_code in {400, 401, 403, 404, 413, 429}:
                            entries[key]['state'] = 'rejected'; journal.save(entries)
                            return receipt('rejected', 'Gmail rejected this send request. No automatic retry was made. Check your permissions/account, then prepare and review a new draft.', attempted=True)
                        if not 200 <= response.status_code < 300: return unknown_receipt()
                        chunks, size = [], 0
                        for chunk in response.iter_bytes():
                            size += len(chunk)
                            if size > 65536 or time.monotonic() >= deadline: return unknown_receipt()
                            chunks.append(chunk)
                        data = json.loads(b''.join(chunks))
                    if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not ID.fullmatch(data['id']): return unknown_receipt()
                    entries[key].update(state='accepted', gmail_id=data['id'])
                    try: journal.save(entries)
                    except Exception:
                        return receipt('accepted_receipt_unavailable', 'Gmail accepted this email, but the local confirmation could not be saved. Check Sent; I will not resend it automatically.', accepted=True, attempted=True)
                    sent_copy = False
                    try:
                        check = api.get('/messages/' + data['id'], {'format': 'metadata',
                            'metadataHeaders': ['Message-ID'], 'fields': 'id,labelIds,payload(headers)'})
                        sent_copy = (check.get('id') == data['id'] and 'SENT' in check.get('labelIds', [])
                            and any(h.get('name', '').lower() == 'message-id' and h.get('value') == own_message_id
                                for h in check.get('payload', {}).get('headers', []) if isinstance(h, dict)))
                    except Exception: pass
                    return receipt('accepted', ('Forward' if forward else 'Email' if draft.get('kind') == 'new' else 'Reply') + ' submitted to Gmail. ' + ('Its Sent-folder copy was verified. ' if sent_copy else '')
                        + 'Delivery and read status have not been checked.', accepted=True, attempted=True, sent_copy=sent_copy)
            if client is None:
                with http_client() as owned: return perform(owned)
            return perform(client)
    except ForwardChanged:
        if attempted: return unknown_receipt()
        return receipt('forward_source_changed', 'The original email or attachments changed, disappeared, or could not be verified. Nothing was sent. Prepare and review the forward again.')
    except AttachmentChanged:
        if attempted: return unknown_receipt()
        return receipt('gmail_attachment_changed', 'The attachment changed, disappeared, or could not be checked. Nothing was sent. Reattach or replace it, review the complete draft, then confirm again.')
    except GmailAuthError as error:
        if attempted: return unknown_receipt()
        return receipt(error.code, str(error) + ' Nothing was sent.')
    except Exception:
        if attempted: return unknown_receipt()
        return receipt('preflight_failed', 'The Gmail pre-send checks or protected send journal could not be verified. Nothing was sent. Show the draft again after resolving the setup issue.')


# Compatibility for existing internal callers; both kinds use the same backend.
send_reply = send_draft
