"""Single-use MTA media helper; no GUI, browser, keyboard or app-launch imports."""
import asyncio
import json
from pathlib import Path
import sys
sys.coinit_flags = 0
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run(request):
    import win32gui
    from winrt.runtime import init_apartment, MTA
    init_apartment(MTA)
    import winrt.windows.foundation
    import winrt.windows.foundation.collections
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    from core.media_backend import SpotifyAdapter
    action = request.get('action')
    if action not in {'spotify_status', 'spotify_control'}:
        raise ValueError('Unsupported media action')
    operation = 'status' if action == 'spotify_status' else request.get('operation')
    foreground = win32gui.GetForegroundWindow()
    manager = await asyncio.wait_for(Manager.request_async(), 3.0)
    result = await SpotifyAdapter(manager).execute(operation, request.get('level'))
    result.update(action=action, operation=operation, app='Spotify',
                  focus_unchanged=win32gui.GetForegroundWindow() == foreground,
                  read_only=operation == 'status', retry_safe=False)
    if result.get('verified') and not result['focus_unchanged']:
        result.update(status='error', action_verified=True, verified=False, outcome_unknown=False,
                      reason='The Spotify state was verified, but foreground changed during the operation.')
    return result


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    request = {}
    try:
        payload = sys.stdin.buffer.read(4097)
        if len(payload) > 4096:
            raise ValueError('Media request exceeded its size limit')
        request = json.loads(payload.decode('utf-8'))
        result = asyncio.run(run(request))
    except Exception as exc:
        mutable = request.get('action') == 'spotify_control'
        result = {'status': 'error', 'action': request.get('action', 'media'), 'read_only': not mutable,
                  'outcome_unknown': mutable, 'retry_safe': False,
                  'reason': f'Windows media control is unavailable: {type(exc).__name__}: {exc}'}
    print(json.dumps(result, ensure_ascii=False), flush=True)
