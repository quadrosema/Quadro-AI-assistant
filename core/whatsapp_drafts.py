"""Temporary drafts with separately authorized, prior-review sending.

Draft operations remain local/name-only. No browser control or message history.
One active draft per runtime conversation, expiring after 30 minutes.
"""
from collections import OrderedDict
from dataclasses import dataclass, field
import re
import threading
import time
import unicodedata
import uuid

from core.whatsapp_lookup import ChatLookup, find_chats, lookup_reply, valid_name
from core.whatsapp_sending import explicit_send, send_draft, send_attachment, send_reply
from core.whatsapp_attachments import attachment_snapshot, ATTACHMENT_SEND_DISABLED, MAX_CAPTION_CHARS

MAX_DRAFT_CHARS = 2000  # Keeps exact, JSON-escaped previews within the tool ledger.
_UNSET_VERSION = object()
_UNSET_ATTACHMENT = object()
SEND_DISABLED = 'Sending is not enabled. Drafts stay inside Jarvis; nothing has been sent.'


def valid_text(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_DRAFT_CHARS
            and not any(unicodedata.category(c) == 'Cc' and c not in '\n\r\t' for c in value))


def dictated_draft(goal):
    """Recognize a user-supplied recipient and literal body, without composing text."""
    match = re.fullmatch(
        r'(?:please\s+)?(?:draft|prepare|write|compose)\s+(?:a\s+)?whatsapp\s+(?:message|draft|text)'
        r'\s+(?:to|for)\s+(?P<name>[^:\r\n]{1,120}?)(?:\s+(?:saying|that says|to say)\b\s*:?\s*|:\s*)'
        r'(?P<body>[\s\S]+)', goal.strip(), re.I)
    if not match:
        return None
    name, body = match['name'].strip(), match['body'].strip()
    for opening, closing in [('"', '"'), ('“', '”')]:
        if len(body) >= 2 and body.startswith(opening) and body.endswith(closing):
            body = body[1:-1]
            break
    if valid_name(name) and valid_text(body):
        return {'action': 'create', 'recipient': name, 'text': body}
    return None


def requested_detail(goal):
    """A brief instruction to keep one part of the immediately preceding preview."""
    match = re.fullmatch(
        r'(?:please\s+)?(?:keep\s+(?:only|just)|just(?:\s+keep)?|only)\s+the\s+'
        r'([\w -]{1,60}?)(?:,?\s+please)?[.!]?', goal.strip(), re.I)
    return match[1].strip() if match else None


def _draft_detail(body, detail):
    # Copy the source span, including its original precision. Arbitrary labelled
    # lines work the same way for a location, booking reference or meeting time.
    labelled = re.findall(r'^\s*' + re.escape(detail) + r'[ \t]*:[ \t]*(\S[^\r\n]*)$',
                          body, re.I | re.M)
    if labelled:
        return labelled[0].strip() if len(set(labelled)) == 1 else None
    if detail.casefold() not in {'amount', 'total', 'total amount'}:
        return None
    currency = r'(?:JOD|USD|EUR|GBP|AED|SAR|CAD|AUD)'
    number = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
    money = rf'(?<![\w.,+−(-])(?:[-−]?(?:[$€£]|{currency})\s*{number}|[-−]?{number}\s*{currency})(?!\w|[.,]\d)'
    amounts = list(re.finditer(money, body, re.I))
    totals = [m.group() for m in amounts if re.search(
        r'\b(?:grand total|total(?: amount)?|amount due)\s*(?:(?:is|was|of)\s+|:\s*)?$',
        body[:m.start()], re.I)]
    if not totals and re.search(r'\d', re.sub(money, '', body, flags=re.I)):
        # An unlabelled figure might be the total, even if only the tax has a currency.
        return None
    candidates = set(totals or [m.group() for m in amounts])
    return candidates.pop() if len(candidates) == 1 else None


@dataclass
class Draft:
    resolver: ChatLookup
    expires: float
    text: str | None = None
    attachment_mode: bool = False
    attachment: dict | None = None
    recipient: dict | None = None
    query: str = ''
    lookup: dict | None = None
    waiting: str = 'recipient'
    followup: bool = True
    revision: int = 0
    ambiguity_request: str = ''
    reviewed_request: str = ''
    reviewed_revision: int = -1
    operation_id: str = ''
    send_result: dict | None = None
    preview_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    lock: object = field(default_factory=threading.Lock)


class WhatsAppDrafts:
    def __init__(self, lookup=find_chats, *, sender=None, attachment_sender=None, now=time.monotonic, ttl=1800, capacity=64):
        self.lookup, self.now, self.ttl, self.capacity = lookup, now, ttl, capacity
        self.sender = sender
        self.attachment_sender = attachment_sender
        self.entries = OrderedDict()
        self.guard = threading.Lock()

    def _acquire(self, owner, create=False):
        """Cache bookkeeping stays short; separate chats never share a lookup lock."""
        with self.guard:
            for key, entry in list(self.entries.items()):
                if entry.expires <= self.now() and entry.lock.acquire(blocking=False):
                    try: self.entries.pop(key, None)
                    finally: entry.lock.release()
            entry = self.entries.get(owner)
            if entry is None and create:
                if len(self.entries) >= self.capacity:
                    for key, old in list(self.entries.items()):
                        if old.lock.acquire(blocking=False):
                            try: self.entries.pop(key)
                            finally: old.lock.release()
                            break
                    else:
                        return None
                entry = Draft(ChatLookup(self.lookup, now=self.now), self.now() + self.ttl)
                self.entries[owner] = entry
            if entry is not None:
                if not entry.lock.acquire(blocking=False):
                    return None
                self.entries.move_to_end(owner)
            return entry

    def _base(self, action, **values):
        return {'operation': 'whatsapp_draft', 'action': action, 'draft_only': True,
                'local_only': True, 'read_only': True, 'sending_enabled': self.sender is not None,
                'status': 'success', 'verified': True, **values}

    def _view(self, entry, owner, action):
        entry.expires = self.now() + self.ttl
        if entry.send_result is not None:
            return self._base(action, stage='submission', submission=entry.send_result)
        if entry.waiting == 'recipient':
            result = entry.lookup
            pending = entry.resolver.pending.get(owner)
            if (result and (result.get('verified') or result.get('clarification_required'))
                    and (not pending or pending['expires'] <= self.now())):
                result = entry.lookup = None
            if result is None:
                result = entry.resolver.find(owner=owner)
                entry.lookup = result
            if not result.get('verified') and not result.get('clarification_required'):
                return self._base(action, status='error', verified=False, stage='recipient',
                    reason=result.get('reason', 'Recipient lookup is unavailable.'), code=result.get('code', 'lookup_failed'),
                    sending_enabled=self.sender is not None and not entry.attachment_mode)
            return self._base(action, status='requested', verified=False, clarification_required=True,
                stage='recipient', recipient_lookup=result, text_present=entry.text is not None,
                sending_enabled=self.sender is not None and not entry.attachment_mode,
                **({'reason': 'There is no active draft in this Jarvis conversation. Who should a new draft be for?'}
                   if action == 'show' and entry.revision == 0 and entry.text is None else {}))
        if entry.waiting == 'text':
            return self._base(action, status='requested', verified=False, clarification_required=True,
                stage='text', recipient={k: entry.recipient[k] for k in ('name', 'kind')})
        if entry.waiting == 'attachment':
            return self._base(action, status='requested', verified=False, clarification_required=True,
                stage='attachment', sending_enabled=False,
                reason='What is the exact absolute path of the local file to prepare? Nothing will be uploaded or sent.')
        if entry.attachment_mode:
            try:
                if attachment_snapshot(entry.attachment['path']) != entry.attachment:
                    raise ValueError('File metadata changed')
            except (OSError, ValueError):
                entry.reviewed_request, entry.reviewed_revision = '', -1
                return self._base(action, status='error', verified=False, sending_enabled=False,
                    code='attachment_changed', reason='The file changed or is no longer available. Prepare the attachment again to review its current metadata. Nothing was uploaded or sent.')
        result = self._base(action, stage='ready', sending_enabled=bool(self.attachment_sender if entry.attachment_mode else self.sender), draft={
            'recipient': {k: entry.recipient[k] for k in ('name', 'kind')},
            'text': entry.text, 'revision': entry.revision, 'preview_id': entry.preview_id})
        if entry.attachment_mode:
            result['draft']['attachment'] = dict(entry.attachment)
        return result

    def _resolve(self, entry, owner, *, recipient=None, choice=None, request_id=''):
        entry.recipient = None
        if recipient is not None:
            entry.query = recipient
            result = entry.resolver.find(recipient, owner=owner)
        else:
            result = entry.resolver.find(choice=choice, owner=owner)
        entry.lookup = result
        entry.ambiguity_request = request_id if (result.get('verified') and
            (len(result.get('matches', [])) > 1 or result.get('has_more'))) else ''
        if (result.get('verified') and len(result.get('matches', [])) == 1
                and not result.get('has_more') and not result.get('clarification_required')):
            entry.recipient = dict(result['matches'][0])
            entry.waiting = ('ready' if entry.attachment else 'attachment') if entry.attachment_mode else ('ready' if entry.text is not None else 'text')
        else:
            entry.waiting = 'recipient'

    def apply(self, action='create', *, recipient=None, text=None, choice=None, owner='', request_id='',
              attachment_mode=False, attachment=_UNSET_ATTACHMENT):
        if action not in {'create', 'edit', 'choose', 'show', 'cancel'}:
            return self._base(action, status='blocked', verified=False, code='sending_disabled', reason=SEND_DISABLED)
        if not isinstance(owner, str) or not owner or len(owner) > 256:
            return self._base(action, status='error', verified=False, code='conversation_required',
                reason='Use drafts inside a Jarvis conversation so they stay separate between chats.')
        if text is not None and not (valid_text(text) or attachment_mode and text == ''):
            return self._base(action, status='error', verified=False, code='invalid_text',
                reason=f'Give a non-empty draft message of up to {MAX_DRAFT_CHARS} characters. The previous draft was not changed.')
        if recipient is not None and not valid_name(recipient):
            return self._base(action, status='error', verified=False, code='invalid_recipient',
                reason='Give the recipient’s WhatsApp chat name. The previous draft was not changed.')
        entry = self._acquire(owner, create=action != 'cancel')
        if entry is None:
            if action == 'cancel':
                with self.guard:
                    exists = owner in self.entries
                if not exists:
                    return self._base(action, cancelled=False)
            return self._base(action, status='error', verified=False, code='draft_busy',
                reason='This draft is still being updated. Ask again once the current step finishes.')
        try:
            if attachment_mode and action != 'create' and not entry.attachment_mode:
                return self._base(action, status='requested', verified=False, clarification_required=True,
                    reason='There is no attachment draft in this conversation. Prepare one with a recipient and local file path first.')
            if (attachment_mode or action != 'create' and entry.attachment_mode) and text is not None and len(text) > MAX_CAPTION_CHARS:
                return self._base(action, status='error', verified=False, code='invalid_caption',
                    reason=f'Use a caption of up to {MAX_CAPTION_CHARS} characters. The existing draft was not changed.')
            if (entry.ambiguity_request and entry.ambiguity_request == request_id
                    and (action in {'create', 'choose'} or (action == 'edit' and recipient is not None))):
                return self._view(entry, owner, action)  # Wait for a NEW human turn; never guess a namesake.
            if action == 'cancel':
                with self.guard:
                    self.entries.pop(owner, None)
                return self._base(action, cancelled=True,
                    previous_submission=entry.send_result.get('code') if entry.send_result else None)
            if action == 'choose' and (entry.waiting != 'recipient' or type(choice) is not int):
                return self._base(action, status='requested', verified=False, clarification_required=True,
                    stage='edit', reason='There is no pending draft recipient choice here. Give a recipient name to change the draft.')
            if action in {'create', 'edit', 'choose'}:
                entry.reviewed_request, entry.reviewed_revision = '', -1
                entry.send_result, entry.operation_id = None, ''
            if action == 'create':
                # A new draft replaces only this conversation's active draft.
                entry.text, entry.recipient, entry.query = text, None, ''
                entry.attachment_mode = attachment_mode
                entry.attachment = attachment if attachment_mode and attachment is not _UNSET_ATTACHMENT else None
                entry.lookup, entry.waiting = None, 'recipient'
                entry.ambiguity_request = ''
                entry.resolver.pending.clear()
                entry.revision += 1
                if recipient is not None:
                    self._resolve(entry, owner, recipient=recipient, request_id=request_id)
            elif action == 'edit':
                if attachment is not _UNSET_ATTACHMENT:
                    entry.attachment = attachment
                    if entry.recipient is not None:
                        entry.waiting = 'ready' if attachment else 'attachment'
                if text is None and recipient is None and attachment is _UNSET_ATTACHMENT:
                    if entry.recipient is not None:
                        entry.waiting = 'attachment' if entry.attachment_mode else 'text'
                    entry.followup = True
                    return self._view(entry, owner, action)
                if text is not None:
                    entry.text = text
                    if entry.recipient is not None:
                        entry.waiting = ('ready' if entry.attachment else 'attachment') if entry.attachment_mode else 'ready'
                if recipient is not None:
                    self._resolve(entry, owner, recipient=recipient, request_id=request_id)
                entry.revision += 1
            elif action == 'choose':
                self._resolve(entry, owner, choice=choice, request_id=request_id)
                entry.revision += 1
            entry.followup = True
            return self._view(entry, owner, action)
        finally:
            entry.lock.release()

    def prepare_attachment(self, action='create', *, path=None, caption=None, recipient=None,
                           choice=None, owner='', request_id=''):
        """One local file, sharing the existing owner-scoped draft lifecycle."""
        attachment = _UNSET_ATTACHMENT
        if path is not None:
            try:
                attachment = attachment_snapshot(path)
            except (OSError, ValueError) as error:
                reason = str(error) if isinstance(error, (PermissionError, ValueError)) else 'The local file is missing or could not be inspected.'
                return self._base(action, status='error', verified=False, sending_enabled=False,
                    code='invalid_attachment', reason=reason + ' The existing draft was not changed.')
        result = self.apply(action, recipient=recipient, text=caption if caption is not None else '' if action == 'create' else None,
            choice=choice, owner=owner, request_id=request_id, attachment_mode=True, attachment=attachment)
        result['sending_enabled'] = self.attachment_sender is not None
        return result

    def focus_preview(self, owner, previous_request, *, detail=None):
        """Use only a still-current preview from the preceding human turn."""
        if not owner or not previous_request:
            return None
        entry = self._acquire(owner)
        if entry is None:
            return None
        try:
            if (entry.waiting != 'ready' or not entry.followup or entry.attachment_mode
                    or entry.send_result is not None or entry.reviewed_revision != entry.revision
                    or entry.reviewed_request != previous_request):
                return None
            if detail is None:
                return self._view(entry, owner, 'resume')
            text = _draft_detail(entry.text, detail)
            entry.reviewed_request, entry.reviewed_revision = '', -1
            if text is None:
                return self._base('narrow', status='requested', verified=False,
                    clarification_required=True, reason=f'Which wording should I keep in the draft for {entry.recipient["name"]}? '
                    'Say “Change the draft to” followed by the exact text.')
            entry.text = text
            entry.revision += 1
            entry.operation_id = ''
            return self._view(entry, owner, 'narrow')
        finally:
            entry.lock.release()

    def mark_reviewed(self, owner, revision, request_id, preview_id):
        """Called only by the checked reply renderer, never a model tool argument."""
        entry = self._acquire(owner)
        if entry is None:
            return
        try:
            if (request_id and entry.waiting == 'ready' and entry.revision == revision
                    and entry.preview_id == preview_id):
                entry.reviewed_request, entry.reviewed_revision = request_id, revision
        finally:
            entry.lock.release()

    def version(self, owner):
        entry = self._acquire(owner)
        if entry is None:
            return None
        try: return (entry.preview_id, entry.revision)
        finally: entry.lock.release()

    def prepare_resolved(self, *, owner, recipient, text, request_id, expected_version=_UNSET_VERSION):
        """Internal handoff from a checked read; NEVER re-resolve by display name.

        Not a model tool. Keeps the exact opaque identity that supplied context,
        including when several accounts have identical names.
        """
        if (not owner or len(owner) > 256 or not request_id or not valid_text(text)
                or not isinstance(recipient, dict) or recipient.get('kind') not in {'individual', 'group'}
                or not isinstance(recipient.get('name'), str) or not recipient['name'].strip()
                or len(recipient['name']) > 160 or not isinstance(recipient.get('ref'), str)
                or not re.fullmatch('[a-f0-9]{24}', recipient['ref'])):
            return self._base('create', status='error', verified=False,
                reason='The contextual reply could not be prepared. The existing draft was not changed.')
        entry = self._acquire(owner, create=True)
        if entry is None:
            return self._base('create', status='error', verified=False, code='draft_busy',
                reason='The draft is still being updated. Ask again when it finishes.')
        try:
            current_version = (entry.preview_id, entry.revision) if entry.revision else None
            if expected_version is not _UNSET_VERSION and current_version != expected_version:
                return self._base('create', status='error', verified=False,
                    reason='Your draft changed while the reply was being prepared. The newer draft was kept; ask again if you want a new reply draft.')
            entry.text = text
            entry.attachment_mode, entry.attachment = False, None
            entry.recipient = {k: recipient[k] for k in ('name', 'kind', 'ref')}
            entry.query, entry.lookup, entry.waiting = '', None, 'ready'
            entry.resolver.pending.clear()
            entry.ambiguity_request, entry.reviewed_request, entry.reviewed_revision = '', '', -1
            entry.send_result, entry.operation_id, entry.followup = None, '', True
            entry.revision += 1
            return self._view(entry, owner, 'create')
        finally:
            entry.lock.release()

    def prepare_named(self, *, owner, recipient, text, request_id, expected_version,
                      cancelled, still_current):
        """Internal summary handoff: resolve human name, then commit against a version.

        Not a model tool. Network/name resolution uses a disposable draft so a
        timeout, changed source or newer draft cannot overwrite live state.
        """
        if (not owner or len(owner) > 256 or not request_id or not valid_name(recipient)
                or not valid_text(text)):
            return self._base('create', status='error', verified=False,
                reason='The summary draft request was invalid. The existing draft was kept.')
        scratch = Draft(ChatLookup(self.lookup, now=self.now), self.now() + self.ttl, text=text)
        self._resolve(scratch, owner, recipient=recipient, request_id=request_id)
        if not scratch.lookup or not (scratch.lookup.get('verified') or scratch.lookup.get('clarification_required')):
            return self._base('create', status='error', verified=False,
                reason='The WhatsApp recipient lookup failed. The existing draft was kept; nothing was sent.')
        if cancelled.is_set() or not still_current():
            return self._base('create', status='error', verified=False, code='handoff_changed',
                reason='The summary request stopped or its source changed. The existing draft was kept; nothing was sent.')
        entry = self._acquire(owner, create=True)
        if entry is None:
            return self._base('create', status='error', verified=False, code='draft_busy',
                reason='The WhatsApp draft is busy. The summary was not copied; nothing was sent.')
        try:
            version = (entry.preview_id, entry.revision)
            same_version = version == expected_version or expected_version is None and entry.revision == 0
            if cancelled.is_set() or not same_version or not still_current():
                return self._base('create', status='error', verified=False, code='handoff_changed',
                    reason='The selected email or WhatsApp draft changed while preparing the summary. The existing draft was kept; nothing was sent.')
            entry.text, entry.recipient = text, scratch.recipient
            entry.query, entry.lookup, entry.waiting = scratch.query, scratch.lookup, scratch.waiting
            entry.resolver, entry.ambiguity_request = scratch.resolver, scratch.ambiguity_request
            entry.attachment_mode, entry.attachment = False, None
            entry.reviewed_request, entry.reviewed_revision = '', -1
            entry.send_result, entry.operation_id, entry.followup = None, '', True
            entry.revision += 1
            return self._view(entry, owner, 'create')
        finally:
            entry.lock.release()

    def pause_followup(self, owner, *, invalidate_review=False):
        entry = self._acquire(owner)
        if entry is not None:
            try:
                entry.followup = False
                if invalidate_review:
                    entry.reviewed_request, entry.reviewed_revision = '', -1
            finally: entry.lock.release()

    def send(self, *, owner, request_id, goal, input_source=''):
        def blocked(reason):
            return {'operation': 'reviewed_send', 'status': 'requested', 'verified': False,
                'clarification_required': True, 'reason': reason, 'code': 'review_required'}
        if not self.sender and not self.attachment_sender:
            return blocked(SEND_DISABLED)
        if not explicit_send(goal) or not request_id or input_source not in {'user_audio', 'terminal', 'gui', 'gui_text', 'text'}:
            return blocked('Review the draft, then explicitly say “Send it”.')
        entry = self._acquire(owner)
        if entry is None:
            return blocked('There is no available draft in this conversation. Create and review one first.')
        try:
            if entry.attachment_mode and not self.attachment_sender:
                return {**blocked(ATTACHMENT_SEND_DISABLED), 'code': 'attachment_sending_disabled'}
            if not entry.attachment_mode and not self.sender:
                return blocked(SEND_DISABLED)
            if not entry.followup and not re.search(r'\bwhatsapp\b', goal, re.I):
                return blocked('This conversation moved on from WhatsApp. Show my WhatsApp draft first, then say “Send it”.')
            if entry.send_result is not None:
                return dict(entry.send_result)  # Same revision is never submitted twice.
            if (entry.waiting != 'ready' or entry.reviewed_revision != entry.revision
                    or not entry.reviewed_request or entry.reviewed_request == request_id):
                return blocked('Show and review the current draft first, then say “Send it” in a new message.')
            entry.operation_id = uuid.uuid4().hex
            entry.reviewed_request, entry.reviewed_revision = '', -1
            # Store uncertainty BEFORE leaving Python. Cancellation of the async
            # caller cannot cancel this worker or authorize another submission.
            entry.send_result = {'operation': 'reviewed_send', 'status': 'error', 'verified': False,
                'delivery_verified': False, 'code': 'outcome_unknown'}
            if entry.attachment_mode: entry.send_result['attachment'] = True
            try:
                result = (self.attachment_sender(entry.recipient['ref'], dict(entry.attachment), entry.text or '', entry.operation_id)
                    if entry.attachment_mode else self.sender(entry.recipient['ref'], entry.text, entry.operation_id))
            except Exception:
                return dict(entry.send_result)
            entry.send_result = result
            if result.get('code') not in {'accepted', 'outcome_unknown', 'conflict'}:
                # Definitive preflight failures are safe to retry only after a fresh preview.
                entry.send_result = None
            return result
        finally:
            entry.lock.release()

    def followup_arguments(self, owner, goal):
        entry = self._acquire(owner)
        if entry is None:
            return None
        try:
            text = goal.strip()
            if entry.attachment_mode:
                caption = re.fullmatch(r'(?:change|replace|edit|update)\s+(?:(?:the|my|this)\s+)?caption\s+(?:to say|to|with)\s*:?\s*([\s\S]+)', text, re.I)
                if caption:
                    return {'attachment_args': {'action': 'edit', 'caption': caption[1]}}
                if re.fullmatch(r'(?:remove|clear)(?:\s+the)?\s+caption[.!]?', text, re.I):
                    return {'attachment_args': {'action': 'edit', 'caption': ''}}
                if entry.followup and entry.waiting == 'attachment':
                    path = text.strip('"\'')
                    if re.match(r'^(?:[a-z]:[\\/]|/)', path, re.I):
                        return {'attachment_args': {'action': 'edit', 'path': path}}
            if re.fullmatch(r'(?:please\s+)?(?:cancel|discard|delete)(?:\s+(?:it|that|the|my|this|whatsapp|message|attachment|draft))*[.!]?', text, re.I):
                return {'action': 'cancel'}
            if re.fullmatch(r'(?:show|read)(?:\s+me)?\s+(?:(?:the|my|this|whatsapp|attachment)\s+)*draft[.!]?', text, re.I):
                return {'action': 'show'}
            replacement = re.fullmatch(r'(?:change|replace|edit|update)\s+(?:(?:the|my|this)\s+)?(?:message|draft|text|it)\s+(?:to say|to|with)\s*:?\s*([\s\S]+)', text, re.I)
            if replacement:
                return {'action': 'edit', 'text': replacement[1]}
            send_request = re.match(r'^(?:please\s+)?(?:send|deliver|post)\b', text, re.I)
            send_this = re.fullmatch(r'(?:please\s+)?(?:send|deliver|post)\s+'
                r'(?:it|that|this|(?:the|my|this)\s+(?:whatsapp\s+)?(?:draft|message))'
                r'(?:\s+now)?[.!]?', text, re.I)
            if send_request and (send_this or re.search(r'\bwhatsapp\b', text, re.I)):
                if entry.attachment_mode and not self.attachment_sender:
                    return {'attachment_sending_disabled': True}
                if (self.attachment_sender if entry.attachment_mode else self.sender):
                    if not entry.followup and not re.search(r'\bwhatsapp\b', text, re.I):
                        return None
                    return {'send_reviewed': True} if explicit_send(goal) else {'review_before_send': True}
                return {'sending_disabled': True}
            if not entry.followup:
                return None
            if entry.waiting == 'recipient':
                args = entry.resolver.followup_arguments(owner, goal)
                if args is not None:
                    return ({'action': 'choose', 'choice': args['choice']} if 'choice' in args
                            else {'action': 'edit', 'recipient': args['name']})
            elif entry.waiting == 'text':
                # The short-lived resolver already has conservative name/topic
                # handling. Text replies can be longer; questions/new actions
                # remain with the planner, which gets the active-draft context.
                if valid_text(goal) and not re.match(r'^(?:what|who|when|why|how|open|play|pause|find|search|show|read|cancel|draft|prepare|compose|start|make|send|deliver|post)\b', text, re.I):
                    return {'action': 'edit', 'text': goal}
            entry.followup = False
            return None
        finally:
            entry.lock.release()

    def context(self, owner):
        entry = self._acquire(owner)
        if entry is None:
            return ''
        try:
            if entry.attachment_mode:
                return ('A local WhatsApp ATTACHMENT draft exists in THIS conversation. '
                    'Use whatsapp_prepare_attachment for file/caption/recipient changes, show or cancel. '
                    'Only a later explicit Send it after the checked preview may use whatsapp_send_draft. '
                    'Never use browser/desktop workarounds.')
            return ('A temporary WhatsApp draft exists in THIS conversation only. '
                f'Stage: {entry.waiting}. Use whatsapp_draft for explicit edits/show/cancel or replies '
                'to its pending recipient/text question. Preserve dictated text exactly. '
                'Drafts are inside Jarvis. Only a later explicit “Send it” can use whatsapp_send_draft; '
                'edits must be previewed again. An unrelated request is a new topic.')
        finally:
            entry.lock.release()


def draft_reply(result):
    if result.get('status') != 'success' or not result.get('verified'):
        if result.get('reason'):
            return result['reason']
        if result.get('stage') == 'recipient':
            lookup = result.get('recipient_lookup', {})
            if lookup.get('code') in {'invalid_query', 'no_pending_choice'}:
                return 'Who should this WhatsApp draft be for?'
            return lookup_reply(lookup)
        if result.get('stage') == 'text':
            return f'What should the draft to "{result["recipient"]["name"]}" say?'
        return 'The WhatsApp draft could not be verified. Nothing was sent.'
    if result.get('action') == 'cancel':
        if result.get('previous_submission') == 'accepted':
            return 'Local draft cleared. The message was already submitted to WhatsApp; this does not unsend it.'
        if result.get('previous_submission') in {'outcome_unknown', 'conflict'}:
            return 'Local draft cleared. The earlier send outcome is still uncertain; check WhatsApp before sending another copy.'
        return 'Draft cancelled in Jarvis. Nothing was sent.' if result.get('cancelled') else 'There is no active draft in this Jarvis conversation.'
    if result.get('stage') == 'submission':
        return send_reply(result['submission'])
    draft = result['draft']
    if result.get('action') in {'resume', 'narrow'}:
        name = draft['recipient']['name']
        intro = (f'We were working on your WhatsApp draft for {name}.'
                 if result['action'] == 'resume' else f'Here’s the shorter draft for {name}.')
        return f'{intro} It’s ready for review.\n\n{draft["text"]}'
    if draft.get('attachment'):
        attachment = draft['attachment']
        return (f'Attachment draft only — not uploaded or sent.\nTo: {draft["recipient"]["name"]} ({draft["recipient"]["kind"]})\n'
            f'File: {attachment["name"]}\nPath: {attachment["path"]}\n'
            f'Type (from filename): {attachment["mime_type"]}\nSize: {attachment["size_bytes"]} bytes\n'
            f'Caption: {draft["text"] or "(none)"}\n'
            + ('Review this attachment, then say “Send it” in a new message.' if result.get('sending_enabled') else 'Attachment sending is not enabled yet.'))
    reply = (f'Draft only — not sent.\nTo: {draft["recipient"]["name"]} ({draft["recipient"]["kind"]})\n'
             f'Message:\n{draft["text"]}')
    context = result.get('reply_context', {})
    if context.get('history_limited') or context.get('text_shortened'):
        reply += '\nNote: the recent message context was limited or shortened.'
    return reply


whatsapp_drafts = WhatsAppDrafts(sender=send_draft, attachment_sender=send_attachment)
