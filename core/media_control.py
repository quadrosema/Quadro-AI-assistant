"""Serialize Spotify operations and keep all WinRT/COM objects outside the GUI."""
import asyncio
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from core.agent_contracts import current_execution
from core.worker_process import IsolatedWorker


class MediaController(IsolatedWorker):
    def __init__(self, worker_path=None, timeout=10):
        super().__init__(worker_path or Path(__file__).with_name('media_worker.py'), timeout,
                         mutating_actions={'spotify_control'})
        self.lock = asyncio.Lock()
        self.skip_requests = OrderedDict()
        self.selection_requests = OrderedDict()

    async def execute(self, operation='status', level=None):
        action = 'spotify_status' if operation == 'status' else 'spotify_control'
        if operation not in {'status', 'play', 'pause', 'next', 'previous', 'restart', 'volume'}:
            return {'status': 'blocked', 'action': action, 'reason': 'Unsupported Spotify operation'}
        if operation == 'volume' and (type(level) is not int or not 0 <= level <= 100):
            return {'status': 'blocked', 'action': action, 'reason': 'Spotify volume must be an integer from 0 to 100'}
        execution = current_execution.get()
        if not execution or not execution.owner or (operation != 'status' and execution.input_source in {'internal_schedule', 'background_task'}):
            return {'status': 'blocked', 'action': action, 'reason': 'Media control requires the current user conversation; automated actions are not enabled'}
        async with self.lock:
            if self.cleanup_failed:
                return {'status': 'blocked', 'action': action, 'reason': 'A media helper could not be stopped completely. Restart Jarvis before another media operation'}
            if operation == 'play' and (execution.owner, execution.request_id) in self.selection_requests:
                return {'status': 'blocked', 'action': action, 'operation': operation,
                        'reason': 'Named playback was already handled in this request. Resuming another selection is not a fallback; use the selection result or ask the user to clarify.'}
            reservation = None
            if operation in {'next', 'previous'} and execution.request_id:
                reservation = (execution.owner, execution.request_id, operation)
                if reservation in self.skip_requests:
                    cached = deepcopy(self.skip_requests[reservation])
                    return {**cached, 'duplicate_suppressed': True,
                            'original_attempted': cached.get('attempted'), 'attempted': False}
                # Shared across fresh Execution objects and OS-agent dispatches.
                # An interrupted request remains uncertain; never send it again.
                self.skip_requests[reservation] = {'status': 'error', 'action': action,
                    'operation': operation, 'app': 'Spotify', 'verified': False,
                    'outcome_unknown': True, 'retry_safe': False,
                    'reason': 'This skip was dispatched earlier in this user request, but its result is uncertain. It was not repeated; inspect Spotify status before another decision.'}
                while len(self.skip_requests) > 256:
                    self.skip_requests.popitem(last=False)
            elif operation in {'next', 'previous'}:
                if operation in execution.media_commands:
                    return {'status': 'blocked', 'action': action,
                            'reason': 'This skip direction was already requested in this task. It was not repeated; request another skip explicitly if needed.'}
                # Reserve before dispatch, even on timeout/cancellation. A model
                # reissuing the same skip must not advance another track.
                execution.media_commands.add(operation)
            try:
                result = await self._worker({'action': action, 'operation': operation, 'level': level})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = {'status': 'error', 'reason': f'Media helper stopped before verification: {type(exc).__name__}'}
            result.update(action=action, operation=operation, app='Spotify', retry_safe=False, read_only=operation == 'status')
            if result.get('status') == 'error' and operation != 'status':
                result.setdefault('outcome_unknown', True)
            if reservation is not None:
                self.skip_requests[reservation] = deepcopy(result)
            return result


media = MediaController()
