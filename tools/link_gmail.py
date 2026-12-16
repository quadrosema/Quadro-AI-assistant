"""Manual Google linking and explicit Gmail permission upgrades; setup never sends."""
import argparse
import json
from pathlib import Path
import sys
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.gmail_auth import (CredentialStore, GmailAuthError, READ_SCOPES, SEND_SCOPES, authorize,
    checked_client, exchange_code, http_client, load_client_file)
from core.gmail_connection import status


def main(argv=None):
    parser = argparse.ArgumentParser(description='Link Google identity, or explicitly authorize Gmail reading and reviewed reply sending.')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--check', action='store_true', help='Check the saved link without opening a browser or touching the inbox')
    modes.add_argument('--forget', action='store_true', help='Remove only the local encrypted link, without Google logout/revocation')
    modes.add_argument('--read-only', action='store_true', help='Manually authorize Gmail search/reading; never requests send or modify permissions')
    modes.add_argument('--send-replies', action='store_true', help='Manually authorize reading and explicitly confirmed email/reply sending; no compose/modify permissions')
    args = parser.parse_args(argv)
    store = CredentialStore()
    try:
        if args.check:
            report = status(store=store)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report['verified'] and (not report.get('read_only_granted') or report.get('mailbox_verified')) else 1
        if args.forget:
            with store.locked(): store.forget()
            print('Local Gmail setup link removed. This did not log out of Google or revoke Google-side app access.')
            return 0
        previous = None
        if args.read_only or args.send_replies:
            print('Gmail consent: read access plus reviewed email sending. No mailbox drafts, deletion or mark-as-read permissions.' if args.send_replies else
                'Gmail read-only consent: search and read emails. No sending, drafts, deletion, or mark-as-read permissions.')
            print('Enable Gmail API in your Google project and add your account as an OAuth test user first.')
            try:
                with store.locked(): previous = store.load()
            except GmailAuthError as error:
                if error.code != 'not_linked': raise
        else:
            print('Connection-only prototype: Google sign-in and verified email identity ONLY. No inbox or sending permissions.')
        print('Reusing your saved Desktop OAuth client.' if previous else
            'Create a separate Desktop app OAuth client in Google Auth platform > Clients and download its JSON.')
        print('Do not use jarvis-keys.json. Do not paste any credential JSON contents into chat.')
        config = checked_client(previous) if previous else load_client_file(input('Paste the full path of the downloaded Desktop OAuth JSON here: '))
        print('Opening Google sign-in. Choose your Gmail account, finish consent, then return here (three-minute timeout).')
        options = {'scopes': SEND_SCOPES} if args.send_replies else {'scopes': READ_SCOPES} if args.read_only else {}
        code, verifier, redirect = authorize(config, webbrowser.open, **options)
        with http_client() as client:
            record = exchange_code(client, config, code, verifier, redirect, **options)
            if previous and record['account']['sub'] != previous['account']['sub']:
                raise GmailAuthError('account_changed', 'Choose the previously linked Google account for this upgrade. The saved link was kept.')
            if args.read_only or args.send_replies:
                from core.gmail_reading import GmailAPI
                GmailAPI(client, record).profile()
        with store.locked(): store.save(record)
        print('Google account linked for Gmail setup: ' + record['account']['email'])
        print('Credentials encrypted for this Windows user. ' +
            ('Requested mailbox permissions saved; profile verified. No message bodies read or emails sent during setup.' if args.send_replies else
             'Read-only mailbox access verified. No message bodies read, labels changed or emails sent.' if args.read_only else
             'No inbox access, messages read, labels changed or emails sent.'))
        print('Run this helper with --check, then ask Jarvis: Is Gmail connected?')
        return 0
    except GmailAuthError as error:
        print(f'Gmail setup [{error.code}]: {error}')
    except (KeyboardInterrupt, EOFError):
        print('\nGmail setup cancelled. The previous saved link was kept.')
    except Exception as error:
        print(f'Gmail setup could not finish ({type(error).__name__}). No credential payload was printed. The previous link was kept.')
    return 1


if __name__ == '__main__': sys.exit(main())
