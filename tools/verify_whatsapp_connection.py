"""Unpaired smoke test in a fresh disposable profile. No account link or messages."""
import json
import base64
from pathlib import Path
import sys
import tempfile
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import psutil
from core.whatsapp_companion import Companion
from core.whatsapp_connection import PROJECT


def main():
    import win32gui
    foreground = win32gui.GetForegroundWindow()
    workspace = PROJECT.parent.resolve()
    temporary = tempfile.TemporaryDirectory(prefix='.whatsapp-probe-', dir=workspace)
    root = Path(temporary.name).resolve()
    if root.parent != workspace or root.is_symlink():
        raise ValueError('Unexpected probe profile path')
    companion = None
    failure_code = 'service_start'
    try:
        companion = Companion(root=root)
        companion.start()
        endpoint_result = []
        def receive():
            try: endpoint_result.append(companion.receive_endpoint())
            except Exception: endpoint_result.append(None)
        reader = threading.Thread(target=receive, daemon=True)
        reader.start(); reader.join(15)
        if not endpoint_result or endpoint_result[0] is None:
            raise RuntimeError('Connection service did not start')
        base = f'http://127.0.0.1:{endpoint_result[0]}'
        headers = {'Authorization': 'Bearer ' + companion.token}
        with httpx.Client(timeout=3, trust_env=False) as client:
            assert client.get(base + '/status').status_code == 403
            assert client.post(base + '/send', headers=headers).status_code == 404
            for cycle in (1, 2):
                failure_code = 'connect'
                client.post(base + '/connect', headers=headers).raise_for_status()
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    state = client.get(base + '/status', headers=headers).json()
                    if state['phase'] in {'error', 'auth_failed', 'disconnected'}:
                        failure_code = state.get('code', 'unknown')
                        raise RuntimeError('Connection startup failed')
                    if state['qr_available']:
                        # Validate the QR image in memory only. Never print/save it.
                        png = client.get(base + '/qr', headers=headers).json().get('png')
                        if not png:
                            time.sleep(0.2)
                            continue
                        assert png.startswith('data:image/png;base64,')
                        assert base64.b64decode(png.split(',', 1)[1], validate=True).startswith(b'\x89PNG\r\n\x1a\n')
                        print(json.dumps({'cycle': cycle, 'headless_qr_ready': True, 'qr_image_valid': True,
                                          'account_linked': False, 'unauthenticated_access': 'blocked', 'send_route': 'absent',
                                          'focus_unchanged': win32gui.GetForegroundWindow() == foreground}), flush=True)
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError('No pairing QR became ready within 90 seconds')
                owned_browsers = [p for p in psutil.Process(companion.process.pid).children(recursive=True)
                                  if p.name().lower() == 'chrome.exe']
                assert owned_browsers
                failure_code = 'stop'
                client.post(base + '/stop', headers=headers).raise_for_status()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    state = client.get(base + '/status', headers=headers).json()
                    if state['phase'] == 'error':
                        failure_code = state.get('code', 'unknown')
                        raise RuntimeError('Browser cleanup failed')
                    if state['phase'] == 'stopped':
                        break
                    time.sleep(0.2)
                else:
                    raise RuntimeError('Browser stop timed out')
                _, alive = psutil.wait_procs(owned_browsers, timeout=3)
                assert not alive, 'Owned browser processes did not exit'
                assert not state['connected'] and not state['qr_available']
                assert (root / 'auth' / 'session-jarvis').is_dir()
                print(json.dumps({'cycle': cycle, 'stop_verified': True, 'owned_browsers_exited': True,
                                  'profile_preserved': True}), flush=True)
            client.post(base + '/shutdown', headers=headers).raise_for_status()
            companion.process.wait(20)
        return 0
    except Exception as exc:
        # Exception classes are safe; no browser/HTTP body or QR is printed.
        print(json.dumps({'probe': 'failed', 'error_type': type(exc).__name__, 'code': failure_code}), flush=True)
        return 1
    finally:
        if companion: companion.close()
        if root.resolve().parent != workspace or root.is_symlink():
            raise ValueError('Unexpected cleanup path')
        temporary.cleanup()


if __name__ == '__main__':
    sys.exit(main())
