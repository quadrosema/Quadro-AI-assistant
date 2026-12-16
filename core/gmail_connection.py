"""Background Google identity and optional Gmail read-only API health check."""
import re

from core.gmail_auth import CredentialStore, GmailAuthError, READ_SCOPE, SEND_SCOPE, http_client, normalized_scopes, valid_record


def checked_link(client, store):
    record = valid_record(client, store)
    reading = READ_SCOPE in normalized_scopes(record['scope'])
    api_verified, api_reason = False, None
    if reading:
        from core.gmail_reading import GmailAPI
        try: api_verified = GmailAPI(client, record).profile()
        except GmailAuthError as error: api_reason = str(error)
    return record, reading, api_verified, api_reason


def status_requested(goal):
    return bool(isinstance(goal, str) and re.search(r'\bgmail\b', goal, re.I)
        and re.search(r'\b(?:connected|connection|linked|link|status|ready|setup)\b', goal, re.I)
        and not re.match(r'^\s*(?:read|send|draft|delete|forward)\b', goal, re.I))


def status(*, store=None, client=None):
    store = store if store is not None else CredentialStore()
    base = {'operation': 'gmail_connection', 'identity_only': True, 'mailbox_access': False,
        'reading_enabled': False, 'sending_enabled': False, 'background': True}
    try:
        with store.locked():
            if client is None:
                with http_client() as owned: record, reading, api_verified, api_reason = checked_link(owned, store)
            else:
                record, reading, api_verified, api_reason = checked_link(client, store)
        return {**base, 'status': 'success', 'verified': True, 'linked': True, 'code': 'identity_linked',
            'account_email': record['account']['email'], 'identity_only': not reading,
            'mailbox_access': api_verified, 'reading_enabled': api_verified, 'read_only_granted': reading,
            'send_permission_granted': SEND_SCOPE in normalized_scopes(record['scope']),
            'sending_enabled': api_verified and SEND_SCOPE in normalized_scopes(record['scope']),
            'mailbox_verified': api_verified, **({'mailbox_reason': api_reason} if api_reason else {})}
    except GmailAuthError as error:
        return {**base, 'status': 'error', 'verified': False, 'linked': False, 'code': error.code, 'reason': str(error)}
    except Exception:
        return {**base, 'status': 'error', 'verified': False, 'linked': False,
            'code': 'connection_unavailable', 'reason': 'The Google identity link could not be checked. Try again later or run tools/link_gmail.py --check.'}


def status_reply(result):
    if not result.get('verified'):
        return result.get('reason', 'The Google account link could not be verified.') + ' Mailbox readiness was not verified.'
    if result.get('reading_enabled'):
        if result.get('sending_enabled'):
            return f'Gmail is connected for {result["account_email"]}. Reading and separately confirmed email sending are enabled; each send requires a reviewed draft.'
        return f'Gmail is connected for {result["account_email"]} with read-only access. Sending and mailbox changes are disabled.'
    if result.get('read_only_granted'):
        return f'Google account {result["account_email"]} is linked, but Gmail access could not be verified. ' + result.get('mailbox_reason', 'Check the Gmail API setup.')
    return (f'Google account {result["account_email"]} is linked for Gmail setup. '
        'This connection-only prototype has no inbox or sending permissions.')
