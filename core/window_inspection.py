"""Isolated window inspection and one-use, chat-scoped Notepad text edits."""
import asyncio
from collections import OrderedDict
from pathlib import Path
import time
from uuid import uuid4
from core.agent_contracts import current_execution
from core.worker_process import IsolatedWorker, WorkerJob


class WindowInspector(IsolatedWorker):
    def __init__(self, worker_path=None, timeout=8.0):
        super().__init__(worker_path or Path(__file__).with_name('window_inspection_worker.py'),
                         timeout=timeout, mutating_actions={'replace_editor_text'})
        self.lock = asyncio.Lock()
        self.targets = OrderedDict()

    async def execute(self, action, **args):
        execution = current_execution.get()
        if not execution or not execution.owner:
            return {'status': 'blocked', 'action': action, 'reason': 'No runtime conversation identity; inspection refused'}
        owner = execution.owner
        async with self.lock:
            if self.cleanup_failed:
                return {'status': 'blocked', 'action': action,
                        'reason': 'A previous inspection worker could not be fully stopped. Restart Jarvis before inspecting another window'}
            request = {'action': action, **args}
            if action == 'replace_editor_text':
                from core.window_reporting import editor_change_requested
                if not editor_change_requested(execution.user_goal):
                    return {'status': 'blocked', 'action': action, 'attempted': False,
                            'reason': 'This checkpoint requires an explicit request to replace Notepad editor text. Read-only requests cannot authorize a write.'}
                if execution.input_source in {'internal_schedule', 'background_task'}:
                    return {'status': 'blocked', 'action': action, 'reason': 'Editor replacement requires a direct user request'}
                text = args.get('text')
                if not isinstance(text, str) or len(text) > 2000 or '\x00' in text:
                    return {'status': 'blocked', 'action': action, 'reason': 'Replacement text must be NUL-free and at most 2000 characters'}
                match = next(((wid, entry, entry.get('editors', {})[args.get('editor_id')])
                              for wid, entry in self.targets.get(owner, {}).items()
                              if args.get('editor_id') in entry.get('editors', {})), None)
                if not match or time.monotonic() - match[2]['observed'] > 60:
                    return {'status': 'blocked', 'action': action,
                            'reason': 'Unknown, expired, used or other-chat editor ID. Inspect the intended window in this chat first'}
                wid, entry, editor = match
                request = {'action': action, 'identity': entry['identity'], 'target': editor['target'], 'text': text}
                # Consume before dispatch, including on cancellation/crash. A
                # second model call must not replay an uncertain mutation.
                self.targets[owner].pop(wid)
            elif action == 'inspect_window':
                window_id = request.pop('window_id', '')
                entry = self.targets.get(owner, {}).get(window_id)
                if not entry or time.monotonic() - entry['observed'] > 300:
                    return {'status': 'blocked', 'action': action,
                            'reason': 'Unknown, expired or other-chat window ID. Use list_windows in this chat first'}
                request['identity'] = entry['identity']
                entry['editors'] = {}
            elif action != 'list_windows':
                return {'status': 'blocked', 'action': action, 'reason': 'Only window discovery, inspection and guarded Notepad text replacement are supported'}
            try:
                result = await self._worker(request)
            except asyncio.CancelledError:
                raise
            except Exception:
                if action != 'replace_editor_text':
                    raise
                result = {'status': 'error', 'action': action, 'read_only': False, 'outcome_unknown': True,
                          'retry_safe': False, 'reason': 'The editor worker failed before verification; the change may already have happened. Inspect again; do not automatically retry.'}
            raw_editors = result.pop('_editor_targets', [])
            if result.get('status') == 'success' and action == 'list_windows':
                targets = {}
                for window in result.get('windows', []):
                    identity = window.pop('_identity')
                    window_id = 'w-' + uuid4().hex[:16]
                    window['window_id'] = window_id
                    targets[window_id] = {'identity': identity, 'observed': time.monotonic()}
                self.targets.pop(owner, None)
                self.targets[owner] = targets
                while len(self.targets) > 16:
                    self.targets.popitem(last=False)
            if action == 'inspect_window':
                result['window_id'] = args.get('window_id', '')
                result['editors'] = []
                if result.get('status') == 'success':
                    for target in raw_editors[:120]:
                        editor_id = 'e-' + uuid4().hex[:16]
                        entry['editors'][editor_id] = {'target': target, 'observed': time.monotonic()}
                        result['editors'].append({'editor_id': editor_id, 'control_id': target['control_id'],
                                                  'method': target['method'], 'expires_in_seconds': 60})
            if action == 'replace_editor_text' and result.get('status') == 'error':
                result.update(read_only=False, retry_safe=False)
                result.setdefault('outcome_unknown', True)
            return result


inspector = WindowInspector()
