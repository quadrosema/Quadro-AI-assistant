"""Read-only diagnosis of requested Spotify names. Never requests playback."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.spotify_auth import TokenStore, http_client, valid_record
from core.spotify_selection import display


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--playlist', default='')
    parser.add_argument('--track', default='')
    parser.add_argument('--artist', default='')
    parser.add_argument('--resolve', action='store_true', help='Run matching only; never start playback')
    args = parser.parse_args()
    try:
        with http_client() as client:
            record = valid_record(client, TokenStore())
            headers = {'Authorization': 'Bearer ' + record['access_token']}
            if args.playlist:
                response = client.get('https://api.spotify.com/v1/me/playlists', params={'limit': 50}, headers=headers)
                response.raise_for_status()
                items = response.json().get('items', [])
                print(json.dumps({'playlist_count': len(items),
                    'fields': sorted(items[0]) if items else [],
                    'near_names': [{'name': display(i.get('name')), 'type': i.get('type'),
                                    'has_uri': bool(i.get('uri')), 'has_id': bool(i.get('id'))}
                                   for i in items if args.playlist.casefold() in str(i.get('name', '')).casefold()]}, ensure_ascii=False))
            if args.track:
                query = 'track:"' + args.track.replace('"', ' ') + '"'
                if args.artist:
                    query += ' artist:"' + args.artist.replace('"', ' ') + '"'
                response = client.get('https://api.spotify.com/v1/search', params={'q': query, 'type': 'track', 'limit': 10}, headers=headers)
                response.raise_for_status()
                print(json.dumps({'tracks': [{'name': display(i.get('name')), 'artists': [display(a.get('name')) for a in i.get('artists', [])],
                    'album': display((i.get('album') or {}).get('name')), 'isrc': (i.get('external_ids') or {}).get('isrc'),
                    'duration_ms': i.get('duration_ms')}
                    for i in response.json().get('tracks', {}).get('items', [])]}, ensure_ascii=False))
            if args.resolve:
                from core.spotify_selection import SelectionAdapter
                selected, problem = SelectionAdapter(client, record).resolve(args.playlist or args.track,
                    'playlist' if args.playlist else 'track', args.artist)
                print(json.dumps({'resolved': selected, 'problem': problem}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print('Read-only Spotify diagnostic failed (' + type(exc).__name__ + '). No credentials were printed.')
        return 1


if __name__ == '__main__':
    sys.exit(main())
