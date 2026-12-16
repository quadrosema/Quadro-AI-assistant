import asyncio
from copy import deepcopy
import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.agent_contracts import Execution, current_execution, record_evidence
from core.media_control import MediaController
from core.media_reporting import media_reply, summarize_media
from core.spotify_account import AccountController
from core.spotify_auth import token_record, SCOPES
from core.spotify_selection import SelectionAdapter, spotify_uri

ITEM_ID = 'A' * 22
OTHER_ID = 'B' * 22


def item(kind='track', name='Imagine', entity_id=ITEM_ID, artist='John Lennon'):
    return {'type': kind, 'name': name, 'uri': f'spotify:{kind}:{entity_id}',
            'artists': [{'name': artist}], 'album': {'name': 'Imagine'}}


def record():
    value = token_record({'access_token': 'private-access', 'refresh_token': 'private-refresh',
        'token_type': 'Bearer', 'expires_in': 3600, 'scope': ' '.join(SCOPES)}, 'a' * 32)
    value['target_device'] = {'id': 'this-pc', 'name': 'My PC'}
    return value


def scenario(*, items=None, kind='track', matches_state=True, device='this-pc',
             restricted=False, put_status=204, preplaying=False, context=None):
    calls, writes = [], []
    def handle(request):
        calls.append(request)
        assert request.url.host == 'api.spotify.com'
        assert request.headers['Authorization'] == 'Bearer private-access'
        path = request.url.path
        if path.endswith('/devices'):
            return httpx.Response(200, json={'devices': [
                {'id': device, 'name': 'My PC', 'type': 'Computer', 'is_restricted': restricted},
                {'id': 'phone', 'type': 'Smartphone', 'is_restricted': False}]})
        if path.endswith('/search'):
            return httpx.Response(200, json={kind + 's': {'items': [item(kind)] if items is None else items, 'next': None}})
        if path.endswith('/playlists'):
            return httpx.Response(200, json={'items': [item('playlist', 'My Playlist')] if items is None else items, 'next': None})
        if path.endswith('/play'):
            assert request.method == 'PUT'
            assert request.url.params['device_id'] == 'this-pc'
            writes.append(json.loads(request.content))
            return httpx.Response(put_status, json=None if put_status == 204 else {'error': 'private-secret-body'})
        if path.endswith('/player'):
            playing = bool(writes) or preplaying
            return httpx.Response(200, json={'device': {'id': 'this-pc' if matches_state else 'phone'},
                'is_playing': playing, 'item': item(),
                'context': {'uri': context or f'spotify:{kind}:{ITEM_ID}'}})
        if '/v1/' + kind + 's/' in path:
            return httpx.Response(200, json=item(kind))
        raise AssertionError('Unexpected endpoint: ' + path)
    client = httpx.Client(transport=httpx.MockTransport(handle))
    return client, calls, writes


def test_named_track_searches_matches_targets_pc_and_reads_back():
    client, calls, writes = scenario()
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name='Imagine', artist='John Lennon')
    assert result['status'] == 'success' and result['verified'] and result['attempted']
    assert writes == [{'uris': ['spotify:track:' + ITEM_ID]}]
    assert result['selection']['artists'] == ['John Lennon']
    assert 'private-' not in json.dumps(result)
    assert calls[1].url.params['type'] == 'track'


@pytest.mark.parametrize('kind,name', [('playlist', 'My Playlist'), ('artist', 'Imagine'), ('album', 'Imagine')])
def test_contexts_use_context_uri_and_require_matching_context(kind, name):
    client, calls, writes = scenario(kind=kind)
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name=name, kind=kind)
    assert result['verified']
    assert writes == [{'context_uri': f'spotify:{kind}:{ITEM_ID}'}]
    if kind == 'playlist':
        assert not any(request.url.path.endswith('/search') for request in calls)


def test_already_playing_exact_item_is_noop():
    client, _, writes = scenario(preplaying=True)
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name='Imagine', artist='John Lennon')
    assert result['verified'] and result['attempted'] is False and not writes
    assert media_reply({**result, 'operation': 'select'}).startswith('Already playing')


@pytest.mark.parametrize('binding', [None, {}])
def test_missing_pc_binding_never_sends_network_request(binding):
    value = record()
    value['target_device'] = binding
    def fail(request): raise AssertionError('Network must not be used before PC binding')
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        result = SelectionAdapter(client, value).execute(name='Imagine')
    assert result['status'] == 'blocked' and result['attempted'] is False


@pytest.mark.parametrize('device,restricted', [('different-pc', False), ('this-pc', True)])
def test_absent_or_restricted_pc_never_falls_back_to_phone(device, restricted):
    client, calls, writes = scenario(device=device, restricted=restricted)
    with client:
        result = SelectionAdapter(client, record()).execute(name='Imagine')
    assert result['status'] == 'blocked' and not writes
    assert len(calls) == 1


def test_ambiguous_song_requires_user_artist_or_link_without_playback():
    client, _, writes = scenario(items=[item(), item(entity_id=OTHER_ID, artist='Other artist')])
    with client:
        result = SelectionAdapter(client, record()).execute(name='Imagine')
    assert result['status'] == 'blocked' and len(result['candidates']) == 2 and not writes
    reply = media_reply({**result, 'operation': 'select'})
    assert reply == 'Which artist: John Lennon; Other artist?'
    assert 'https://' not in reply


def test_artist_disambiguates_song_without_picking_first_search_result():
    client, _, writes = scenario(items=[item(entity_id=OTHER_ID, artist='Other artist'), item()])
    with client:
        result = SelectionAdapter(client, record()).execute(name='Imagine', artist='John Lennon')
    assert result['verified'] and writes == [{'uris': ['spotify:track:' + ITEM_ID]}]


def test_not_found_never_uses_near_match_or_resumes():
    client, _, writes = scenario(items=[item(name='Imagine - Live')])
    with client:
        result = SelectionAdapter(client, record()).execute(name='Imagine')
    assert result['status'] == 'blocked' and not writes


def test_playlist_pagination_finds_later_match_without_following_untrusted_next_url():
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.params['offset'] == '0':
            return httpx.Response(200, json={'items': [item('playlist', 'Unrelated')], 'next': 'https://untrusted.invalid'})
        return httpx.Response(200, json={'items': [item('playlist', 'Wanted')], 'next': None})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        selected, error = SelectionAdapter(client, record()).resolve('Wanted', 'playlist')
    assert selected['name'] == 'Wanted' and error is None and len(calls) == 2
    assert all(request.url.host == 'api.spotify.com' for request in calls)


def test_truncated_library_cannot_claim_unique_playlist():
    def handle(request):
        return httpx.Response(200, json={'items': [item('playlist', 'Wanted')], 'next': 'more'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        selected, error = SelectionAdapter(client, record()).resolve('Wanted', 'playlist')
    assert selected is None and error['search_limited'] and error['status'] == 'blocked'


def test_wrong_device_playing_matching_track_never_verifies_and_does_not_retry():
    client, _, writes = scenario(matches_state=False)
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name='Imagine')
    assert result['status'] == 'requested' and not result['verified'] and len(writes) == 1


def test_right_track_in_wrong_context_does_not_verify_playlist():
    client, _, writes = scenario(kind='playlist', context='spotify:playlist:' + OTHER_ID)
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name='My Playlist', kind='playlist')
    assert result['status'] == 'requested' and len(writes) == 1


@pytest.mark.parametrize('status', [403, 429, 500])
def test_playback_errors_are_safe_and_never_retried(status):
    client, _, writes = scenario(put_status=status)
    with client:
        result = SelectionAdapter(client, record(), verify_seconds=0).execute(name='Imagine')
    assert result['status'] == 'error' and len(writes) == 1
    assert 'private-' not in json.dumps(result)


def test_timeout_after_playback_dispatch_is_unknown_without_retry():
    client, _, _ = scenario()
    def timeout(*args, **kwargs): raise httpx.ReadTimeout('private-access')
    client.put = timeout
    with client:
        result = SelectionAdapter(client, record()).execute(name='Imagine')
    assert result['outcome_unknown'] and result['attempted']
    assert 'private-' not in json.dumps(result)


@pytest.mark.parametrize('value', ['http://open.spotify.com/track/' + ITEM_ID,
    'https://evil.invalid/track/' + ITEM_ID, 'https://open.spotify.com.evil/track/' + ITEM_ID,
    'spotify:track:../bad', 'https://open.spotify.com/track/' + ITEM_ID + '#bad'])
def test_bad_uri_rejected(value):
    with pytest.raises(ValueError): spotify_uri(value)


@pytest.fixture
def execution():
    value = Execution(deadline=time.monotonic() + 30, max_calls=4, owner='spotify-chat',
        request_id='input-1', input_source='gui', user_goal='Play Imagine by John Lennon on Spotify')
    token = current_execution.set(value)
    try: yield value
    finally: current_execution.reset(token)


@pytest.mark.asyncio
async def test_selection_repeated_across_specialist_dispatches_runs_once(execution):
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(return_value={'status': 'success', 'verified': True, 'attempted': True,
        'selection': {'name': 'Imagine', 'kind': 'track'}})
    first = await controller.execute(name='Imagine', artist='John Lennon')
    # A fresh Execution would carry these same runtime owner/input identifiers.
    token = current_execution.set(deepcopy(execution))
    try: second = await controller.execute(name='Imagine', artist='John Lennon')
    finally: current_execution.reset(token)
    assert first['verified'] and second['duplicate_suppressed']
    controller._worker.assert_awaited_once()
    execution.request_id = 'new-input'
    await controller.execute(name='Imagine')
    assert controller._worker.await_count == 2


@pytest.mark.asyncio
async def test_unknown_selection_and_native_resume_cannot_replay(execution):
    native = MediaController()
    controller = AccountController(media_controller=native)
    controller._worker = AsyncMock(return_value={'status': 'error', 'verified': False, 'outcome_unknown': True})
    native._worker = AsyncMock()
    await controller.execute(name='Imagine')
    assert (await controller.execute(name='Imagine'))['duplicate_suppressed']
    assert (await native.execute('play'))['status'] == 'blocked'
    native._worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_retains_selection_reservation(execution):
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError): await controller.execute(name='Imagine')
    result = await controller.execute(name='Imagine')
    assert result['duplicate_suppressed'] and result['outcome_unknown']
    controller._worker.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source,goal', [('internal_schedule', 'Play Imagine'),
    ('background_task', 'Play Imagine'), ('gui', 'What is playing on Spotify?')])
async def test_automated_and_read_only_requests_cannot_play(execution, source, goal):
    execution.input_source, execution.user_goal = source, goal
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock()
    assert (await controller.execute(name='Imagine'))['status'] == 'blocked'
    controller._worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_link_must_come_from_current_user_not_model(execution):
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(return_value={'status': 'success', 'verified': True, 'attempted': True})
    assert (await controller.execute(uri='spotify:track:' + ITEM_ID))['status'] == 'blocked'
    controller._worker.assert_not_awaited()
    execution.user_goal = 'Play https://open.spotify.com/track/' + ITEM_ID + '?si=example'
    await controller.execute(uri='spotify:track:' + ITEM_ID)
    controller._worker.assert_awaited_once()


def test_selection_summary_is_checked_not_model_invented():
    evidence = record_evidence('spotify_play_named', 'x', {}, {'status': 'success', 'operation': 'select',
        'verified': True, 'attempted': True, 'selection': {'name': 'Imagine', 'artists': ['John Lennon']}})
    result = {'status': 'succeeded', 'summary': 'Invented wrong song', 'evidence': [evidence.model_dump()]}
    summarize_media(result, 'Play Imagine')
    assert result['media_checked'] and result['summary'] == 'Playing "Imagine" by John Lennon on your PC.'


@pytest.mark.asyncio
async def test_real_os_subgraph_preserves_ambiguous_options_without_fallback(monkeypatch):
    from langchain_core.messages import AIMessage
    from core.nodes import os_agent
    from tools.media_tools import account
    options = [item(), item(entity_id=OTHER_ID, artist='Other artist')]
    from core.spotify_selection import candidate
    response = {'status': 'blocked', 'operation': 'select', 'verified': False,
        'reason': 'More than one match was found.', 'candidates': [candidate(i, 'track') for i in options]}
    monkeypatch.setattr(account, 'execute', AsyncMock(return_value=response))
    model = MagicMock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[
        {'id': 'select', 'name': 'spotify_play_named', 'args': {'name': 'Imagine'}}]), AIMessage(content='Done')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: model)
    result = await os_agent.run_os_agent({'goal': 'Play Imagine on Spotify', 'session_id': 'test-selection',
        'request_id': 'test-input', 'input_source': 'gui'})
    subtask = result['completed_subtasks'][0]
    assert subtask['media_checked'] and subtask['status'] == 'blocked'
    assert 'Other artist' in subtask['summary'] and 'https://open.spotify.com/' in subtask['summary']


def test_binding_pc_is_explicit_read_only_and_survives_refresh(monkeypatch):
    from tools.link_spotify import bind_pc
    value = record()
    value.pop('target_device')
    store = MagicMock()
    client, _, writes = scenario()
    monkeypatch.setattr('builtins.input', lambda prompt: '1')
    with client: bind_pc(client, store, value)
    assert store.save.call_args.args[0]['target_device']['id'] == 'this-pc' and not writes
    refreshed = token_record({'access_token': 'new', 'token_type': 'Bearer', 'expires_in': 3600}, 'a' * 32, value)
    assert refreshed['target_device'] == value['target_device']


def test_expired_search_budget_does_not_start_playback():
    client, _, writes = scenario()
    with client:
        result = SelectionAdapter(client, record(), budget_seconds=0).execute(name='Imagine')
    assert result['status'] == 'blocked' and not writes and result['attempted'] is False


def test_insufficient_verification_budget_blocks_before_mutation():
    client, _, writes = scenario()
    with client:
        result = SelectionAdapter(client, record(), budget_seconds=3).execute(name='Imagine')
    assert result['status'] == 'blocked' and not writes and result['attempted'] is False


def test_worker_counts_focus_change_as_background_failure(monkeypatch):
    from core import spotify_account_worker, spotify_auth
    import win32gui
    client, _, writes = scenario()
    monkeypatch.setattr(spotify_auth, 'http_client', lambda: client)
    monkeypatch.setattr(spotify_auth, 'valid_record', lambda client, store: record())
    handles = iter([100, 200])
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: next(handles))
    result = spotify_account_worker.run({'action': 'spotify_select', 'selection': {'name': 'Imagine'}})
    assert result['status'] == 'error' and result['action_verified'] and not result['verified']
    assert result['focus_unchanged'] is False and len(writes) == 1


@pytest.mark.parametrize('request_title,actual_title', [
    ('dont stop the music', "Don't Stop The Music"),
    ('dont stop the music', 'Don’t Stop The Music'),
    ('VIBIN', 'vibin 🔥'), ('Beyonce', 'Beyoncé'),
])
def test_punctuation_case_accents_and_decoration_do_not_hide_matches(request_title, actual_title):
    client, _, _ = scenario(items=[item(name=actual_title)])
    with client:
        selected, error = SelectionAdapter(client, record()).resolve(request_title, 'track')
    assert selected['name'] == actual_title and error is None


def test_sinatra_default_editions_are_one_choice_and_duet_is_not_solo():
    solo, compilation, duet = item(name='My Way', artist='Frank Sinatra'), item(name='My Way', entity_id=OTHER_ID, artist='Frank Sinatra'), item(name='My Way', entity_id='C' * 22, artist='Frank Sinatra')
    compilation['album'] = {'name': 'Ultimate Sinatra'}
    duet['artists'].append({'name': 'Luciano Pavarotti'})
    client, _, _ = scenario(items=[duet, solo, compilation])
    with client:
        selected, error = SelectionAdapter(client, record()).resolve('my way', 'track', 'Frank Sinatra')
    assert selected['uri'] == solo['uri'] and selected['artists'] == ['Frank Sinatra'] and error is None


def test_explicit_album_is_respected_instead_of_default_edition():
    original, compilation = item(), item(entity_id=OTHER_ID)
    compilation['album'] = {'name': 'Compilation'}
    client, _, _ = scenario(items=[original, compilation])
    with client:
        selected, error = SelectionAdapter(client, record()).resolve('Imagine', 'track', 'John Lennon', 'Compilation')
    assert selected['uri'] == compilation['uri'] and error is None


def test_live_recording_is_not_collapsed_into_studio_recording():
    studio, live = item(), item(entity_id=OTHER_ID)
    live['album'] = {'name': 'Live in New York'}
    client, _, _ = scenario(items=[studio, live])
    with client:
        selected, error = SelectionAdapter(client, record()).resolve('Imagine', 'track', 'John Lennon')
    assert selected is None and error['clarification_required'] and len(error['candidates']) == 2


@pytest.mark.asyncio
async def test_explicit_playlist_request_repairs_wrong_model_kind_and_name(execution):
    execution.user_goal = 'Play my vibin playlist on Spotify.'
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(return_value={'status': 'blocked', 'attempted': False})
    await controller.execute(name='my vibin playlist', kind='track')
    selection = controller._worker.call_args.args[0]['selection']
    assert selection['kind'] == 'playlist' and selection['name'] == 'vibin'


def choices():
    from core.spotify_selection import candidate
    return [candidate(item(name='My Way', artist='Frank Sinatra'), 'track'),
            candidate(item(name='My Way', entity_id=OTHER_ID, artist='Limp Bizkit'), 'track')]


def ambiguous_result():
    return {'status': 'blocked', 'attempted': False, 'verified': False,
            'clarification_required': True, 'candidates': choices(), 'reason': 'More than one match was found.'}


@pytest.mark.asyncio
@pytest.mark.parametrize('answer,expected', [('Frank Sinatra', ITEM_ID), ('by Frank Sinatra', ITEM_ID),
                                           ('the first one', ITEM_ID), ('2', OTHER_ID)])
async def test_artist_or_ordinal_reply_selects_only_that_chats_pending_choice(execution, answer, expected):
    execution.user_goal = 'Play My Way'
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(side_effect=[ambiguous_result(), {'status': 'success', 'verified': True, 'attempted': True}])
    await controller.execute(name='My Way')
    execution.request_id, execution.user_goal = 'artist-answer', answer
    # Model misinterpreted the bare artist as a fresh artist selection. The
    # controller restores the prior user-requested song, not new artist radio.
    result = await controller.execute(name='Frank Sinatra', kind='artist')
    selection = controller._worker.call_args.args[0]['selection']
    assert result['verified'] and selection['uri'] == 'spotify:track:' + expected
    assert execution.owner not in controller.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('condition', ['other_chat', 'expired', 'unrelated', 'cancelled'])
async def test_unrelated_stale_cancelled_or_other_chat_cannot_replay_pending_selection(execution, condition):
    execution.user_goal = 'Play My Way'
    controller = AccountController(media_controller=MediaController())
    controller._worker = AsyncMock(return_value=ambiguous_result())
    await controller.execute(name='My Way')
    if condition == 'other_chat': execution.owner = 'other-chat'
    if condition == 'expired': controller.pending[execution.owner]['time'] -= 121
    if condition in {'unrelated', 'cancelled'}:
        controller.begin_turn(execution.owner, 'intervening', 'What time is it?' if condition == 'unrelated' else 'Never mind')
    execution.request_id, execution.user_goal = 'new-input', 'Frank Sinatra'
    result = await controller.execute(name='My Way', artist='Frank Sinatra')
    assert result['status'] == 'blocked'
    controller._worker.assert_awaited_once()


@pytest.mark.asyncio
async def test_supervisor_asks_clarification_without_generic_failure_prefix(monkeypatch):
    from core.nodes import supervisor_node
    receipt = ambiguous_result()
    receipt['operation'] = 'select'
    subtask = {'task_id': 't1', 'agent': 'os_agent', 'status': 'blocked', 'media_checked': True,
               'summary': media_reply(receipt), 'evidence': [{'result': json.dumps(receipt)}]}
    result = await supervisor_node.run_supervisor({'goal': 'Play My Way', 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Play My Way', 'depends_on': []}],
        'completed_subtasks': [subtask]})
    assert result['messages'][0].content == 'Which artist: Frank Sinatra; Limp Bizkit?'
