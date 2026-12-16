"""One bounded request; HTTP errors after dispatch are uncertain, never retried."""
import re
import base64
import httpx
from core.whatsapp_connection import ENDPOINT, endpoint

SEND_DIAGNOSTICS = frozenset({'missing_message', 'outgoing_identity_missing',
    'message_id_missing', 'body_mismatch', 'outbound_receipt_checked',
    'journal_write_failed', 'provider_deadline', 'provider_error'})
SEND_DIAGNOSTICS = SEND_DIAGNOSTICS | {'media_missing', 'media_type_mismatch', 'media_filename_mismatch'}


def explicit_send(goal):
    return isinstance(goal, str) and bool(re.fullmatch(
        r'(?:please\s+)?send\s+(?:it|this|that|(?:(?:the|my|this)\s+)?(?:whatsapp\s+)?draft)'
        r'(?:\s+now)?[.!]?', goal.strip(), re.I))


def send_draft(ref, text, operation_id, path=ENDPOINT, *, client=None):
    def result(code, diagnostic=None):
        value = {'operation': 'reviewed_send', 'status': 'error', 'verified': False,
                 'delivery_verified': False, 'code': code}
        if diagnostic:
            value['diagnostic'] = diagnostic  # Static local categories only.
        return value
    if not re.fullmatch('[a-f0-9]{24}', ref) or not re.fullmatch('[a-f0-9]{32}', operation_id):
        return result('invalid_request')
    try:
        port, instance, token = endpoint(path)
    except Exception:
        return result('not_running')  # No HTTP dispatch happened.
    try:
        def request(transport):
            return transport.post(f'http://127.0.0.1:{port}/drafts/send',
                headers={'Authorization': 'Bearer ' + token},
                json={'ref': ref, 'text': text, 'operation_id': operation_id})
        if client is None:
            with httpx.Client(timeout=httpx.Timeout(17, connect=1.5), follow_redirects=False, trust_env=False) as owned:
                response = request(owned)
        else:
            response = request(client)
        if response.status_code == 404:
            return result('upgrade_required')
        if response.status_code != 200 or len(response.content) > 4096:
            return result('outcome_unknown', 'invalid_http_receipt')
        data = response.json()
        codes = {'accepted', 'outcome_unknown', 'conflict', 'busy', 'not_connected',
                 'stale_recipient', 'invalid_request', 'upgrade_required', 'journal_or_connection_failed'}
        if (data.get('protocol') != 1 or data.get('instance') != instance
                or data.get('operation') != 'reviewed_send' or data.get('code') not in codes
                or data.get('status') != ('success' if data['code'] == 'accepted' else 'error')
                or data.get('verified') is not (data['code'] == 'accepted')
                or data.get('delivery_verified') is not False):
            return result('outcome_unknown', 'invalid_protocol_receipt')
        cleaned = {key: data[key] for key in ('operation', 'status', 'verified', 'delivery_verified', 'code')}
        if isinstance(data.get('diagnostic'), str) and data['diagnostic'] in SEND_DIAGNOSTICS:
            cleaned['diagnostic'] = data['diagnostic']
        return cleaned
    except httpx.TimeoutException:
        return result('outcome_unknown', 'transport_deadline')
    except Exception:
        return result('outcome_unknown', 'transport_or_receipt_error')


def send_reply(result):
    if result.get('code') == 'accepted' and result.get('verified'):
        return ('Attachment and caption submitted to WhatsApp. Delivery and read status have not been checked.'
                if result.get('attachment') else 'Message submitted to WhatsApp. Delivery and read status have not been checked.')
    if result.get('code') == 'outcome_unknown':
        return 'WhatsApp did not confirm the outcome. The message may have been sent. I will not send this draft again; check WhatsApp first.'
    return result.get('reason', {
        'stale_recipient': 'The WhatsApp session or recipient reference expired. Create and review a fresh draft.',
        'not_connected': 'WhatsApp is not connected. Reconnect, then show the draft before asking to send.',
        'not_running': 'Open the WhatsApp connection panel, then show the draft before asking to send.',
        'upgrade_required': 'Quit and reopen the WhatsApp connection panel to load reviewed sending. Then show the draft again.',
    }.get(result.get('code'), 'The message was not submitted. Show the draft again before deciding what to do.'))


def send_attachment(ref, attachment, caption, operation_id, path=ENDPOINT, *, client=None):
    """Read the reviewed bytes once and transmit only that snapshot, never a path."""
    from core.whatsapp_attachments import attachment_snapshot, MAX_CAPTION_CHARS
    def failed(code, reason=None):
        value = {'operation': 'reviewed_send', 'attachment': True, 'status': 'error',
            'verified': False, 'delivery_verified': False, 'code': code}
        if reason: value['reason'] = reason
        return value
    if (not isinstance(ref, str) or not re.fullmatch('[a-f0-9]{24}', ref)
            or not isinstance(operation_id, str) or not re.fullmatch('[a-f0-9]{32}', operation_id)
            or not isinstance(caption, str) or len(caption) > MAX_CAPTION_CHARS):
        return failed('invalid_request')
    try:
        current, data = attachment_snapshot(attachment['path'], with_bytes=True)
        if current != attachment:
            raise ValueError('changed')
    except (OSError, ValueError, KeyError, TypeError):
        return failed('attachment_changed', 'The file changed or is unavailable. Prepare and review it again; nothing was uploaded or sent.')
    try:
        port, instance, token = endpoint(path)
    except Exception:
        return failed('not_running')
    media = {k: attachment[k] for k in ('name', 'mime_type', 'kind', 'size_bytes', 'sha256')}
    media['data'] = base64.b64encode(data).decode('ascii')
    try:
        def request(transport):
            return transport.post(f'http://127.0.0.1:{port}/attachments/send',
                headers={'Authorization': 'Bearer ' + token},
                json={'ref': ref, 'caption': caption, 'operation_id': operation_id, 'attachment': media})
        if client is None:
            with httpx.Client(timeout=httpx.Timeout(50, connect=1.5), follow_redirects=False, trust_env=False) as owned:
                response = request(owned)
        else:
            response = request(client)
        if response.status_code == 404:
            return failed('upgrade_required')
        if response.status_code != 200 or len(response.content) > 4096:
            return failed('outcome_unknown')
        result = response.json()
        codes = {'accepted', 'outcome_unknown', 'conflict', 'busy', 'not_connected', 'stale_recipient',
            'invalid_request', 'upgrade_required', 'journal_or_connection_failed'}
        if (result.get('protocol') != 1 or result.get('instance') != instance
                or result.get('operation') != 'reviewed_send' or result.get('code') not in codes
                or result.get('status') != ('success' if result['code'] == 'accepted' else 'error')
                or result.get('verified') is not (result['code'] == 'accepted')
                or result.get('delivery_verified') is not False):
            return failed('outcome_unknown')
        cleaned = {k: result[k] for k in ('operation', 'code', 'status', 'verified', 'delivery_verified')}
        cleaned['attachment'] = True
        if result.get('diagnostic') in SEND_DIAGNOSTICS: cleaned['diagnostic'] = result['diagnostic']
        return cleaned
    except Exception:
        return failed('outcome_unknown')
