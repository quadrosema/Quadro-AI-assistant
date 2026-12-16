import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
import time

import pytest
from langchain_core.messages import AIMessage
from core.agent_contracts import Execution, current_execution, record_evidence
from core.media_backend import SpotifyAdapter, SpotifyAudio, snapshot
from core.media_control import MediaController
from core.media_reporting import summarize_media, media_reply


class Session:
    def __init__(self, source='SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify', behavior='change'):
        self.source_app_user_model_id = source
        self.state, self.title, self.artist, self.album, self.position = 5, 'Track A', 'Artist', 'Album', 30
        self.behavior, self.calls = behavior, []
        self.seek_behavior, self.updated = 'change', 0
        self.flags = {name: True for name in ('play', 'pause', 'next', 'previous', 'restart')}
    def get_playback_info(self):
        controls = {'is_' + op + '_enabled': enabled for op, enabled in self.flags.items() if op != 'restart'}
        controls['is_playback_position_enabled'] = self.flags['restart']
        return NS(playback_status=self.state, controls=NS(**controls))
    async def try_get_media_properties_async(self):
        return NS(title=self.title, artist=self.artist, album_title=self.album)
    def get_timeline_properties(self):
        return NS(position=timedelta(seconds=self.position),
                  last_updated_time=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.updated))
    async def command(self, operation):
        self.calls.append(operation)
        if self.behavior == 'reject':
            return False
        if self.behavior == 'exception':
            raise OSError('Stopped after dispatch')
        if self.behavior == 'change':
            if operation in {'play', 'pause'}:
                self.state = 4 if operation == 'play' else 5
            elif operation == 'next':
                self.title = 'Track B'
            else:
                if self.position > 0:
                    self.position = 0
                else:
                    self.title = 'Previous track'
        elif self.behavior == 'album_only':
            self.album = 'Updated album metadata'
        return True
    async def try_play_async(self): return await self.command('play')
    async def try_pause_async(self): return await self.command('pause')
    async def try_skip_next_async(self): return await self.command('next')
    async def try_skip_previous_async(self): return await self.command('previous')
    async def try_change_playback_position_async(self, ticks):
        assert ticks == 0
        self.calls.append('seek')
        if self.seek_behavior == 'reject': return False
        if self.seek_behavior == 'exception': raise OSError('Seek result unknown')
        if self.seek_behavior == 'change':
            self.position = 0
            self.updated += 1
        elif self.seek_behavior == 'change_track':
            self.title = 'Unexpected different track'
            self.position = 0
        return True


def adapter(sessions, **kwargs):
    return SpotifyAdapter(NS(get_sessions=lambda: sessions), verify_seconds=0.01, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['Spotify', 'Spotify.exe', 'SPOTIFYAB.SPOTIFYMUSIC_ZPDNEKDRZREA0!SPOTIFY'])
async def test_only_exact_spotify_application_is_selected(source):
    target, browser = Session(source), Session('chrome.exe')
    browser.get_playback_info = lambda: (_ for _ in ()).throw(AssertionError('Browser must not be inspected or controlled'))
    result = await adapter([browser, target]).execute('play')
    assert result['verified'] and target.calls == ['play'] and not browser.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('sessions', [[], [Session('chrome.exe')], [Session('NotSpotify.exe')], [Session(), Session('Spotify.exe')]])
async def test_missing_or_ambiguous_target_sends_no_command(sessions):
    result = await adapter(sessions).execute('next')
    assert result['status'] == 'blocked' and all(not s.calls for s in sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['play', 'pause', 'next', 'previous', 'restart'])
async def test_logical_media_operation_is_verified_without_extra_skips(operation):
    session = Session()
    session.state = 4 if operation == 'pause' else 5
    result = await adapter([session]).execute(operation)
    expected = {'previous': ['seek', 'previous'], 'restart': ['seek']}.get(operation, [operation])
    assert result['status'] == 'success' and result['verified'] and session.calls == expected
    if operation == 'previous':
        assert result['snapshot']['title'] == 'Previous track' and result['native_skip_requests'] == 1
    if operation == 'restart':
        assert result['snapshot']['title'] == 'Track A' and result['restarted_current_track']


@pytest.mark.asyncio
async def test_previous_at_paused_zero_uses_one_previous_without_seeking_or_double_skip():
    session = Session()
    session.position = 0
    session.flags['restart'] = False
    result = await adapter([session]).execute('previous')
    assert result['verified'] and result['snapshot']['title'] == 'Previous track'
    assert session.calls == ['previous']


@pytest.mark.asyncio
async def test_previous_while_playing_with_cached_zero_requires_a_fresh_seek_update():
    session = Session()
    session.position, session.state = 0, 4
    result = await adapter([session]).execute('previous')
    assert result['verified'] and session.calls == ['seek', 'previous']
    session = Session()
    session.position, session.state, session.seek_behavior = 0, 4, 'ignore'
    result = await adapter([session]).execute('previous')
    assert result['status'] == 'requested' and not result['verified']
    assert session.calls == ['seek']


@pytest.mark.asyncio
@pytest.mark.parametrize('seek_behavior', ['reject', 'ignore', 'exception', 'change_track'])
async def test_previous_does_not_skip_after_unverified_or_changed_track_preparation(seek_behavior):
    session = Session()
    session.seek_behavior = seek_behavior
    result = await adapter([session]).execute('previous')
    assert result['status'] != 'success' and session.calls == ['seek']


@pytest.mark.asyncio
async def test_previous_does_not_call_restart_a_successful_previous_track():
    session = Session(behavior='unchanged')
    result = await adapter([session]).execute('previous')
    assert result['status'] == 'requested' and not result['verified']
    assert session.calls == ['seek', 'previous']
    assert not result.get('restarted_current_track')


@pytest.mark.asyncio
async def test_restart_never_uses_previous_even_at_zero():
    session = Session()
    session.position = 0
    result = await adapter([session]).execute('restart')
    assert result['verified'] and result['attempted'] is False and not session.calls
    session.state = 4
    result = await adapter([session]).execute('restart')
    assert result['verified'] and session.calls == ['seek']


@pytest.mark.asyncio
async def test_previous_without_seek_support_fails_without_restarting_or_skipping():
    session = Session()
    session.flags['restart'] = False
    result = await adapter([session]).execute('previous')
    assert result['status'] == 'blocked' and not session.calls


def test_previous_and_restart_replies_are_distinct():
    base = {'status': 'success', 'verified': True, 'attempted': True, 'snapshot': {'playback_state': 'playing', 'title': 'Track'}}
    assert 'previous track' in media_reply({**base, 'operation': 'previous'})
    assert 'restarted the current track' in media_reply({**base, 'operation': 'restart', 'restarted_current_track': True})


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,state', [('play', 4), ('pause', 5)])
async def test_already_requested_state_does_not_toggle_or_send_a_command(operation, state):
    session = Session()
    session.state = state
    session.flags[operation] = False
    result = await adapter([session]).execute(operation)
    assert result['verified'] and result['attempted'] is False and not session.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('behavior', ['unchanged', 'album_only'])
async def test_accepted_skip_without_track_evidence_is_not_repeated_or_claimed_complete(behavior):
    session = Session(behavior=behavior)
    result = await adapter([session]).execute('next')
    assert result['status'] == 'requested' and not result['verified'] and result['accepted']
    assert session.calls == ['next']


@pytest.mark.asyncio
@pytest.mark.parametrize('behavior', ['reject', 'exception'])
async def test_rejected_or_failed_command_is_not_success(behavior):
    session = Session(behavior=behavior)
    result = await adapter([session]).execute('play')
    assert result['status'] == 'error' and session.calls == ['play']
    assert result.get('outcome_unknown', False) is (behavior == 'exception')


@pytest.mark.asyncio
async def test_disabled_control_is_not_dispatched():
    session = Session()
    session.flags['next'] = False
    result = await adapter([session]).execute('next')
    assert result['status'] == 'blocked' and not session.calls


@pytest.fixture
def execution():
    execution = Execution(deadline=time.monotonic()+30, max_calls=4, owner='media_chat',
                          user_goal='Pause Spotify', input_source='gui')
    token = current_execution.set(execution)
    try: yield execution
    finally: current_execution.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,level', [('unsupported', None), ('volume', -1), ('volume', 101), ('volume', True), ('volume', 2.5)])
async def test_invalid_control_never_starts_a_worker(execution, operation, level):
    controller = MediaController()
    controller._worker = AsyncMock(side_effect=AssertionError('Invalid operation'))
    assert (await controller.execute(operation, level))['status'] == 'blocked'
    controller._worker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['internal_schedule', 'background_task', 'missing_owner'])
async def test_controls_need_user_conversation_and_reject_automated_sources(execution, source):
    if source == 'missing_owner': execution.owner = ''
    else: execution.input_source = source
    controller = MediaController()
    controller._worker = AsyncMock(side_effect=AssertionError('No dispatch'))
    assert (await controller.execute('next'))['status'] == 'blocked'


@pytest.mark.asyncio
async def test_unknown_skip_is_reserved_and_not_dispatched_twice(execution):
    controller = MediaController()
    controller._worker = AsyncMock(return_value={'status': 'error', 'outcome_unknown': True})
    assert (await controller.execute('next'))['outcome_unknown']
    assert (await controller.execute('next'))['status'] == 'blocked'
    assert controller._worker.await_count == 1


@pytest.mark.asyncio
async def test_media_operations_are_serialized_and_unclean_worker_stops_further_work(execution):
    controller = MediaController()
    active = 0
    async def worker(request):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0.01)
        active -= 1
        return {'status': 'success'}
    controller._worker = AsyncMock(side_effect=worker)
    await asyncio.gather(controller.execute('play'), controller.execute('pause'))
    controller.cleanup_failed = True
    assert (await controller.execute('play'))['status'] == 'blocked'
    assert controller._worker.await_count == 2


class Volume:
    def __init__(self, level): self.level, self.writes = level, []
    def GetMasterVolume(self): return self.level
    def SetMasterVolume(self, value, context): self.writes.append(value); self.level = value
    def GetMute(self): return False


@pytest.fixture
def audio_sessions(monkeypatch):
    import psutil
    from pycaw.pycaw import AudioUtilities
    spotify, game = Volume(0.8), Volume(0.9)
    sessions = [NS(State=1, ProcessId=11, InstanceIdentifier='spotify-audio', SimpleAudioVolume=spotify),
                NS(State=1, ProcessId=22, InstanceIdentifier='game-audio', SimpleAudioVolume=game)]
    monkeypatch.setattr(AudioUtilities, 'GetAllSessions', lambda: sessions)
    monkeypatch.setattr(psutil, 'Process', lambda pid: NS(name=lambda: 'Spotify.exe' if pid == 11 else 'Game.exe', create_time=lambda: 1))
    return sessions, spotify, game


def test_only_spotify_app_mixer_is_changed_and_read_back(audio_sessions):
    sessions, spotify, game = audio_sessions
    result = SpotifyAudio().set_level(30)
    assert result['verified'] and result['actual_levels'] == [30] and spotify.writes == [0.3]
    assert game.level == 0.9 and not game.writes
    result = SpotifyAudio().set_level(30)
    assert result['attempted'] is False and spotify.writes == [0.3]


def test_no_spotify_audio_has_no_master_volume_fallback(audio_sessions):
    sessions, spotify, game = audio_sessions
    sessions.pop(0)
    assert SpotifyAudio().set_level(30)['status'] == 'blocked'
    assert not spotify.writes and not game.writes


@pytest.mark.asyncio
async def test_spotify_volume_request_cannot_call_master_volume_tool(execution, monkeypatch):
    from tools import system_tools
    execution.user_goal = 'Set Spotify volume to 30 percent'
    call = AsyncMock(side_effect=AssertionError('Master mixer must not be touched'))
    monkeypatch.setattr(system_tools, '_call_com', call)
    result = json.loads(await system_tools.set_volume.ainvoke({'level': 30}))
    assert result['status'] == 'blocked' and 'spotify_volume' in result['reason']
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_master_volume_still_works_in_compound_request(execution, monkeypatch):
    from tools import system_tools
    execution.user_goal = 'Pause Spotify and set system volume to 20 percent'
    call = AsyncMock(return_value='{"status":"success"}')
    monkeypatch.setattr(system_tools, '_call_com', call)
    result = json.loads(await system_tools.set_volume.ainvoke({'level': 20}))
    assert result['status'] == 'success'
    call.assert_awaited_once()


@pytest.mark.parametrize('status', ['requested', 'error', 'blocked'])
def test_generated_success_cannot_override_unverified_media_evidence(status):
    entry = record_evidence('spotify_control', 'x', {}, {'status': status, 'verified': False,
        'reason': 'The playback change was not observed.'}).model_dump()
    record = {'status': 'succeeded', 'summary': 'Successfully changed the track!', 'evidence': [entry]}
    summarize_media(record, 'Next track')
    assert record['status'] != 'succeeded' and record['media_checked']
    assert record['summary'] == 'The playback change was not observed.'


@pytest.mark.asyncio
async def test_actual_os_subgraph_uses_spotify_tool_in_background_mode(monkeypatch):
    from core.nodes import os_agent
    from tools import media_tools
    from core.control_policy import policy
    policy.set_enabled(True)
    monkeypatch.setattr(media_tools.media, 'execute', AsyncMock(return_value={'status': 'success', 'verified': True,
        'operation': 'pause', 'attempted': True, 'focus_unchanged': True, 'snapshot': {'playback_state': 'paused', 'title': 'Observed track'}}))
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[AIMessage(content='', tool_calls=[{'id': 'pause', 'name': 'spotify_control', 'args': {'operation': 'pause'}}]),
                                           AIMessage(content='Invented song is playing')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': 'Pause Spotify without switching windows', 'session_id': 'media_chat', 'input_source': 'gui'})
    result = result['completed_subtasks'][0]
    assert result['status'] == 'succeeded' and result['media_checked']
    assert 'paused' in result['summary'] and 'Observed track' in result['summary'] and 'Invented' not in result['summary']


@pytest.mark.asyncio
async def test_supervisor_finishes_with_checked_media_result(monkeypatch):
    from core.nodes import supervisor_node
    driver = MagicMock(ainvoke=AsyncMock(side_effect=AssertionError('Do not rewrite checked media state')))
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    result = await supervisor_node.run_supervisor({'goal': 'Pause Spotify', 'dispatch_count': 1,
        'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Pause Spotify', 'depends_on': []}],
        'completed_subtasks': [{'task_id': 't1', 'status': 'succeeded', 'media_checked': True, 'summary': 'Spotify is paused.'}]})
    assert result['messages'][0].content == 'Spotify is paused.'


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'error', 'cancel'])
@pytest.mark.parametrize('direction', ['next', 'previous'])
async def test_skip_guard_survives_fresh_specialist_executions(execution, outcome, direction):
    controller = MediaController()
    execution.request_id = 'one-user-request'
    if outcome == 'cancel':
        controller._worker = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await controller.execute(direction)
    else:
        controller._worker = AsyncMock(return_value={'status': outcome, 'verified': outcome == 'success',
            'attempted': True, 'snapshot': {'title': 'Track B'},
            **({'outcome_unknown': True} if outcome == 'error' else {})})
        await controller.execute(direction)
    fresh = Execution(deadline=time.monotonic()+30, max_calls=4, owner=execution.owner,
                      request_id=execution.request_id, input_source='gui')
    token = current_execution.set(fresh)
    try:
        result = await controller.execute(direction)
    finally:
        current_execution.reset(token)
    assert controller._worker.await_count == 1
    assert result['duplicate_suppressed'] and result['attempted'] is False
    if outcome == 'success':
        assert result['verified'] and 'no additional skip was sent' in media_reply(result)
    else:
        assert result['outcome_unknown']


@pytest.mark.asyncio
async def test_identical_command_in_new_user_request_or_chat_is_allowed(execution):
    controller = MediaController()
    controller._worker = AsyncMock(return_value={'status': 'success', 'verified': True})
    execution.request_id = 'first-input'
    await controller.execute('next')
    execution.request_id = 'second-input'
    await controller.execute('next')
    execution.owner = 'different-chat'
    await controller.execute('next')
    assert controller._worker.await_count == 3


@pytest.mark.asyncio
async def test_fragmented_spotify_plan_is_combined_before_dispatch(monkeypatch):
    from core.nodes import supervisor_node
    plan = [{'id': 't1', 'agent': 'os_agent', 'task': 'Play Spotify and skip to the next track', 'depends_on': []},
            {'id': 't2', 'agent': 'os_agent', 'task': 'Skip to the next track on Spotify', 'depends_on': ['t1']}]
    driver = MagicMock()
    driver.bind.return_value = driver
    driver.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({
        'next': 'os_agent', 'task_id': 't1', 'task': plan[0]['task'], 'plan': plan})))
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    goal = '“Play Spotify, then skip to the next track.'
    result = await supervisor_node.run_supervisor({'goal': goal})
    assert len(result['task_plan']) == 1 and result['supervisor_task'] == goal


@pytest.mark.parametrize('other', [
    {'id': 't2', 'agent': 'os_agent', 'task': 'Open Spotify', 'depends_on': []},
    {'id': 't2', 'agent': 'os_agent', 'task': 'Read the Notepad editor', 'depends_on': []},
    {'id': 't2', 'agent': 'research_agent', 'task': 'Research music news', 'depends_on': []}])
def test_media_consolidation_preserves_unrelated_task_boundaries(other):
    from core.task_plan import consolidate_media_plan
    plan = [{'id': 't1', 'agent': 'os_agent', 'task': 'Play Spotify', 'depends_on': []}, other]
    assert consolidate_media_plan(plan, 'Play Spotify then do the other task') == plan


@pytest.mark.asyncio
async def test_actual_os_subgraphs_share_skip_guard_but_new_user_input_can_skip_again(monkeypatch):
    from core.nodes import os_agent
    from tools import media_tools
    controller = MediaController()
    dispatched = []
    async def worker(request):
        dispatched.append(request['operation'])
        return {'status': 'success', 'verified': True, 'attempted': True, 'focus_unchanged': True,
                'snapshot': {'playback_state': 'playing', 'title': 'Track B'}}
    controller._worker = AsyncMock(side_effect=worker)
    monkeypatch.setattr(media_tools, 'media', controller)
    def call(operation):
        return {'id': operation, 'name': 'spotify_control', 'args': {'operation': operation}}
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[call('play'), call('next')]), AIMessage(content='Done'),
        AIMessage(content='', tool_calls=[call('next')]), AIMessage(content='Done'),
        AIMessage(content='', tool_calls=[call('next')]), AIMessage(content='Done')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    state = {'goal': 'Play Spotify then skip once', 'session_id': 'media_chat', 'request_id': 'input-1', 'input_source': 'gui'}
    await os_agent.run_os_agent({**state, 'supervisor_task_id': 't1'})
    duplicate = await os_agent.run_os_agent({**state, 'supervisor_task_id': 't2'})
    assert dispatched == ['play', 'next']
    evidence = duplicate['completed_subtasks'][0]['evidence'][0]
    assert json.loads(evidence['result'])['duplicate_suppressed']
    await os_agent.run_os_agent({**state, 'request_id': 'input-2'})
    assert dispatched == ['play', 'next', 'next']
