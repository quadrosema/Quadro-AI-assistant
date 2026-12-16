"""Read-only connection status. This module cannot pair, read chats or send messages."""
import base64
import json
import os
from pathlib import Path
import re

import httpx

PROJECT = Path(__file__).resolve().parents[1]
STATE_ROOT = PROJECT / 'data' / 'whatsapp'
ENDPOINT = STATE_ROOT / 'endpoint.json'
PHASES = frozenset({'stopped', 'starting', 'pairing', 'authenticated', 'connected',
    'reconnecting', 'disconnected', 'auth_failed', 'stopping', 'logged_out', 'error'})
CODES = frozenset({'', 'session_marker_failed', 'qr_render_failed', 'authentication_failed',
    'logged_out_remotely', 'connection_lost', 'initialization_failed', 'connect_before_logout',
    'logout_unverified', 'stop_unverified'})
CODES |= frozenset({'network_error', 'page_load_timeout', 'browser_start_failed', 'profile_in_use', 'initialization_type_error'})
CODES |= frozenset({'browser_user_agent_error', 'browser_launch_api_error', 'browser_injection_api_error', 'initialization_missing_property'})


def protect_token(token):
    import win32crypt
    encrypted = win32crypt.CryptProtectData(token.encode('ascii'), 'Jarvis WhatsApp local control', None, None, None, 1)
    return base64.b64encode(encrypted).decode('ascii')


def endpoint(path=ENDPOINT):
    """Credentials are consumed locally, never returned by status()."""
    import win32crypt
    raw = Path(path).read_bytes()
    if len(raw) > 8192:
        raise ValueError('Invalid endpoint size')
    data = json.loads(raw)
    if (type(data['port']) is not int or not 1024 <= data['port'] <= 65535
            or not re.fullmatch('[a-f0-9]{32}', data['instance'])):
        raise ValueError('Invalid endpoint')
    token = win32crypt.CryptUnprotectData(base64.b64decode(data['token'], validate=True), None, None, None, 1)[1].decode('ascii')
    if not re.fullmatch('[a-f0-9]{64}', token):
        raise ValueError('Invalid local credential')
    return data['port'], data['instance'], token


def clean_status(data, instance):
    if (data.get('protocol') != 1 or data.get('mode') not in {'connection_only', 'read_only', 'reviewed_send'}
            or data.get('instance') != instance or data.get('phase') not in PHASES
            or any(type(data.get(key)) is not bool for key in ('connected', 'saved_session', 'qr_available'))
            or ('message_reading' in data and type(data['message_reading']) is not bool)
            or (data['connected'] and data['phase'] != 'connected') or data.get('code') not in CODES):
        raise ValueError('Invalid status envelope')
    return {'status': 'success', 'verified': True, 'read_only': True, 'mode': data['mode'],
            'message_reading': data.get('message_reading', False),
            **{key: data[key] for key in ('phase', 'connected', 'saved_session', 'qr_available', 'code')}}


def status(path=ENDPOINT, *, client=None):
    try:
        port, instance, token = endpoint(path)
        if client is None:
            with httpx.Client(timeout=1.5, follow_redirects=False, trust_env=False) as owned:
                response = owned.get(f'http://127.0.0.1:{port}/status', headers={'Authorization': 'Bearer ' + token})
        else:
            response = client.get(f'http://127.0.0.1:{port}/status', headers={'Authorization': 'Bearer ' + token})
        if response.status_code != 200 or len(response.content) > 4096:
            raise ValueError('Local status not available')
        return clean_status(response.json(), instance)
    except FileNotFoundError:
        return {'status': 'success', 'verified': True, 'read_only': True, 'mode': 'connection_only',
                'phase': 'not_running', 'connected': False, 'saved_session': None, 'qr_available': False,
                'reason': 'The WhatsApp connection panel is not running. Open tools/whatsapp_connection.py to connect.'}
    except Exception:
        return {'status': 'error', 'verified': False, 'read_only': True, 'connected': False,
                'reason': 'WhatsApp connection status is unavailable. Check the local connection panel. No account data was read.'}


def status_reply(result):
    if not result.get('verified'):
        return result.get('reason', 'WhatsApp connection status could not be verified.')
    if result.get('connected'):
        if result.get('mode') == 'reviewed_send':
            return ('WhatsApp is connected in the background. ' +
                ('Chat reading and summaries are available; ' if result.get('message_reading') else '') +
                'drafts require review and an explicit send instruction.')
        if result.get('mode') == 'read_only':
            return 'WhatsApp is connected in the background. Chat-name lookup is available; messaging is not enabled.'
        return 'WhatsApp is connected in the background. This prototype supports connection status only.'
    phase = result.get('phase')
    if phase == 'pairing':
        return 'WhatsApp needs pairing. Scan the QR code in the local connection panel using Linked devices on your phone.'
    if phase in {'starting', 'authenticated'}:
        return 'WhatsApp is still starting. The connection is not ready yet.'
    if phase == 'reconnecting' or phase == 'connected':
        return 'WhatsApp is checking or recovering its connection; it is not currently verified connected.'
    if phase == 'not_running':
        return result['reason']
    if phase == 'stopping':
        return 'Stopping the WhatsApp browser and keeping the saved link…'
    if result.get('code') == 'stop_unverified':
        return ('The WhatsApp browser did not stop cleanly. Quit the connection panel, then reopen it '
                'to reconnect using the saved session. Do not log out or remove the linked device.')
    if result.get('code') == 'profile_in_use':
        return ('The WhatsApp browser profile is already in use. Quit and reopen the connection panel '
                'to close its old browser before reconnecting.')
    if phase == 'error' or phase == 'auth_failed':
        return 'WhatsApp could not connect. Check the connection panel; no messages were sent by this prototype.'
    if phase == 'logged_out':
        return 'This WhatsApp linked session has been logged out.'
    return 'WhatsApp is disconnected.' + (' A saved link is available for reconnecting.' if result.get('saved_session') else '')
