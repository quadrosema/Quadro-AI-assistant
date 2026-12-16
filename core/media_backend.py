"""Spotify's Windows media session. No global media keys, focus or app launching."""
import asyncio
import hashlib
import time

SPOTIFY_IDS = frozenset({'spotify', 'spotify.exe', 'spotifyab.spotifymusic_zpdnekdrzrea0!spotify'})
OPERATIONS = {'play': ('is_play_enabled', 'try_play_async'),
              'pause': ('is_pause_enabled', 'try_pause_async'),
              'next': ('is_next_enabled', 'try_skip_next_async'),
              'previous': ('is_previous_enabled', 'try_skip_previous_async'),
              'restart': ('is_playback_position_enabled', 'try_change_playback_position_async')}
PLAYBACK_STATES = {0: 'closed', 1: 'opened', 2: 'changing', 3: 'stopped', 4: 'playing', 5: 'paused'}


async def snapshot(session):
    info = session.get_playback_info()
    data = {'source_app_id': session.source_app_user_model_id,
            'playback_state': PLAYBACK_STATES.get(int(info.playback_status), 'unknown'),
            'controls': {op: bool(getattr(info.controls, flag, False)) for op, (flag, _) in OPERATIONS.items()},
            'title': '', 'artist': '', 'album': '', 'track_key': None,
            'position_seconds': None, 'timeline_updated': None}
    try:
        props = await asyncio.wait_for(session.try_get_media_properties_async(), 1.2)
        if props is not None:
            title, artist, album = str(props.title or ''), str(props.artist or ''), str(props.album_title or '')
            data.update(title=title[:200], artist=artist[:200], album=album[:200])
            if title or artist:
                # Full title/artist, not display excerpts. Album enrichment alone
                # does not prove that a skip changed the track.
                data['track_key'] = hashlib.sha256(repr((title, artist)).encode('utf-8')).hexdigest()
    except Exception as exc:
        data['metadata_error'] = type(exc).__name__
    try:
        timeline = session.get_timeline_properties()
        data['position_seconds'] = max(0.0, timeline.position.total_seconds())
        if getattr(timeline, 'last_updated_time', None) is not None:
            data['timeline_updated'] = timeline.last_updated_time.timestamp()
    except Exception:
        pass
    return data


class SpotifyAudio:
    """App-only mixer level on the default output; never change master volume."""
    def sessions(self):
        import psutil
        from pycaw.pycaw import AudioUtilities
        matches = []
        for session in AudioUtilities.GetAllSessions():
            try:
                if session.State == 2 or not session.ProcessId:
                    continue
                process = psutil.Process(session.ProcessId)
                if process.name().casefold() == 'spotify.exe':
                    matches.append((session, process.create_time(), session.InstanceIdentifier))
            except (psutil.Error, OSError):
                continue
        return matches

    def set_level(self, level):
        import psutil
        sessions = self.sessions()
        if not sessions:
            return {'status': 'blocked', 'reason': 'No Spotify audio session is available on the default output. Start a track in Spotify once; master volume was not changed.'}
        if len(sessions) > 8:
            return {'status': 'blocked', 'reason': 'Too many Spotify audio sessions to identify a bounded target; no volume was changed.'}
        attempted = False
        try:
            volumes = []
            for session, started, identifier in sessions:
                process = psutil.Process(session.ProcessId)
                if (process.name().casefold() != 'spotify.exe' or process.create_time() != started
                        or session.InstanceIdentifier != identifier):
                    raise ValueError('Spotify audio-session identity changed')
                volume = session.SimpleAudioVolume
                if abs(volume.GetMasterVolume() - level / 100) > 0.005:
                    attempted = True
                    volume.SetMasterVolume(level / 100, None)
                volumes.append(volume)
            actual = [round(volume.GetMasterVolume() * 100) for volume in volumes]
            muted = any(bool(volume.GetMute()) for volume in volumes)
            verified = all(abs(value - level) <= 1 for value in actual)
            return {'status': 'success' if verified else 'requested', 'verified': verified,
                    'attempted': attempted, 'level': level, 'actual_levels': actual, 'muted': muted,
                    'reason': '' if verified else 'Spotify volume was requested, but the mixer did not confirm the target level.'}
        except Exception as exc:
            return {'status': 'error', 'attempted': attempted, 'outcome_unknown': attempted,
                    'reason': f'Spotify audio-session operation failed: {type(exc).__name__}: {exc}'}

    def get_level(self):
        sessions = self.sessions()
        levels = [round(session.SimpleAudioVolume.GetMasterVolume() * 100) for session, _, _ in sessions]
        return {'available': bool(levels), 'levels': levels,
                'muted': any(bool(session.SimpleAudioVolume.GetMute()) for session, _, _ in sessions)}


class SpotifyAdapter:
    def __init__(self, manager, audio=None, verify_seconds=2.5):
        self.manager = manager
        self.audio = audio or SpotifyAudio()
        self.verify_seconds = verify_seconds

    def target(self):
        # Never use GetCurrentSession: a game or browser may own that session.
        sessions = [s for s in self.manager.get_sessions() if s.source_app_user_model_id.casefold() in SPOTIFY_IDS]
        if len(sessions) != 1:
            return None, {'status': 'blocked', 'code': 'no_spotify' if not sessions else 'ambiguous_spotify',
                'reason': ('No Spotify Windows media session was found. Open Spotify and start a track once; Jarvis will not launch or focus it.'
                           if not sessions else 'Multiple Spotify media sessions are available. Resolve the extra Spotify instance before controlling playback.')}
        return sessions[0], None

    async def seek_start(self, session, before):
        """Prepare a true Previous or restart without sending a Previous command."""
        if not before['track_key'] or before['position_seconds'] is None:
            return None, {'status': 'blocked', 'attempted': False,
                          'reason': 'Spotify track and position must be readable before seeking to the beginning.'}
        if not before['controls']['restart']:
            return None, {'status': 'blocked', 'attempted': False,
                          'reason': 'Spotify is not exposing seek-to-start; previous-track preparation was not performed.'}
        accepted = await asyncio.wait_for(session.try_change_playback_position_async(0), 1.5)
        if not accepted:
            return None, {'status': 'error', 'attempted': True, 'accepted': False, 'outcome_unknown': False,
                          'reason': 'Spotify did not accept seeking to the beginning. No Previous command was sent.'}
        deadline = time.monotonic() + min(1.5, self.verify_seconds)
        while True:
            after = await snapshot(session)
            if after['track_key'] != before['track_key']:
                return None, {'status': 'requested', 'verified': False, 'attempted': True, 'accepted': True,
                              'snapshot': after, 'reason': 'The track changed during seek preparation. No Previous command was sent.'}
            position = after['position_seconds']
            updated = (before['timeline_updated'] is not None and after['timeline_updated'] is not None
                       and after['timeline_updated'] > before['timeline_updated'])
            # A cached zero position while playing does not prove a fresh seek.
            reset_seen = before['position_seconds'] > 1 or before['playback_state'] in {'paused', 'stopped'} or updated
            if position is not None and position <= 1 and reset_seen:
                return after, None
            if time.monotonic() >= deadline:
                return None, {'status': 'requested', 'verified': False, 'attempted': True, 'accepted': True,
                              'snapshot': after, 'reason': 'Seek-to-start was accepted but not confirmed. No Previous command was sent; it will not be repeated automatically.'}
            await asyncio.sleep(0.1)

    async def execute(self, operation='status', level=None):
        session, problem = self.target()
        if problem:
            return problem
        before = await snapshot(session)
        if operation == 'status':
            try:
                volume = self.audio.get_level()
            except Exception as exc:
                volume = {'available': False, 'reason': type(exc).__name__}
            return {'status': 'success', 'verified': True, 'read_only': True, 'snapshot': before, 'volume': volume}
        if operation == 'volume':
            if type(level) is not int or not 0 <= level <= 100:
                return {'status': 'blocked', 'reason': 'Spotify volume must be a whole number from 0 to 100.'}
            return {**self.audio.set_level(level), 'snapshot': before}
        if operation not in OPERATIONS:
            return {'status': 'blocked', 'reason': 'Supported Spotify operations are status, play, pause, next, previous, restart and volume.'}
        expected = {'play': 'playing', 'pause': 'paused'}.get(operation)
        if expected and before['playback_state'] == expected:
            return {'status': 'success', 'verified': True, 'attempted': False, 'snapshot': before}
        if not before['controls'][operation]:
            return {'status': 'blocked', 'snapshot': before, 'reason': f'Spotify is not exposing an enabled {operation} control.'}
        # Confirm that the selected application still owns exactly one session.
        current, problem = self.target()
        if problem or current.source_app_user_model_id != before['source_app_id']:
            return problem or {'status': 'blocked', 'reason': 'Spotify session changed before dispatch.'}
        attempted = False
        seek_performed = False
        try:
            if operation in {'previous', 'restart'}:
                at_start = (before['playback_state'] in {'paused', 'stopped'}
                            and before['position_seconds'] is not None and before['position_seconds'] <= 0.05)
                if operation == 'restart' and at_start:
                    return {'status': 'success', 'verified': True, 'attempted': False,
                            'snapshot': before, 'restarted_current_track': True}
                if not at_start:
                    attempted = True
                    prepared, problem = await self.seek_start(session, before)
                    if problem:
                        return {**problem, 'native_skip_requests': 0}
                    seek_performed = True
                    current, problem = self.target()
                    if problem or current.source_app_user_model_id != before['source_app_id']:
                        return {'status': 'requested', 'verified': False, 'attempted': True,
                                'reason': 'Spotify session changed after seek preparation. No Previous command was sent.'}
                if operation == 'restart':
                    return {'status': 'success', 'verified': True, 'attempted': True, 'accepted': True,
                            'snapshot': prepared, 'restarted_current_track': True, 'seek_performed': True,
                            'native_skip_requests': 0}
            attempted = True
            accepted = await asyncio.wait_for(getattr(session, OPERATIONS[operation][1])(), 1.5)
            if not accepted:
                return {'status': 'error', 'attempted': True, 'accepted': False,
                        'outcome_unknown': False,
                        'reason': f'Windows did not accept the Spotify {operation} request.'}
            deadline = time.monotonic() + self.verify_seconds
            after = before
            while time.monotonic() < deadline:
                after = await snapshot(session)
                confirmed = expected and after['playback_state'] == expected
                changed_track = (before['track_key'] is not None and after['track_key'] is not None
                                 and before['track_key'] != after['track_key'])
                if confirmed or (operation in {'next', 'previous'} and changed_track):
                    return {'status': 'success', 'verified': True, 'attempted': True, 'accepted': True,
                            'snapshot': after, 'seek_performed': seek_performed,
                            'native_skip_requests': 1 if operation in {'next', 'previous'} else 0}
                await asyncio.sleep(0.15)
            return {'status': 'requested', 'verified': False, 'attempted': True, 'accepted': True,
                    'snapshot': after, 'reason': f'Spotify accepted {operation}, but the requested playback/track change was not observed. It will not be repeated automatically.'}
        except Exception as exc:
            return {'status': 'error', 'attempted': attempted, 'outcome_unknown': attempted,
                    'reason': f'Spotify {operation} could not be verified: {type(exc).__name__}: {exc}. Do not repeat automatically.'}
