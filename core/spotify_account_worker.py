"""Single-use, windowless Spotify Web API helper; never prints credentials."""
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run(request):
    import win32gui
    from core.spotify_auth import TokenStore, http_client, valid_record, SpotifyAuthError
    from core.spotify_selection import SelectionAdapter
    foreground = win32gui.GetForegroundWindow()
    try:
        with http_client() as client:
            # Keep individual network stages shorter than the owned-worker deadline.
            import httpx
            client.timeout = httpx.Timeout(4)
            record = valid_record(client, TokenStore())
            result = SelectionAdapter(client, record).execute(**request['selection'])
    except SpotifyAuthError as exc:
        result = {'status': 'blocked', 'verified': False, 'attempted': False, 'reason': str(exc)}
    except Exception as exc:
        result = {'status': 'error', 'verified': False, 'attempted': False,
                  'reason': f'Spotify account access failed ({type(exc).__name__}). No credentials were logged.'}
    result.update(action=request['action'], operation='select', app='Spotify',
                  focus_unchanged=win32gui.GetForegroundWindow() == foreground,
                  read_only=False, retry_safe=False)
    if result.get('verified') and not result['focus_unchanged']:
        result.update(status='error', action_verified=True, verified=False, outcome_unknown=False,
                      reason='Spotify playback was verified, but the foreground changed during the operation.')
    return result


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            raise ValueError('Request size exceeded')
        request = json.loads(raw.decode('utf-8'))
        if request.get('action') != 'spotify_select':
            raise ValueError('Unsupported account action')
        result = run(request)
    except Exception as exc:
        result = {'status': 'error', 'verified': False, 'outcome_unknown': True, 'retry_safe': False,
                  'reason': f'Spotify account helper failed ({type(exc).__name__}). No automatic retry will be made.'}
    print(json.dumps(result, ensure_ascii=False), flush=True)
