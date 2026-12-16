"""Spotify catalog resolution and PC-only playback. Credentials never leave here.

Uses fixed official endpoints, deterministic matching and verified track/context
identity. No app launch, browser automation, UI input or playback retry.
"""
import re
import time
import unicodedata
from urllib.parse import urlsplit

from core.spotify_auth import SpotifyAuthError, checked_response

KINDS = frozenset({'track', 'artist', 'album', 'playlist'})


def normalized(value):
    text = unicodedata.normalize('NFKD', str(value)).casefold()
    text = ''.join(c for c in text if unicodedata.category(c) != 'Mn' and c not in "'’‘ʼ`")
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in text).split())


def recording_group(value):
    """Default editions/compilations can share a choice; live/remix/duet cannot."""
    labels = normalized(value['name'] + ' ' + value.get('album', ''))
    versions = tuple(tag for tag in ('live', 'remix', 'acoustic', 'instrumental', 'karaoke', 'demo', 'sped', 'slowed')
                     if tag in labels.split())
    return (tuple(normalized(a) for a in value.get('artists', [])), versions)


def spotify_uri(value):
    if not isinstance(value, str):
        raise ValueError('Expected a Spotify link or URI')
    value = value.strip()
    if value.startswith('https://'):
        parsed = urlsplit(value)
        if parsed.netloc != 'open.spotify.com' or parsed.fragment:
            raise ValueError('Use an official open.spotify.com link')
        value = 'spotify:' + parsed.path.strip('/').replace('/', ':')
    if not re.fullmatch(r'spotify:(track|artist|album|playlist):[A-Za-z0-9]{22}', value):
        raise ValueError('Use a track, artist, album or playlist Spotify link')
    return value


def display(value):
    return ' '.join(str(value or '').split())[:180]


def candidate(item, kind):
    if not isinstance(item, dict) or item.get('type') != kind:
        return None
    try:
        uri = spotify_uri(item.get('uri'))
    except ValueError:
        return None
    if uri.split(':')[1] != kind or not item.get('name'):
        return None
    artists = [display(a.get('name')) for a in item.get('artists', []) if isinstance(a, dict)]
    return {'uri': uri, 'name': display(item['name']), 'kind': kind,
            'artists': artists, 'album': display((item.get('album') or {}).get('name')),
            'url': 'https://open.spotify.com/' + uri.split(':')[1] + '/' + uri.split(':')[2]}


def computer_devices(client, record):
    result = checked_response(client.get('https://api.spotify.com/v1/me/player/devices',
                              headers={'Authorization': 'Bearer ' + record['access_token']}), 'Spotify devices')
    devices = result.get('devices')
    if not isinstance(devices, list):
        raise SpotifyAuthError('Spotify returned an unreadable device list.')
    return [device for device in devices if isinstance(device, dict)
            and str(device.get('type', '')).casefold() == 'computer'
            and isinstance(device.get('id'), str) and device['id']
            and device.get('is_restricted') is False]


class SelectionAdapter:
    def __init__(self, client, record, *, verify_seconds=3, sleep=time.sleep, budget_seconds=13):
        self.client, self.record = client, record
        self.verify_seconds, self.sleep = verify_seconds, sleep
        self.attempted = False
        self.deadline = time.monotonic() + budget_seconds

    def timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SpotifyAuthError('Spotify selection reached its time budget. No automatic playback retry was made.')
        return min(4, remaining)

    def get(self, path, params=None):
        response = self.client.get('https://api.spotify.com/v1' + path, params=params,
                                   headers={'Authorization': 'Bearer ' + self.record['access_token']}, timeout=self.timeout())
        if response.status_code == 204:
            return {}
        return checked_response(response, 'Spotify ' + path)

    def resolve(self, name, kind, artist='', album=''):
        found, truncated = {}, False
        if kind == 'playlist':
            # Own/followed library only. Never substitute a stranger's namesake.
            for offset in range(0, 500, 50):
                page = self.get('/me/playlists', {'limit': 50, 'offset': offset})
                items = page.get('items')
                if not isinstance(items, list):
                    raise SpotifyAuthError('Spotify returned an unreadable playlist page.')
                for item in items:
                    value = candidate(item, kind)
                    if value and normalized(value['name']) == normalized(name):
                        found[value['uri']] = value
                if not page.get('next'):
                    break
            else:
                truncated = True
        else:
            clean = lambda text: text.replace('"', ' ').replace('\\', ' ')
            query = f'{kind}:"{clean(name)}"' if kind in {'track', 'album', 'artist'} else name
            if artist:
                query += f' artist:"{clean(artist)}"'
            if album and kind == 'track':
                query += f' album:"{clean(album)}"'
            page = self.get('/search', {'q': query, 'type': kind, 'limit': 10})
            bucket = page.get(kind + 's', {})
            items = bucket.get('items')
            if not isinstance(items, list):
                raise SpotifyAuthError('Spotify returned an unreadable search result.')
            truncated = bool(bucket.get('next'))
            for item in items:
                value = candidate(item, kind)
                if not value or normalized(value['name']) != normalized(name):
                    continue
                if artist and normalized(artist) not in {normalized(a) for a in value['artists']}:
                    continue
                if album and normalized(value['album']) != normalized(album):
                    continue
                found[value['uri']] = value
        values = list(found.values())
        if kind == 'track' and not album:
            # When an artist was named, prefer that artist's solo recording over
            # a duet. Spotify's result order breaks ties between default album/
            # compilation/remaster editions of the same artist/recording class.
            if artist:
                solo = [v for v in values if [normalized(a) for a in v['artists']] == [normalized(artist)]]
                if solo:
                    values = solo
            groups = {}
            for value in values:
                groups.setdefault(recording_group(value), value)
            values = list(groups.values())
        if len(values) != 1 or (kind == 'playlist' and truncated):
            if kind == 'playlist' and truncated:
                reason = 'The playlist scan reached its 500-item limit, so a unique match could not be confirmed. Paste the exact Spotify playlist link.'
            elif values:
                reason = 'More than one match was found. Tell me the artist/album or paste the exact Spotify link.'
            else:
                reason = 'No exact match was found. Check the title/artist or paste the exact Spotify link.'
            return None, {'status': 'blocked', 'attempted': False, 'verified': False,
                'reason': reason,
                'candidates': values[:5], 'search_limited': truncated,
                'clarification_required': bool(values) and not (kind == 'playlist' and truncated)}
        return values[0], None

    @staticmethod
    def observed(state, target_id, selected):
        if ((state.get('device') or {}).get('id') != target_id or state.get('is_playing') is not True):
            return False
        if selected['kind'] == 'track':
            item = state.get('item') or {}
            return selected['uri'] in {item.get('uri'), (item.get('linked_from') or {}).get('uri')}
        return (state.get('context') or {}).get('uri') == selected['uri']

    def execute(self, *, name='', kind='track', artist='', album='', uri=''):
        selected = None
        try:
            binding = self.record.get('target_device') or {}
            if not isinstance(binding, dict) or not binding.get('id'):
                return {'status': 'blocked', 'attempted': False, 'verified': False,
                    'reason': 'No PC is selected for Spotify playback. Run tools/link_spotify.py --bind-pc first.'}
            devices = computer_devices(self.client, self.record)
            matches = [d for d in devices if d['id'] == binding['id']]
            if len(matches) != 1:
                return {'status': 'blocked', 'attempted': False, 'verified': False,
                    'reason': 'The selected Spotify PC is unavailable or its device ID changed. Open Spotify on that PC and check again; use --bind-pc if needed. No other device was selected.'}
            if uri:
                uri = spotify_uri(uri)
                kind, entity_id = uri.split(':')[1:]
                selected = candidate(self.get('/' + kind + 's/' + entity_id), kind)
                if not selected or selected['uri'] != uri:
                    raise SpotifyAuthError('Spotify could not confirm the supplied item link. Playback was not requested.')
            else:
                selected, problem = self.resolve(name, kind, artist, album)
                if problem:
                    return problem
            before = self.get('/me/player')
            if self.observed(before, binding['id'], selected):
                return {'status': 'success', 'verified': True, 'attempted': False, 'selection': selected}
            body = {'uris': [selected['uri']]} if kind == 'track' else {'context_uri': selected['uri']}
            if self.deadline - time.monotonic() < 5:
                raise SpotifyAuthError('Search used the available time budget. Playback was not requested; try a more specific title or Spotify link.')
            # Exactly one request. Neither acceptance nor an unrelated playing
            # device proves that the selected song/context is playing on this PC.
            self.attempted = True
            response = self.client.put('https://api.spotify.com/v1/me/player/play',
                params={'device_id': binding['id']}, json=body,
                headers={'Authorization': 'Bearer ' + self.record['access_token']}, timeout=self.timeout())
            if response.status_code != 204:
                checked_response(response, 'Spotify playback')
                raise SpotifyAuthError('Spotify returned an unexpected playback response. It was not repeated.')
            deadline = min(self.deadline, time.monotonic() + self.verify_seconds)
            while True:
                state = self.get('/me/player')
                if self.observed(state, binding['id'], selected):
                    return {'status': 'success', 'verified': True, 'attempted': True, 'accepted': True, 'selection': selected}
                if time.monotonic() >= deadline:
                    return {'status': 'requested', 'verified': False, 'attempted': True, 'accepted': True,
                        'selection': selected, 'outcome_unknown': True,
                        'reason': 'Spotify accepted the request, but the selected song or playlist was not confirmed playing on your PC. It was not repeated.'}
                self.sleep(0.3)
        except (SpotifyAuthError, ValueError) as exc:
            return {'status': 'error' if self.attempted else 'blocked', 'verified': False,
                    'attempted': self.attempted, 'outcome_unknown': self.attempted, 'reason': str(exc)}
        except Exception as exc:
            # Exception/HTTP bodies may contain authorization; never emit them.
            return {'status': 'error', 'verified': False, 'attempted': self.attempted,
                    'outcome_unknown': self.attempted,
                    'reason': f'Spotify selection could not be completed ({type(exc).__name__}). Playback was not automatically retried.'}
