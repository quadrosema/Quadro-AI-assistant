"""User-facing Spotify replies grounded in observed media state."""
import json


def media_reply(data, goal=''):
    if data.get('action_verified') and data.get('focus_unchanged') is False:
        return 'The Spotify result was verified, but foreground changed during the operation. The background check failed.'
    if data.get('status') != 'success' or not data.get('verified'):
        reply = data.get('reason', 'Spotify could not be verified. No automatic repeat will be made.')
        if data.get('clarification_required') and data.get('candidates'):
            choices = data['candidates'][:5]
            artists = [', '.join(c.get('artists', [])) for c in choices]
            if all(artists) and len(set(artists)) == len(artists):
                return 'Which artist: ' + '; '.join(artists) + '?'
            return 'Which version: ' + '; '.join(c['name'] + (' — ' + c['album'] if c.get('album') else '') for c in choices) + '?'
        if data.get('operation') == 'select' and data.get('candidates'):
            options = []
            for item in data['candidates'][:5]:
                label = item['name']
                if item.get('artists'):
                    label += ' by ' + ', '.join(item['artists'])
                if item.get('album'):
                    label += ' (' + item['album'] + ')'
                options.append(label + ': ' + item['url'])
            reply += '\n' + '\n'.join(options)
        return reply
    if data.get('duplicate_suppressed'):
        if data.get('operation') == 'select':
            return 'The requested Spotify selection was already verified; no additional playback request was sent.'
        return 'The requested skip was already verified; no additional skip was sent.'
    op, state = data.get('operation'), data.get('snapshot', {})
    if op == 'select':
        selected = data['selection']
        reply = ('Already playing ' if data.get('attempted') is False else 'Playing ') + '"' + selected['name'] + '"'
        if selected.get('artists'):
            reply += ' by ' + ', '.join(selected['artists'])
        return reply + ' on your PC.'
    if op == 'volume':
        return f"Spotify volume is {data['level']}%." + (' Its audio session is still muted.' if data.get('muted') else '')
    if op == 'restart' and data.get('restarted_current_track'):
        reply = ('Spotify is already at the beginning of the current track.' if data.get('attempted') is False
                 else 'Spotify restarted the current track.')
    elif op in {'play', 'pause'}:
        reply = 'Spotify is ' + ('already ' if data.get('attempted') is False else '') + state.get('playback_state', 'unknown') + '.'
    elif op in {'next', 'previous'}:
        reply = ('Skipped to the next track.' if op == 'next' else 'Moved to the previous track.')
        if state.get('playback_state') != 'playing':
            reply += ' Spotify is ' + state.get('playback_state', 'unknown') + '.'
    else:
        reply = 'Spotify is ' + state.get('playback_state', 'unknown') + '.'
    if state.get('title'):
        reply += ' "' + state['title'] + '"' + (' by ' + state['artist'] if state.get('artist') else '') + '.'
    elif op == 'status':
        reply += ' Track information is unavailable.'
    if op == 'status' and 'volume' in goal.lower():
        volume = data.get('volume', {})
        levels = sorted(set(volume.get('levels', [])))
        reply += (' Spotify app volume: ' + ', '.join(str(level) + '%' for level in levels) + '.' if levels else
                  ' Spotify app volume is unavailable on the default audio output.')
        if volume.get('muted'):
            reply += ' Its audio session is muted.'
    return reply


def summarize_media(record, goal):
    evidence = record.get('evidence', [])
    if not evidence or any(e.get('tool') not in {'spotify_status', 'spotify_control', 'spotify_volume', 'spotify_play_named', 'spotify_play_link'} for e in evidence):
        return
    replies = []
    for item in evidence:
        try:
            data = json.loads(item['result'])
        except (ValueError, TypeError):
            data = {'status': 'error', 'reason': 'Spotify returned no usable state evidence.'}
        if data.get('status') != 'success' or not data.get('verified'):
            record['status'] = 'blocked' if data.get('status') == 'blocked' else 'partial'
        replies.append(media_reply(data, goal))
    record['summary'] = '\n'.join(dict.fromkeys(replies))
    record['media_checked'] = True
