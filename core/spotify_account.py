"""Serialize named selection with local media commands; retain uncertain requests."""
from copy import deepcopy
from collections import OrderedDict
from pathlib import Path
import re
import time

from core.agent_contracts import current_execution
from core.media_control import media
from core.spotify_selection import KINDS, spotify_uri, normalized
from core.worker_process import IsolatedWorker


class AccountController(IsolatedWorker):
    def __init__(self, worker_path=None, *, media_controller=None, timeout=18):
        super().__init__(worker_path or Path(__file__).with_name('spotify_account_worker.py'), timeout,
                         mutating_actions={'spotify_select'})
        self.media = media if media_controller is None else media_controller
        self.requests = self.media.selection_requests
        self.pending = OrderedDict()

    def clarification(self, owner, text):
        pending = self.pending.get(owner)
        if not pending or time.monotonic() - pending['time'] > 120:
            self.pending.pop(owner, None)
            return None
        answer = normalized(re.sub(r'^(?:the one by|by|the one from|from)\s+', '', text.strip(), flags=re.I))
        choices = pending['candidates']
        ordinals = {'1': 0, 'first': 0, 'first one': 0, 'the first one': 0,
                    '2': 1, 'second': 1, 'second one': 1, 'the second one': 1,
                    '3': 2, 'third': 2, 'third one': 2, 'the third one': 2,
                    '4': 3, 'fourth': 3, '5': 4, 'fifth': 4}
        if answer in ordinals:
            index = ordinals[answer]
            return choices[index] if index < len(choices) else None
        matches = [c for c in choices if answer and (answer in {normalized(a) for a in c.get('artists', [])}
                   or answer == normalized(c.get('album', '')))]
        solo = [c for c in matches if [normalized(a) for a in c.get('artists', [])] == [answer]]
        if solo:
            matches = solo
        return matches[0] if len(matches) == 1 else None

    def begin_turn(self, owner, request_id, text):
        """An unrelated input/cancellation expires a question; never replay old intent."""
        pending = self.pending.get(owner)
        if pending and pending['request_id'] != request_id and not self.clarification(owner, text):
            self.pending.pop(owner, None)

    async def execute(self, *, name='', kind='track', artist='', album='', uri=''):
        execution = current_execution.get()
        blocked = lambda reason: {'status': 'blocked', 'verified': False, 'attempted': False,
            'operation': 'select', 'action': 'spotify_select', 'reason': reason}
        if (not execution or not execution.owner or not execution.request_id
                or execution.input_source in {'internal_schedule', 'background_task'}):
            return blocked('Spotify selection requires a direct user request and its runtime request ID.')
        self.begin_turn(execution.owner, execution.request_id, execution.user_goal)
        followup = self.clarification(execution.owner, execution.user_goal)
        if followup:
            uri, kind, name, artist, album = followup['uri'], followup['kind'], '', '', ''
        elif not re.search(r'\b(play|start|resume|listen|put on|reproduce|pon|escucha|écoute|lance|mets)\b|شغ[ّ]?ل|تشغيل', execution.user_goal, re.I):
            return blocked('Named Spotify playback needs a user request to play music. Read-only questions do not authorize it.')
        # A playlist explicitly requested by the user cannot silently become a
        # track search because the model omitted/misclassified the kind argument.
        playlist = re.fullmatch(r'\s*(?:please\s+)?play\s+(?:my\s+)?(.+?)\s+playlist(?:\s+on\s+spotify)?[.!]?\s*', execution.user_goal, re.I)
        if playlist and not followup:
            name, kind, artist, album = playlist[1].strip(' "\''), 'playlist', '', ''
        if kind not in KINDS or any(not isinstance(v, str) or len(v) > 200 for v in (name, artist, album)):
            return blocked('Use a valid Spotify item type and a title/artist/album of at most 200 characters.')
        if not uri and not name.strip():
            return blocked('Name the song, artist, album or playlist to play.')
        if uri:
            try:
                uri = spotify_uri(uri)
            except ValueError as exc:
                return blocked(str(exc))
            links = re.findall(r'https://open\.spotify\.com/[^\s<>"\']+|spotify:(?:track|artist|album|playlist):[A-Za-z0-9]{22}', execution.user_goal)
            explicit = set()
            for link in links:
                try:
                    explicit.add(spotify_uri(link.rstrip('.,;)')))
                except ValueError:
                    pass
            if uri not in explicit and not followup:
                return blocked('A direct Spotify link must be provided by the user in this request. Use named selection for a song or playlist search.')
        elif (kind == 'artist' and (artist or album)) or (kind == 'playlist' and (artist or album)):
            return blocked('Artist/playlist selection uses its name only. Use a supplied Spotify link to distinguish duplicates.')
        async with self.media.lock:
            if self.cleanup_failed or self.media.cleanup_failed:
                return blocked('A Spotify worker could not be stopped completely. Restart Jarvis before another operation.')
            key = (execution.owner, execution.request_id)
            if key in self.requests:
                result = deepcopy(self.requests[key])
                return {**result, 'duplicate_suppressed': True, 'attempted': False}
            if followup and self.clarification(execution.owner, execution.user_goal) != followup:
                return blocked('That Spotify choice expired. Ask to play the song again.')
            self.pending.pop(execution.owner, None)
            self.requests[key] = {'status': 'requested', 'verified': False, 'attempted': True,
                'outcome_unknown': True, 'operation': 'select', 'action': 'spotify_select',
                'reason': 'This selection was already dispatched and its outcome is uncertain. It was not repeated; check Spotify status.'}
            while len(self.requests) > 256:
                self.requests.popitem(last=False)
            # Cancellation retains the uncertain reservation across specialist invocations.
            try:
                result = await self._worker({'action': 'spotify_select',
                    'selection': {'name': name, 'kind': kind, 'artist': artist, 'album': album, 'uri': uri}})
            finally:
                if self.cleanup_failed:
                    self.media.cleanup_failed = True
            result.update(action='spotify_select', operation='select', read_only=False, retry_safe=False, app='Spotify')
            self.requests[key] = deepcopy(result)
            if result.get('clarification_required') and result.get('candidates') and result.get('attempted') is False:
                self.pending[execution.owner] = {'time': time.monotonic(), 'request_id': execution.request_id,
                                                  'candidates': deepcopy(result['candidates'][:5])}
                while len(self.pending) > 16:
                    self.pending.popitem(last=False)
            result['request'] = {'name': name, 'kind': kind, 'artist': artist, 'album': album}
            return result


account = AccountController()
