"""Run manually to authorize Spotify; --check only probes access (no playback)."""
import argparse
import json
from pathlib import Path
import sys
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.spotify_auth import (SpotifyAuthError, TokenStore, client_id_checked,
    exchange_code, http_client, pkce_request, readiness, receive_code, valid_record)
from core.spotify_selection import computer_devices, display


def bind_pc(client, store, record):
    devices = computer_devices(client, record)
    if not devices:
        raise SpotifyAuthError('No controllable computer is available. Open Spotify on your PC, start a song, then run --bind-pc again.')
    print('Choose this PC from the available Spotify computers (this does not change playback):')
    for index, device in enumerate(devices, 1):
        print(f"  {index}. {display(device.get('name'))}")
    choice = input('Enter the number for this PC: ').strip()
    if not choice.isascii() or not choice.isdigit() or not 1 <= int(choice) <= len(devices):
        raise SpotifyAuthError('Invalid device choice. No binding was saved.')
    device = devices[int(choice) - 1]
    record['target_device'] = {'id': device['id'], 'name': display(device.get('name'))}
    store.save(record)
    print('Spotify PC target saved. No playback was changed. Named selection will refuse other devices.')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Link Jarvis to Spotify using PKCE. No password or Client Secret is entered here.')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--check', action='store_true', help='Check an existing link without opening a browser or changing playback')
    modes.add_argument('--bind-pc', action='store_true', help='Save your chosen PC playback target without changing playback')
    args = parser.parse_args(argv)
    store = TokenStore()
    try:
        with http_client() as client:
            if args.check or args.bind_pc:
                record = valid_record(client, store)
                if args.bind_pc:
                    bind_pc(client, store, record)
                    return 0
            else:
                print('In Spotify Developer Dashboard, open your Jarvis app > Settings.')
                print('Copy Client ID. Do not copy Client Secret. Existing account linking is replaced only after successful sign-in.')
                client_id = client_id_checked(input('Paste Client ID here, then press Enter: '))
                verifier, state, url = pkce_request(client_id)
                print('Opening Spotify sign-in. Approve the requested access, then return here (three-minute timeout).')
                code = receive_code(state, url, webbrowser.open)
                record = exchange_code(client, client_id, code, verifier)
                store.save(record)
                print('Spotify account linked. Credentials encrypted for your Windows user and saved locally.')
            print('Checking devices, catalog search and playlists. Playback will not be changed.')
            report = readiness(client, record)
            print(json.dumps(report, indent=2))
            if len(report) == 3 and all(item['ok'] for item in report.values()):
                print('Read-only API checks passed. Run --bind-pc to choose this PC before testing named selection in Jarvis.')
                if not report['devices']['computers']:
                    print('No computer device is available yet. Open Spotify on your PC and start a song manually, then run --check.')
                return 0
            print('Link saved, but some API checks did not pass. Share this summary; do not share stored credentials.')
            return 1
    except SpotifyAuthError as exc:
        print('Spotify setup: ' + str(exc))
    except (KeyboardInterrupt, EOFError):
        print('\nSpotify setup cancelled.')
    except Exception as exc:
        # Transport/OS exception messages can contain request data or credentials.
        print(f'Spotify setup could not finish ({type(exc).__name__}). No credentials were printed. Check connectivity and retry.')
    return 1


if __name__ == '__main__':
    sys.exit(main())
