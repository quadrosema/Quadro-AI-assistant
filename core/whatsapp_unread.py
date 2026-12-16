"""Explicit unread metadata overview; no message-body access or active recipient."""
import re
import unicodedata

import httpx
from core.whatsapp_connection import ENDPOINT, endpoint


def overview_requested(goal):
    return bool(isinstance(goal, str) and re.search(r'\bunread\b', goal, re.I)
        and re.search(r'\b(?:whatsapp|messages?|chats?)\b', goal, re.I)
        and re.search(r'\b(?:who|which|any)\b|\bdo\s+i\s+have\b|'
            r'\b(?:list|show)\s+(?:me\s+)?(?:(?:my|the|all|whatsapp)\s+)*(?:unread|chats?)\b|'
            r'\bwhat(?:[’\']s|\s+is|\s+are)?\s+(?:(?:my|the)\s+)?unread\b', goal, re.I)
        and not re.search(r'\b(?:summari[sz]e|summary|email|telegram|discord|slack)\b', goal, re.I)
        and not re.match(r'^\s*(?:draft|send|reply|forward|write|prepare)\b', goal, re.I)
        and not re.search(r'\b(?:from|with|by)\s+|\b[\w.-]+[’\']s\s+unread\b', goal, re.I))


def unread_chats(limit=8, path=ENDPOINT, *, client=None):
    def failure(code, reason):
        return {'operation': 'unread_chats', 'status': 'error', 'verified': False,
            'read_only': True, 'code': code, 'reason': reason}
    if type(limit) is not int or not 1 <= limit <= 10:
        return failure('invalid_request', 'Choose between 1 and 10 unread chats to show.')
    try:
        port, instance, token = endpoint(path)
        def request(transport):
            return transport.post(f'http://127.0.0.1:{port}/chats/unread',
                headers={'Authorization': 'Bearer ' + token}, json={'limit': limit})
        if client is None:
            with httpx.Client(timeout=httpx.Timeout(9, connect=1.5), follow_redirects=False, trust_env=False) as owned:
                response = request(owned)
        else:
            response = request(client)
        if response.status_code == 404:
            return failure('upgrade_required', 'Quit and reopen the WhatsApp connection panel to load unread-chat overview.')
        if response.status_code != 200 or len(response.content) > 16384:
            raise ValueError('invalid_unread')
        data = response.json()
        if (data.get('protocol') != 1 or data.get('instance') != instance or data.get('operation') != 'unread_chats'
                or data.get('read_only') is not True or data.get('status') not in {'success', 'error'}
                or data.get('verified') is not (data['status'] == 'success')
                or data.get('code') not in {'', 'invalid_request', 'busy', 'not_connected', 'upgrade_required',
                    'connection_changed', 'invalid_unread', 'unread_unavailable'}):
            raise ValueError('invalid_unread')
        if not data['verified']:
            return failure(data['code'], {'not_connected': 'WhatsApp is not connected. Reconnect in its connection panel.',
                'busy': 'WhatsApp is handling another request. Try again after it finishes.',
                'upgrade_required': 'Quit and reopen the WhatsApp connection panel to load unread-chat overview.'}.get(
                    data['code'], 'Unread chat counts could not be checked. Try again once connected.'))
        chats = data.get('chats')
        if (data['code'] or not isinstance(chats, list) or len(chats) > limit
                or type(data.get('total_chats')) is not int or not len(chats) <= data['total_chats'] <= 5000
                or type(data.get('has_more')) is not bool or type(data.get('incomplete')) is not bool
                or data['has_more'] != (data['total_chats'] > len(chats))):
            raise ValueError('invalid_unread')
        cleaned = []
        for chat in chats:
            if (not isinstance(chat.get('name'), str) or not chat['name'].strip() or len(chat['name']) > 160
                    or any(unicodedata.category(c) in {'Cc', 'Cf'} for c in chat['name'])
                    or chat.get('kind') not in {'individual', 'group'}
                    or not (chat.get('unread_count') is None or type(chat['unread_count']) is int and 0 < chat['unread_count'] <= 2**53 - 1)):
                raise ValueError('invalid_unread_chat')
            cleaned.append({k: chat[k] for k in ('name', 'kind', 'unread_count')})
        return {'operation': 'unread_chats', 'status': 'success', 'verified': True, 'read_only': True,
            'code': '', 'chats': cleaned, 'total_chats': data['total_chats'],
            'has_more': data['has_more'], 'incomplete': data['incomplete']}
    except FileNotFoundError:
        return failure('not_running', 'Open the WhatsApp connection panel, connect, then ask again.')
    except Exception:
        return failure('unread_unavailable', 'Unread chat counts could not be verified. Check the connection panel.')


def overview_reply(result):
    if not result.get('verified'):
        return result.get('reason', 'Unread chat counts could not be verified.')
    if not result['chats']:
        return ('No unread chats were found in the available linked-session metadata.'
            + (' Some counts or chats were unavailable, so this check is incomplete.' if result['incomplete'] else ''))
    lines = ['Unread chats in the linked session:']
    for chat in result['chats']:
        count = f'{chat["unread_count"]} unread' if chat['unread_count'] is not None else 'flagged unread; exact count unavailable'
        lines.append(f'• {chat["name"]} ({chat["kind"]}) — {count}')
    if result['has_more']: lines.append(f'Showing {len(result["chats"])} of {result["total_chats"]} unread chats available here.')
    if result['incomplete']: lines.append('Some counts or chats were unavailable; this is a partial overview.')
    return '\n'.join(lines)
