"""Scoped recent-message reads. No media downloads, UI actions or replies."""
from collections import OrderedDict
from datetime import datetime
import json
import re
import threading
import time

import httpx
from core.whatsapp_connection import ENDPOINT, endpoint
from core.whatsapp_lookup import ChatLookup, choice_from_reply, find_chats, lookup_reply


def read_requested(goal):
    return bool(isinstance(goal, str) and not re.match(r'^\s*(?:draft|send|reply|forward|delete|write)\b', goal, re.I)
        and re.search(r'\b(?:read|summari[sz]e|summary|show|said|say|sent|wrote)\b', goal, re.I)
        and re.search(r'\b(?:whatsapp|messages?|chat|those|them|said|say)\b', goal, re.I))


def failure(code, reason):
    return {'operation': 'message_read', 'status': 'error', 'verified': False, 'read_only': True,
            'code': code, 'reason': reason, 'messages': []}


def read_messages(ref, limit, path=ENDPOINT, *, client=None, unread_only=False):
    if (not isinstance(ref, str) or not re.fullmatch('[a-f0-9]{24}', ref) or type(limit) is not int
            or not 1 <= limit <= 20 or type(unread_only) is not bool):
        return failure('invalid_request', 'Choose between 1 and 20 recent messages from one WhatsApp chat.')
    try:
        port, instance, token = endpoint(path)
        def request(transport):
            return transport.post(f'http://127.0.0.1:{port}/messages/recent',
                headers={'Authorization': 'Bearer ' + token},
                json={'ref': ref, 'limit': limit, **({'unread_only': True} if unread_only else {})})
        if client is None:
            with httpx.Client(timeout=httpx.Timeout(12, connect=1.5), follow_redirects=False, trust_env=False) as owned:
                response = request(owned)
        else:
            response = request(client)
        if response.status_code == 404:
            return failure('upgrade_required', 'Quit and reopen the WhatsApp connection panel to load message reading.')
        if response.status_code != 200 or len(response.content) > 32768:
            raise ValueError('invalid_read')
        data = response.json()
        codes = {'', 'invalid_request', 'busy', 'stale_recipient', 'not_connected', 'upgrade_required',
                 'connection_changed', 'invalid_messages', 'read_failed', 'unread_changed',
                 'unread_boundary_unavailable', 'unread_count_unavailable'}
        if (data.get('protocol') != 1 or data.get('instance') != instance or data.get('operation') != 'message_read'
                or data.get('read_only') is not True or data.get('code') not in codes
                or data.get('status') not in {'success', 'error'} or data.get('verified') is not (data['status'] == 'success')):
            raise ValueError('invalid_read')
        if data['status'] == 'error':
            reasons = {'stale_recipient': 'The WhatsApp session changed or this chat reference expired. Tell me the chat name again.',
                'not_connected': 'WhatsApp is not connected. Reconnect in its connection panel, then ask again.',
                'busy': 'WhatsApp is still handling another request. Ask again when it finishes.',
                'upgrade_required': 'Quit and reopen the WhatsApp connection panel to load message reading.',
                'unread_changed': 'The unread count or latest-message anchor changed during retrieval. Ask again; I did not summarize a stale selection.',
                'unread_boundary_unavailable': 'The linked session could not establish the unread message selection. No older messages were substituted; try again after it syncs.',
                'unread_count_unavailable': 'An unread count is unavailable for this chat. I cannot identify its unread messages.'}
            return failure(data['code'], reasons.get(data['code'], 'The requested WhatsApp messages could not be read.'))
        messages = data.get('messages')
        if (data['code'] or not isinstance(messages, list) or len(messages) > limit
                or type(data.get('history_limited')) is not bool or data.get('requested_limit') != limit
                or data.get('scope') != ('unread_available' if unread_only else 'recent_available')):
            raise ValueError('invalid_read')
        if unread_only:
            count = data.get('unread_count')
            if (not (count is None or type(count) is int and 0 <= count <= 2**53 - 1)
                    or data.get('selection_method') != 'unread_count_tail'
                    or len(messages) > min(limit, count or 0)
                    or (count or 0) > len(messages) and not data['history_limited']):
                raise ValueError('invalid_unread_read')
        cleaned = []
        for m in messages:
            if (not isinstance(m, dict) or not isinstance(m.get('text'), str) or len(m['text']) > 3000
                    or type(m.get('from_me')) is not bool or type(m.get('truncated')) is not bool
                    or not isinstance(m.get('type'), str) or not re.fullmatch('[a-z_]{1,20}', m['type'])
                    or not (m.get('timestamp') is None or (type(m['timestamp']) is int and 0 <= m['timestamp'] <= 2**53 - 1))):
                raise ValueError('invalid_message')
            if unread_only and m['from_me']:
                raise ValueError('outgoing_in_unread')
            cleaned.append({k: m[k] for k in ('text', 'from_me', 'timestamp', 'type', 'truncated')})
        if len(json.dumps(cleaned, ensure_ascii=False, separators=(',', ':'))) > 4400:
            raise ValueError('too_large')
        return {'operation': 'message_read', 'status': 'success', 'verified': True, 'read_only': True,
                'code': '', 'messages': cleaned, 'history_limited': data['history_limited'],
                'requested_limit': limit, 'scope': data['scope'], **({'unread_count': data['unread_count'],
                    'selection_method': data['selection_method']} if unread_only else {})}
    except FileNotFoundError:
        return failure('not_running', 'Open the WhatsApp connection panel, connect, then ask again.')
    except Exception:
        return failure('read_unavailable', 'The requested WhatsApp messages could not be verified. Check the connection panel.')


class WhatsAppReads:
    def __init__(self, lookup=find_chats, reader=read_messages, *, now=time.monotonic, request_check=read_requested):
        self.lookup, self.reader, self.now = lookup, reader, now
        self.request_check = request_check
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def forget(self, owner):
        with self.lock:
            self.entries.pop(owner, None)

    def selected_reference(self, owner):
        """Internal metadata handoff only; never message content or another owner."""
        with self.lock:
            entry = self.entries.get(owner)
            if (not entry or entry['expires'] <= self.now() or entry.get('busy')
                    or entry['pending'] or not entry['active'] or not entry['selected']):
                return None
            return dict(entry['selected'])

    def followup_arguments(self, owner, goal):
        with self.lock:
            entry = self.entries.get(owner)
            if entry and entry.get('busy'):
                return None
            if not entry or entry['expires'] <= self.now():
                self.entries.pop(owner, None)
                return None
            if entry['pending']:
                if self.request_check(goal):
                    return None  # A new read instruction is not a recipient name.
                args = entry['resolver'].followup_arguments(owner, goal)
                if args is not None:
                    return {'name': args.get('name', ''), 'choice': args.get('choice'),
                            'limit': entry['limit'], 'summarize': entry['summarize'],
                            **({'unread_only': True} if entry.get('unread_only') else {})}
            elif entry['active'] and self.request_check(goal) and re.search(r'\b(?:those|them|that chat|same chat)\b', goal, re.I):
                return {'limit': entry['limit'], 'summarize': bool(re.search(r'summar|summary', goal, re.I)),
                    **({'unread_only': True} if entry.get('unread_only') else {})}
            entry['active'] = False
            return None

    def read(self, name='', *, choice=None, limit=5, summarize=False, owner='', goal='', request_id='', unread_only=False):
        if (not owner or not request_id or type(limit) is not int or not 1 <= limit <= 20
                or type(summarize) is not bool or type(unread_only) is not bool):
            return failure('invalid_request', 'Choose a WhatsApp chat and between 1 and 20 recent messages.')
        with self.lock:
            for key, value in list(self.entries.items()):
                if value['expires'] <= self.now() and not value.get('busy'):
                    self.entries.pop(key, None)
            entry = self.entries.get(owner)
            if entry and entry.get('busy'):
                return failure('busy', 'A WhatsApp read is still in progress in this conversation.')
            continuation = bool(not self.request_check(goal) and entry and entry['pending']
                and entry['resolver'].followup_arguments(owner, goal) is not None)
            if not self.request_check(goal) and not continuation:
                return failure('read_not_requested', 'Ask to read or summarize messages from a specific WhatsApp chat.')
            unread_only = unread_only or bool(re.search(r'\bunread\b', goal, re.I))
            if continuation:
                unread_only, limit, summarize = entry.get('unread_only', False), entry['limit'], entry['summarize']
            if not entry:
                if len(self.entries) >= 64:
                    removable = next((k for k, v in self.entries.items() if not v.get('busy')), None)
                    if removable is None:
                        return failure('busy', 'WhatsApp reading is busy. Ask again shortly.')
                    self.entries.pop(removable)
                entry = {'resolver': ChatLookup(self.lookup, now=self.now), 'selected': None,
                    'pending': False, 'active': True, 'expires': self.now() + 300, 'question_request': ''}
                self.entries[owner] = entry
            if choice is not None and choice_from_reply(goal) != choice:
                return {'operation': 'message_read', 'status': 'requested', 'verified': False, 'read_only': True,
                    'clarification_required': True, 'reason': 'Which displayed WhatsApp chat number do you mean?'}
            if entry['pending'] and entry['question_request'] == request_id:
                return entry['question']  # Do not choose a namesake in the asking turn.
            entry['busy'] = True
        try:
            if name or choice is not None or not entry['selected'] or not entry['active']:
                selected = entry['resolver'].find(name, choice, owner=owner)
                matches = selected.get('matches', [])
                if not selected.get('verified') or len(matches) != 1 or selected.get('clarification_required') or selected.get('has_more'):
                    entry.update(pending=True, selected=None, limit=limit, summarize=summarize, unread_only=unread_only,
                        question_request=request_id, question={'operation': 'message_read', 'status': 'requested' if
                        selected.get('clarification_required') or selected.get('verified') else 'error',
                        'verified': False, 'read_only': True, 'clarification_required': bool(selected.get('clarification_required') or selected.get('verified')),
                        'reason': lookup_reply(selected)})
                    return entry['question']
                entry['selected'] = matches[0]
            result = (self.reader(entry['selected']['ref'], limit, unread_only=True) if unread_only else self.reader(entry['selected']['ref'], limit))
            entry.update(pending=False, active=True, limit=limit, summarize=summarize, unread_only=unread_only)
            if result.get('verified'):
                return {**result, 'chat': {k: entry['selected'][k] for k in ('name', 'kind')}, 'summarize': summarize}
            if result.get('code') == 'stale_recipient':
                entry['selected'], entry['active'] = None, False
            return result
        finally:
            with self.lock:
                entry['busy'], entry['expires'] = False, self.now() + 300


def reading_reply(result):
    if not result.get('verified'):
        return result.get('reason', 'WhatsApp messages could not be verified.')
    chat, messages = result['chat']['name'], result['messages']
    unread = result.get('scope') == 'unread_available'
    if unread and not messages:
        return (f'{chat} is flagged unread, but an exact unread count is unavailable. No message text was read.'
            if result.get('unread_count') is None else f'No unread messages are reported for {chat} in the linked session.')
    if 'summary' in result:
        reply = f'From {chat} — {len(messages)} {"unread" if unread else "recent"} messages:\n' + result['summary']
    elif not messages:
        reply = f'No recent messages are available from the linked session for {chat}.'
    else:
        lines = [f'{len(messages)} {"unread" if unread else "recent"} messages with {chat} (oldest first):']
        for m in messages:
            try: stamp = datetime.fromtimestamp(m['timestamp']).astimezone().strftime('%Y-%m-%d %H:%M') if m['timestamp'] is not None else 'time unavailable'
            except (ValueError, OverflowError, OSError): stamp = 'time unavailable'
            sender = 'You' if m['from_me'] else 'Them' if result['chat']['kind'] == 'individual' else 'Participant'
            body = m['text'] or '[No text]' if m['type'] == 'chat' else f'[{m["type"]}; media not opened]' + (f' {m["text"]}' if m['text'] else '')
            lines.append(f'{sender} · {stamp}: {body}' + (' [text shortened]' if m['truncated'] else ''))
        reply = '\n'.join(lines)
    if result.get('summary_failed'):
        reply += '\nThe summary could not be generated; these are the retrieved messages.'
    if result.get('history_limited'):
        reply += (f'\nShowing {len(messages)} of {result["unread_count"]} unread messages reported here.'
            if unread else '\nLinked-device history is limited; this may be fewer than requested.')
    if 'summary' in result and any(m['truncated'] for m in messages):
        reply += '\nSome long messages were shortened before summarizing.'
    return reply


whatsapp_reads = WhatsAppReads()
