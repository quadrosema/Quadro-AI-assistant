"""Live, process-wide execution policy. Tools enforce it independently of the LLM."""
import json
import os
from pathlib import Path
import tempfile
import threading


class ControlPolicy:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(__file__).resolve().parents[1] / 'data' / 'control_settings.json'
        self._lock = threading.RLock()
        self._enabled = None

    @property
    def enabled(self):
        with self._lock:
            if self._enabled is None:
                self._enabled = True
                try:
                    data = json.loads(self.path.read_text(encoding='utf-8'))
                    if set(data) != {'background_mode'} or type(data['background_mode']) is not bool:
                        raise ValueError('Invalid control settings')
                    self._enabled = data['background_mode']
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, TypeError):
                    print('[Control] Could not read control settings; background protection is ON.')
            return self._enabled

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('Background mode must be on or off')
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            name = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                                 delete=False, prefix='.control-', suffix='.tmp') as stream:
                    name = stream.name
                    json.dump({'background_mode': enabled}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
                self._enabled = enabled
            finally:
                if name and os.path.exists(name):
                    os.unlink(name)


policy = ControlPolicy()

# Conservative until an operation has a tested non-interrupting implementation.
INTRUSIVE_TOOLS = frozenset({'open_application', 'focus_window', 'manage_window_layout',
                             'kill_process', 'set_process_priority', 'execute_skill'})


def background_block(action):
    if action in INTRUSIVE_TOOLS and policy.enabled:
        print(f'[Control] Blocked {action}: background mode is ON; no automatic replay.')
        return json.dumps({'status': 'blocked', 'action': action, 'code': 'background_mode',
            'reason': 'Not run: background mode protects your active app. Turn it off in Settings or '
                      'the tray, then ask again. This action will not replay automatically.'})
    return None


def control_context():
    return ('Background mode: ' + ('ON. Do not launch/focus apps, change windows/processes, or run skills. '
            'Use direct files, isolated hidden browser controls, window inspection, guarded Notepad editor replacement, Spotify media tools and research tools. Report blocked work honestly.'
            if policy.enabled else 'OFF. Explicit desktop actions are allowed; existing confirmation rules still apply.'))
