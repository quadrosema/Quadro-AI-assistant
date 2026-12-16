"""Bounded name-only lookup and short-lived, conversation-scoped clarification.

No message APIs, chat opening, raw chat identifiers, profile reads or disk cache.
"""
from collections import OrderedDict
import re
import time
import unicodedata

import httpx

from core.whatsapp_connection import ENDPOINT, endpoint

LOOKUP_CODES = frozenset({'', 'invalid_query', 'lookup_busy', 'not_connected',
    'lookup_unavailable', 'connection_changed', 'invalid_lookup', 'lookup_failed'})


def failure(code, reason):
    return {'status': 'error', 'verified': False, 'read_only': True,
            'operation': 'chat_lookup', 'code': code, 'reason': reason,
            'matches': [], 'has_more': False}


def valid_name(value):
    return (isinstance(value, str) and 0 < len(value.strip()) <= 120
            and len(value) <= 120 and any(c.isalnum() for c in value)
            and not any(unicodedata.category(c) in {'Cc', 'Cf'} for c in value))


def choice_from_reply(goal):
    """A whole numbered/ordinal reply, not a number inside message content."""
    match = re.fullmatch(r'(?:(?:please\s+)?(?:choose|pick|select)\s+)?(?:the\s+)?'
        r'(first|second|third|fourth|fifth|sixth|seventh|eighth|one|two|three|four|five|six|seven|eight|[1-8])'
        r'(?:\s+(?:one|match|recipient|option|draft|whatsapp)){0,4}[.!]?', goal.strip(), re.I)
    if not match:
        return None
    value = match[1].lower()
    words = {'first': 1, 'one': 1, 'second': 2, 'two': 2, 'third': 3, 'three': 3,
             'fourth': 4, 'four': 4, 'fifth': 5, 'five': 5, 'sixth': 6, 'six': 6,
             'seventh': 7, 'seven': 7, 'eighth': 8, 'eight': 8}
    return words[value] if value in words else int(value)


def clean_lookup(data, instance):
    if (not isinstance(data, dict) or data.get('protocol') != 1 or data.get('instance') != instance
            or data.get('operation') != 'chat_lookup' or data.get('read_only') is not True
            or data.get('status') not in {'success', 'error'}
            or data.get('verified') is not (data['status'] == 'success')
            or data.get('code') not in LOOKUP_CODES
            or not isinstance(data.get('matches'), list) or len(data['matches']) > 8
            or type(data.get('has_more')) is not bool):
        raise ValueError('Invalid lookup response')
    if data['status'] == 'error':
        if data['matches'] or data['has_more']:
            raise ValueError('Invalid error response')
        reasons = {
            'not_connected': 'WhatsApp is not connected. Connect in the local WhatsApp panel, then ask again.',
            'invalid_query': 'Tell me the WhatsApp chat name to look for.',
            'lookup_busy': 'A WhatsApp lookup is already running. Ask again after it finishes.',
            'connection_changed': 'The WhatsApp connection changed during lookup. Ask again once connected.',
        }
        return failure(data['code'], reasons.get(data['code'], 'WhatsApp chat-name lookup could not be verified. No messages were read or sent.'))
    if data['code']:
        raise ValueError('Invalid success response')
    matches = []
    for item in data['matches']:
        if (not isinstance(item, dict) or item.get('kind') not in {'individual', 'group'}
                or not isinstance(item.get('ref'), str) or not re.fullmatch('[a-f0-9]{24}', item['ref'])
                or not isinstance(item.get('name'), str) or not item['name'].strip() or len(item['name']) > 160
                or any(unicodedata.category(c) in {'Cc', 'Cf'} for c in item['name'])):
            raise ValueError('Invalid chat candidate')
        matches.append({key: item[key] for key in ('ref', 'name', 'kind')})
    if len({m['ref'] for m in matches}) != len(matches):
        raise ValueError('Duplicate chat candidate')
    return {'status': 'success', 'verified': True, 'read_only': True, 'operation': 'chat_lookup',
            'matches': matches, 'has_more': data['has_more'], '_instance': instance}


def find_chats(name, path=ENDPOINT, *, client=None):
    if not valid_name(name):
        return failure('invalid_query', 'Tell me the WhatsApp chat name to look for (up to 120 characters).')
    try:
        port, instance, token = endpoint(path)
        def request(transport):
            return transport.post(f'http://127.0.0.1:{port}/chats/lookup',
                headers={'Authorization': 'Bearer ' + token}, json={'query': name.strip()})
        if client is None:
            with httpx.Client(timeout=httpx.Timeout(9, connect=1.5), follow_redirects=False, trust_env=False) as owned:
                response = request(owned)
        else:
            response = request(client)
        if response.status_code == 404:
            return failure('upgrade_required', 'Quit and reopen the WhatsApp connection panel to enable chat-name lookup.')
        if response.status_code != 200 or len(response.content) > 16384:
            raise ValueError('Lookup not available')
        return clean_lookup(response.json(), instance)
    except FileNotFoundError:
        return failure('not_running', 'Open the local WhatsApp connection panel and connect, then ask again.')
    except Exception:
        return failure('unavailable', 'WhatsApp chat-name lookup is unavailable. Check the connection panel; no messages were read or sent.')


class ChatLookup:
    def __init__(self, lookup=find_chats, *, now=time.monotonic, ttl=300):
        self.lookup, self.now, self.ttl = lookup, now, ttl
        self.pending = OrderedDict()

    def _remember(self, owner, query, matches, instance, now):
        if owner:
            self.pending[owner] = {'query': query, 'matches': matches,
                'instance': instance, 'expires': now + self.ttl}
            self.pending.move_to_end(owner)
            while len(self.pending) > 64:
                self.pending.popitem(last=False)

    def _ask_name(self, owner, code, reason):
        # A fresh prompt has scope in THIS chat, but contains no borrowed query,
        # candidates, identity or verified match from another conversation.
        self._remember(owner, '', [], None, self.now())
        return {**failure(code, reason), 'status': 'requested', 'clarification_required': True}

    def followup_arguments(self, owner, goal):
        """Only an unresolved, live same-chat lookup gives short replies scope.

        This routes another read-only lookup, never an action on a recipient.
        A topic change consumes the old prompt; other chats cannot inherit it.
        """
        entry = self.pending.get(owner) if owner else None
        if not entry:
            return None
        if entry['expires'] <= self.now():
            self.pending.pop(owner, None)
            return None
        text = goal.strip().rstrip('.!?').strip()
        ordinal = choice_from_reply(goal)
        if ordinal is not None:
            return {'choice': ordinal}
        text = re.sub(r'^(?:try|instead(?:\s+try)?)\s+', '', text, flags=re.I).strip('"“”')
        words = set(text.casefold().split())
        other_intent = {'hi', 'hello', 'hey', 'thanks', 'thank', 'ok', 'okay', 'yes', 'no',
            'sure', 'stop', 'cancel', 'bye', 'help', 'exit', 'quit', 'weather', 'news',
            'spotify', 'notepad', 'whatsapp', 'jarvis', 'open', 'close', 'play', 'pause',
            'send', 'message', 'call', 'read', 'delete', 'search', 'find', 'create', 'write',
            'tell', 'what', 'who', 'when', 'why', 'how', 'is', 'are', 'set', 'turn', 'switch',
            'show', 'explain', 'compare', 'remind', 'forget', 'my', 'your', 'i', 'you',
            'this', 'that', 'it', 'remember', 'whats', "what's", 'what’s', 'draft', 'compose', 'prepare'}
        if (valid_name(text) and len(text.split()) <= 5 and not words & other_intent
                and re.fullmatch(r"[\w\s'’.-]+", text, re.UNICODE)):
            return {'name': text}
        self.pending.pop(owner, None)
        return None

    def find(self, name='', choice=None, *, owner=''):
        now = self.now()
        for key in list(self.pending):
            if self.pending[key]['expires'] <= now:
                del self.pending[key]
        if choice is not None:
            entry = self.pending.get(owner) if owner else None
            if not entry or type(choice) is not int or not 1 <= choice <= len(entry['matches']):
                return self._ask_name(owner, 'no_pending_choice',
                    'There is no pending WhatsApp match in this chat. What chat name should I look for?')
            if name:
                return self._ask_name(owner, 'invalid_choice',
                    'What WhatsApp chat name should I look for?')
            wanted = entry['matches'][choice - 1]
            result = self.lookup(entry['query'])
            self.pending.pop(owner, None)
            if not result.get('verified'):
                return result
            if result.get('_instance') != entry['instance'] or wanted not in result['matches']:
                return self._ask_name(owner, 'stale_choice',
                    'The WhatsApp choices changed or the connection restarted. What chat name should I look for?')
            return self.public({**result, 'matches': [wanted], 'has_more': False, 'selected': True})
        if owner:
            self.pending.pop(owner, None)
        if not valid_name(name):
            return self._ask_name(owner, 'invalid_query', 'What WhatsApp chat name should I look for?')
        result = self.lookup(name)
        if result.get('verified') and (len(result['matches']) != 1 or result['has_more']):
            self._remember(owner, name, result['matches'], result['_instance'], now)
            result = {**result, 'clarification_required': True}
        return self.public(result)

    @staticmethod
    def public(result):
        return {key: value for key, value in result.items() if not key.startswith('_')}


def lookup_reply(result):
    if result.get('status') != 'success' or not result.get('verified'):
        return result.get('reason', 'WhatsApp chat-name lookup could not be verified.')
    matches = result.get('matches', [])
    if not matches:
        return 'No matching chat was found in WhatsApp’s synced chat list. Try more of the name.'
    if len(matches) == 1 and not result.get('has_more'):
        item = matches[0]
        return f'Found "{item["name"]}" ({item["kind"]} chat).'
    choices = '\n'.join(f'{i}. "{item["name"]}" ({item["kind"]})' for i, item in enumerate(matches, 1))
    return ('Which WhatsApp chat do you mean?\n' + choices
            + ('\nMore matches exist; use more of the name to narrow it down.' if result.get('has_more') else ''))


chat_lookup = ChatLookup()
