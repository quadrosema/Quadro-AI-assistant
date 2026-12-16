"""Bounded Gmail GET-only access and temporary, conversation-owned selections."""
import base64
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import Message
from html.parser import HTMLParser
import json
import re
import threading
import time
import unicodedata
import uuid

from core.gmail_auth import (CredentialStore, GmailAuthError, READ_SCOPE,
    http_client, normalized_scopes, valid_record)

API = 'https://gmail.googleapis.com/gmail/v1/users/me'
ID = re.compile(r'[a-fA-F0-9]{1,64}')


def clean(value, limit):
    if not isinstance(value, str): return ''
    return ''.join(c for c in value if c in '\n\t' or unicodedata.category(c) not in {'Cc', 'Cf'})[:limit]


def failure(code, reason):
    return {'operation': 'gmail_read', 'status': 'requested' if code == 'choose_email' else 'error', 'verified': False,
        'read_only': True, 'code': code, 'reason': reason,
        **({'clarification_required': True} if code == 'choose_email' else {})}


def request_text(goal):
    """Remove one pasted instruction quote without rewriting its message payload."""
    if not isinstance(goal, str): return goal
    text = goal.strip()
    pairs = {'"': '"', '“': '”', '‘': '’'}
    if text[:1] in pairs:
        opening = text[0]
        candidate = text[1:].lstrip()
        if re.match(r'(?:please\s+)?(?:forward|draft|prepare|compose|write|read|show|list|find|search|summari[sz]e|latest|last|recent)\b', candidate, re.I):
            text = candidate[:-1].rstrip() if candidate.endswith(pairs[opening]) else candidate
    return text


def simple_read_request(goal):
    """Parse basic human list/selection commands; complex searches keep their planner."""
    goal = request_text(goal)
    if not isinstance(goal, str): return None
    counts = 'one two three four five six seven eight nine ten'.split()
    number = r'(?:\d{1,2}|' + '|'.join(counts) + ')'
    mail = r'(?:(?:gmail\s+)?emails?|gmails?|messages?|inbox|mailbox)'
    listing = re.fullmatch(r'\s*(?:please\s+)?(?:(?:show|list|get|give|read)(?:\s+me)?\s+)?'
        r'(?:(?:my|the)\s+)?(?:(latest|last|recent)\s+)?(' + number + r')?\s*'
        r'(?:unread\s+)?(' + mail + r')?[.!?]?\s*', goal, re.I)
    # "Read this/the email" keeps the selected message; only a recency/count
    # request turns read into a fresh list.
    selected_read = re.match(r'^\s*(?:please\s+)?read\b', goal, re.I) and listing and not (listing[1] or listing[2])
    if listing and not selected_read and (listing[1] or listing[3]) and (listing[3] or listing[2]):
        value = listing[2]
        if value: limit = int(value) if value.isdigit() else counts.index(value.lower()) + 1
        else: limit = 1 if listing[3] and re.fullmatch(r'(?:gmail\s+)?email|gmail|message', listing[3], re.I) else 5
        return {'action': 'search', 'query': '', 'choice': None, 'limit': limit}
    selected = re.fullmatch(r'\s*(?:please\s+)?(?:(read|summari[sz]e|summary\s+of)\s+)?'
        r'(?:(?:the|my|this|that|selected|current)\s+)?'
        r'(?:(?:gmail\s+)?(?:email|message|result|number)\s*(?:number\s*)?#?\s*)?'
        r'(\d{1,2}|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|it|email|message)'
        r'(?:\s+(?:one|email|message))?[.!?]?\s*', goal, re.I)
    if selected:
        return {'action': 'summarize' if selected[1] and selected[1].lower() != 'read' else 'read',
            'query': '', 'choice': ordinal(goal), 'limit': 5}
    return None


def explicit_request(goal):
    # File paths and URLs are data, not a user's request to access a mailbox.
    # In particular a folder named gmail-read must not hijack file/WhatsApp work.
    goal = request_text(goal)
    if isinstance(goal, str): goal = re.sub(r'https?://\S+|[a-zA-Z]:[\\/][^\r\n]*', ' ', goal)
    return bool(isinstance(goal, str) and re.search(r'\b(?:gmails?|emails?|inbox|mailbox)\b', goal, re.I)
        and re.search(r'\b(?:read|show|list|find|search|summari[sz]e|summary|latest|last|recent|unread)\b', goal, re.I)
        and not re.match(r'^\s*(?:send|draft|reply|forward|delete|mark)\b', goal, re.I))


def ordinal(goal):
    goal = request_text(goal)
    match = re.search(r'\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\b', goal, re.I)
    if match:
        return 'first second third fourth fifth sixth seventh eighth ninth tenth'.split().index(match[0].lower()) + 1
    match = re.search(r'\b(?:email|message|result|number|read|summari[sz]e)\s*(?:#\s*)?(\d{1,2})\b', goal, re.I)
    if not match: match = re.fullmatch(r'\s*(\d{1,2})[.!?]?\s*', goal)
    return int(match[1]) if match else None


def reply_request(goal):
    if not isinstance(goal, str): return False
    prefix = re.split(r'\b(?:saying|to say)\b|:', goal, maxsplit=1, flags=re.I)[0]
    return bool(re.search(r'\b(?:draft|prepare|compose|write)\b', prefix, re.I)
        and re.search(r'\b(?:reply|response)\b', prefix, re.I)
        and not re.search(r'\b(?:whatsapp|telegram|slack|discord)\b', prefix, re.I)
        and not re.match(r'^\s*(?:send|forward|delete)\b', prefix, re.I))


def reply_selection(goal):
    prefix = re.split(r'\b(?:saying|to say|that says|telling)\b|:', goal, maxsplit=1, flags=re.I)[0]
    match = re.search(r'\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+(?:email|message|result|one)\b'
        r'|\b(?:email|message|result|number)\s*(?:number\s*)?#?\s*\d{1,2}\b', prefix, re.I)
    return match[0] if match else ''


def followup_request(goal):
    goal = request_text(goal)
    if not isinstance(goal, str) or re.search(r'\b(?:whatsapp|spotify|file|notepad|news)\b', goal, re.I): return False
    if re.match(r'^\s*(?:send|draft|reply|forward|delete|mark)\b', goal, re.I): return False
    short_choice = re.fullmatch(r'\s*(?:(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)'
        r'(?:\s+(?:one|email|message))?|(?:number\s+)?\d{1,2})[.!?]?\s*', goal, re.I)
    return bool(simple_read_request(goal) or short_choice or re.search(r'\b(?:read|summari[sz]e|summary)\b', goal, re.I)
        and (ordinal(goal) is not None or re.search(r'\b(?:it|that|this|selected|those|them|email|message)\b', goal, re.I)))


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.fragments = []
    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'head', 'template'}: self.hidden += 1
        if not self.hidden and tag in {'p', 'br', 'div', 'li', 'tr'}: self.fragments.append('\n')
    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'head', 'template'}: self.hidden = max(0, self.hidden - 1)
    def handle_data(self, data):
        if not self.hidden: self.fragments.append(data)


def body_text(payload):
    """No attachment endpoint, image fetch, HTML execution or external resources."""
    visited = 0
    shortened = False
    def extract(part, depth=0):
        nonlocal visited, shortened
        visited += 1
        if depth > 12 or visited > 150:
            shortened = True; return ''
        if not isinstance(part, dict): raise ValueError('mime_shape')
        if part.get('filename'): return ''
        mime = str(part.get('mimeType', '')).lower()
        children = part.get('parts', [])
        if not isinstance(children, list): raise ValueError('mime_parts')
        if mime.startswith('multipart/'):
            if mime == 'multipart/alternative':
                preferred = sorted(children, key=lambda p: p.get('mimeType') != 'text/plain' if isinstance(p, dict) else True)
                for child in preferred:
                    text = extract(child, depth + 1)
                    if text.strip(): return text
                return ''
            return '\n'.join(extract(p, depth + 1) for p in children[:150])
        if mime not in {'text/plain', 'text/html'}: return ''
        body = part.get('body', {})
        if not isinstance(body, dict): raise ValueError('mime_body')
        encoded = body.get('data', '')
        if not encoded:
            if body.get('attachmentId'): shortened = True
            return ''
        if not isinstance(encoded, str) or len(encoded) > 1_000_000: raise ValueError('body_size')
        decoded = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
        content_type = next((h.get('value', '') for h in part.get('headers', [])
            if isinstance(h, dict) and str(h.get('name', '')).lower() == 'content-type'), '')
        header = Message(); header['content-type'] = content_type
        try: text = decoded.decode(header.get_content_charset() or 'utf-8', errors='replace')
        except LookupError: text = decoded.decode('utf-8', errors='replace')
        if mime == 'text/html':
            parser = TextHTML(); parser.feed(text); text = ''.join(parser.fragments)
        if len(text) > 8000: shortened = True
        return clean(text, 8000)
    text = extract(payload)
    if len(text) > 8000: shortened = True
    return text[:8000].strip(), shortened


def message_metadata(data, expected_id):
    if not isinstance(data, dict) or data.get('id') != expected_id: raise ValueError('message_id')
    payload = data.get('payload', {})
    if not isinstance(payload, dict) or not isinstance(payload.get('headers', []), list): raise ValueError('headers')
    headers = {}
    for h in payload.get('headers', [])[:100]:
        if not isinstance(h, dict): continue
        name = str(h.get('name', '')).lower()
        if name in {'from', 'to', 'subject', 'date', 'reply-to'} and name not in headers:
            value = clean(h.get('value'), 1000)
            try: value = str(make_header(decode_header(value)))
            except (ValueError, LookupError, UnicodeError): pass
            headers[name] = clean(value, 500).replace('\n', ' ').replace('\t', ' ')
    # Gmail receipt time and the sender's header date are deliberately separate.
    received = ''
    try:
        stamp = int(data.get('internalDate', '')) / 1000
        received = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError, OSError): pass
    labels = data.get('labelIds', [])
    if not isinstance(labels, list): raise ValueError('labels')
    recipient_headers = [h for h in payload.get('headers', []) if isinstance(h, dict)
        and str(h.get('name', '')).lower() in {'from', 'reply-to'}]
    reply_problem = (len(payload.get('headers', [])) > 100
        or sum(str(h.get('name', '')).lower() == 'from' for h in recipient_headers) != 1
        or sum(str(h.get('name', '')).lower() == 'reply-to' for h in recipient_headers) > 1
        or any(not isinstance(h.get('value'), str) or len(h['value']) > 500
            or any(unicodedata.category(c) in {'Cc', 'Cf'} for c in h['value']) for h in recipient_headers))
    anchors = {}
    for h in payload.get('headers', []):
        if not isinstance(h, dict): continue
        key = str(h.get('name', '')).lower()
        if key in {'message-id', 'references'}:
            value = h.get('value')
            if key in anchors or not isinstance(value, str) or len(value) > 4000 or any(unicodedata.category(c) in {'Cc', 'Cf'} for c in value):
                anchors[key] = None
            else: anchors[key] = value
    return {'id': expected_id, 'sender': headers.get('from', '(sender unavailable)'),
        'subject': headers.get('subject', '(no subject)'), 'to': headers.get('to', ''),
        'date_header': headers.get('date', ''), 'received_at': received, 'unread': 'UNREAD' in labels,
        'reply_to': headers.get('reply-to'), 'reply_header_problem': reply_problem,
        'thread_id': data.get('threadId'), 'rfc_message_id': anchors.get('message-id'), 'references': anchors.get('references')}


class GmailAPI:
    """All mailbox routes are fixed, all requests GET, account always 'me'."""
    def __init__(self, client, record, *, deadline=None):
        self.client, self.record = client, record
        self.deadline = deadline if deadline is not None else time.monotonic() + 22
        if READ_SCOPE not in normalized_scopes(record.get('scope')):
            raise GmailAuthError('read_permission_required', 'Gmail reading needs consent. Run tools/link_gmail.py --read-only manually first.')

    def get(self, path, params=None, *, max_bytes=65536):
        if path not in {'/profile', '/messages'} and not re.fullmatch(
                r'/messages/[a-fA-F0-9]{1,64}(?:/attachments/[A-Za-z0-9_-]{1,2048})?', path):
            raise ValueError('unsupported_route')
        remaining = self.deadline - time.monotonic()
        if remaining < 0.2: raise GmailAuthError('deadline', 'The Gmail read timed out. Ask again; no mailbox changes were made.')
        with self.client.stream('GET', API + path, params=params,
                headers={'Authorization': 'Bearer ' + self.record['access_token']}, timeout=min(6, remaining)) as response:
            if response.status_code != 200:
                code, reason = {
                    401: ('reauthorization_required', 'Google authorization expired. Run tools/link_gmail.py --read-only again.'),
                    403: ('api_or_permission_denied', 'Google denied Gmail access. Enable Gmail API in this OAuth project and check your read-only consent/test-user settings.'),
                    404: ('message_unavailable', 'This email is no longer available. Search again to refresh the selection.'),
                    429: ('rate_limited', 'Gmail rate limit reached. Try later; no automatic retry was made.'),
                }.get(response.status_code, ('read_unavailable', 'Gmail could not be read. Try again later.'))
                raise GmailAuthError(code, reason)
            chunks, length = [], 0
            for chunk in response.iter_bytes():
                length += len(chunk)
                if length > max_bytes: raise GmailAuthError('message_too_large', 'This email exceeds the current reader size limit; attachments were not downloaded.')
                if time.monotonic() >= self.deadline: raise GmailAuthError('deadline', 'The Gmail read timed out. Ask again.')
                chunks.append(chunk)
        data = json.loads(b''.join(chunks))
        if not isinstance(data, dict): raise ValueError('response_shape')
        return data

    def profile(self):
        data = self.get('/profile', {'fields': 'emailAddress'})
        if not isinstance(data.get('emailAddress'), str) or data['emailAddress'].casefold() != self.record['account']['email'].casefold():
            raise GmailAuthError('account_changed', 'The Gmail mailbox identity did not match the linked Google account. Relink manually.')
        return True

    def search(self, query, limit):
        if (not isinstance(query, str) or len(query) > 500 or type(limit) is not int or not 1 <= limit <= 10
                or any(unicodedata.category(c) in {'Cc', 'Cf'} for c in query)): raise ValueError('search_request')
        data = self.get('/messages', {'q': query or 'in:inbox', 'maxResults': limit, 'includeSpamTrash': 'false',
            'fields': 'messages(id),nextPageToken'})
        refs = data.get('messages', [])
        if not isinstance(refs, list) or len(refs) > limit: raise ValueError('search_results')
        ids = [m.get('id') if isinstance(m, dict) else None for m in refs]
        if any(not isinstance(i, str) or not ID.fullmatch(i) for i in ids) or len(ids) != len(set(ids)):
            raise ValueError('search_ids')
        items, failed = [], 0
        for mid in ids:
            try:
                item = self.get('/messages/' + mid, {'format': 'metadata',
                    'metadataHeaders': ['From', 'To', 'Subject', 'Date'],
                    'fields': 'id,internalDate,labelIds,payload(headers)'})
                items.append(message_metadata(item, mid))
            except GmailAuthError as error:
                if error.code not in {'message_unavailable', 'deadline'}: raise
                failed += 1
        return {'items': items, 'has_more': bool(data.get('nextPageToken')), 'unavailable': failed}

    def read(self, mid):
        if not isinstance(mid, str) or not ID.fullmatch(mid): raise ValueError('message_id')
        data = self.get('/messages/' + mid, {'format': 'full',
            'fields': 'id,threadId,internalDate,labelIds,payload'}, max_bytes=2_000_000)
        item = message_metadata(data, mid)
        text, shortened = body_text(data.get('payload', {}))
        return {**item, 'text': text, 'shortened': shortened}


@contextmanager
def mailbox():
    store = CredentialStore()
    with store.locked():
        with http_client() as client:
            record = valid_record(client, store)
            yield GmailAPI(client, record)


class GmailReads:
    def __init__(self, opener=mailbox, *, now=time.monotonic):
        self.opener, self.now = opener, now
        self.entries, self.lock = OrderedDict(), threading.Lock()

    def forget(self, owner):
        with self.lock: self.entries.pop(owner, None)

    def attachment_selection(self, owner, goal='', *, select=False):
        """Email numbers only; an attachment's ordinal must never select an email."""
        with self.lock:
            entry = self.entries.get(owner)
            if not entry or entry['expires'] <= self.now() or entry.get('busy'): return None
            match = re.search(r'\b(?:email|message)\s*#?\s*(\d{1,2})\b', goal, re.I)
            if match:
                number = int(match[1])
                if not 1 <= number <= len(entry['items']): return None
                mid = entry['items'][number - 1]['id']
                if select: entry['selected'] = mid
            else: mid = entry['selected']
            if not mid: return None
            return {'id': mid, 'sub': entry['sub'], 'generation': entry['generation']}

    def has_context(self, owner):
        with self.lock:
            entry = self.entries.get(owner)
            return bool(entry and entry['expires'] > self.now() and (entry['items'] or entry['selected']))

    def route_requested(self, owner, goal):
        return explicit_request(goal) or self.has_context(owner) and followup_request(goal)

    def observe(self, owner, goal, *, preserve=False):
        # A bare number must not resolve an old Gmail list after a WhatsApp or
        # Spotify task has become the active conversation topic.
        if not preserve and not explicit_request(goal) and not followup_request(goal): self.forget(owner)

    def execute(self, *, action='read', query='', choice=None, owner='', goal='', _reply=False, _selection_goal=None):
        goal = request_text(goal)
        if (not owner or action not in {'read', 'summarize'} or not isinstance(query, str)
                or choice is not None and (type(choice) is not int or not 1 <= choice <= 10)):
            return failure('invalid_request', 'Search Gmail, then choose one displayed email to read or summarize.')
        if not (reply_request(goal) if _reply else self.route_requested(owner, goal)):
            return failure('not_requested', 'Ask directly to search, read or summarize Gmail emails.')
        if not _reply and not (re.search(r'\b(?:read|summari[sz]e|summary)\b', goal, re.I) or ordinal(goal) is not None):
            return failure('not_requested', 'Choose a listed Gmail email to read or summarize.')
        if action == 'summarize' and not re.search(r'\b(?:summari[sz]e|summary)\b', goal, re.I):
            return failure('not_requested', 'Ask to summarize the selected Gmail email.')
        selection_goal = _selection_goal if _selection_goal is not None else (reply_selection(goal) if _reply else goal)
        if re.search(r'\b(?:those|them|these|all)\b', selection_goal, re.I):
            return failure('choose_email', 'This reader handles one email at a time. Which displayed email number do you mean?')
        with self.lock:
            for key in list(self.entries):
                if self.entries[key]['expires'] <= self.now() and not self.entries[key].get('busy'): self.entries.pop(key)
            entry = self.entries.get(owner)
            if entry and entry.get('busy'): return failure('busy', 'A Gmail read is still in progress in this chat.')
            if not entry:
                if len(self.entries) >= 64:
                    removable = next((k for k, v in self.entries.items() if not v.get('busy')), None)
                    if removable is None: return failure('busy', 'Gmail reading is busy. Ask again shortly.')
                    self.entries.pop(removable)
                entry = {'items': [], 'selected': None, 'sub': None, 'expires': self.now() + 600, 'generation': uuid.uuid4().hex}
                self.entries[owner] = entry
            entry['busy'] = True
        try:
            wanted = ordinal(selection_goal)
            if choice is not None and choice != wanted:
                return failure('choose_email', 'Which displayed email number should I read?')
            choice = wanted if wanted is not None else choice
            if query: return failure('choose_email', 'Search Gmail first, then choose one result to read.')
            if not entry['items']:
                return failure('choose_email', 'Which email? Search Gmail in this chat first, then choose its number.')
            if choice is not None:
                if not 1 <= choice <= len(entry['items']): return failure('choose_email', 'Choose one of the email numbers displayed in this chat.')
                mid = entry['items'][choice - 1]['id']
            else:
                mid = entry['selected']
                if not mid:
                    return failure('choose_email', 'Which displayed email number should I read?')
            # A failed new read must not leave the previous email as the referent
            # of a later "summarize it".
            entry['selected'] = None
            with self.opener() as api:
                if api.record['account']['sub'] != entry['sub']:
                    entry.update(items=[], selected=None, sub=None)
                    return failure('account_changed', 'The Gmail account changed. Search again in this chat before choosing an email.')
                item = api.read(mid)
            entry['selected'] = mid
            return {'operation': 'gmail_read', 'status': 'success', 'verified': True, 'read_only': True,
                'action': action, 'message': item,
                **({'account': {k: api.record['account'][k] for k in ('sub', 'email')}} if _reply else {})}
        except GmailAuthError as error:
            return failure(error.code, str(error))
        except Exception:
            return failure('read_unavailable', 'The Gmail email could not be read safely. No mailbox changes were made.')
        finally:
            with self.lock: entry.update(busy=False, expires=self.now() + 600)

    def search(self, query='', limit=5, *, owner='', goal=''):
        # Search has its own bounded result snapshot; body reads use only this snapshot.
        if not owner or not (explicit_request(goal) or self.has_context(owner) and followup_request(goal)
                and (simple_read_request(goal) or {}).get('action') == 'search'):
            return failure('not_requested', 'Ask directly to search Gmail emails.')
        with self.lock:
            if owner in self.entries and self.entries[owner].get('busy'):
                return failure('busy', 'A Gmail read is still in progress in this chat.')
            if owner not in self.entries and len(self.entries) >= 64:
                removable = next((k for k, v in self.entries.items() if not v.get('busy')), None)
                if removable is None: return failure('busy', 'Gmail reading is busy.')
                self.entries.pop(removable)
            entry = {'items': [], 'selected': None, 'sub': None, 'expires': self.now() + 600, 'busy': True, 'generation': uuid.uuid4().hex}
            self.entries[owner] = entry
        try:
            with self.opener() as api:
                result = api.search(query, limit)
                entry.update(items=result['items'], sub=api.record['account']['sub'])
            if not result['items'] and result['unavailable']:
                return failure('read_unavailable', 'Matching emails could not be retrieved. Search again.')
            return {'operation': 'gmail_read', 'status': 'success', 'verified': True, 'read_only': True,
                'action': 'search', 'query': query or 'in:inbox', **result}
        except GmailAuthError as error: return failure(error.code, str(error))
        except Exception: return failure('read_unavailable', 'The Gmail search could not be completed. No mailbox changes were made.')
        finally:
            with self.lock: entry.update(busy=False, expires=self.now() + 600)


def reading_reply(result):
    if not result.get('verified'): return result.get('reason', 'Gmail could not be read.')
    if result['action'] == 'search':
        lines = [f"Gmail — {len(result['items'])} matching emails (newest first):"]
        for number, item in enumerate(result['items'], 1):
            stamp = item['received_at'] or item['date_header'] or 'date unavailable'
            lines.append(f"{number}. {item['sender'][:100]} — {item['subject'][:150]} · {stamp}" + (' [unread]' if item['unread'] else ''))
        if not result['items']: lines = ['No emails matched this Gmail search.']
        if result.get('has_more'): lines.append('More results exist; this is a limited selection.')
        if result.get('unavailable'): lines.append('Some matching emails could not be retrieved.')
        return '\n'.join(lines)
    item = result['message']
    text = result.get('summary') or item['text'][:3000] or '[No readable inline text; attachments were not opened.]'
    reply = f"From: {item['sender']}\nSubject: {item['subject']}\n\n{text}"
    if result.get('summary_failed'): reply += '\nSummary unavailable; showing retrieved text instead.'
    if item['shortened'] or len(item['text']) > 3000 and not result.get('summary'):
        reply += '\nSome email text was unavailable or shortened.'
    return reply


gmail_reads = GmailReads()
