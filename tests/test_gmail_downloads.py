import asyncio
import base64
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import gmail_downloads as downloads
from core.gmail_reading import GmailAPI, GmailReads
from tests.test_gmail_reading import read_record, message


def attachment(name='report.txt', raw=b'PRIVATE FILE CONTENT', *, external=True):
    return {'partId': '1', 'filename': name, 'mimeType': 'text/plain',
        'body': {'size': len(raw), **({'attachmentId': 'private_attachment_ref'} if external else
            {'data': base64.urlsafe_b64encode(raw).decode().rstrip('=')})}}


class Harness:
    def __init__(self, *, parts=None, now=time.monotonic):
        self.doc = message()
        self.doc['payload']['mimeType'] = 'multipart/mixed'
        self.doc['payload']['parts'] = parts if parts is not None else [attachment()]
        self.calls = []
        self.account = read_record()
        self.raw = b'PRIVATE FILE CONTENT'
        self.download_override = None
        self.on_download = None
        self.on_manifest = None
        @contextmanager
        def opener():
            with httpx.Client(transport=httpx.MockTransport(self.transport)) as client:
                yield GmailAPI(client, self.account)
        self.reads = GmailReads(opener, now=now)
        self.manager = downloads.GmailDownloads(self.reads, opener, now=now)
        self.reads.search(owner='one', goal='Find Gmail emails')
        self.run('List attachments from email 1', 'setup')

    def transport(self, request):
        self.calls.append(request)
        if request.url.path.endswith('/messages'):
            return httpx.Response(200, json={'messages': [{'id': 'abc1'}]})
        if '/attachments/' in request.url.path:
            if self.on_download: self.on_download()
            body = self.download_override or {'size': len(self.raw), 'data': base64.urlsafe_b64encode(self.raw).decode().rstrip('=')}
            return httpx.Response(200, json=body)
        doc = copy.deepcopy(self.doc)
        if request.url.params.get('format') == 'full' and 'data' not in request.url.params.get('fields', ''):
            if self.on_manifest: self.on_manifest()
            def redact(part):
                part.get('body', {}).pop('data', None)
                for p in part.get('parts', []): redact(p)
            redact(doc['payload'])
        return httpx.Response(200, json=doc)

    def run(self, goal, request='request', *, owner='one', cancelled=None):
        return self.manager.execute(owner=owner, goal=goal, request_id=request, cancelled=cancelled)


def test_listing_is_metadata_only_bounded_and_private():
    h = Harness()
    result = h.run('List Gmail attachments', 'list')
    assert result['verified'] and result['count'] == 1 and '20 bytes' in result['display']
    assert 'PRIVATE FILE' not in json.dumps(result) and 'private_attachment_ref' not in json.dumps(result)
    assert all('data' not in r.url.params.get('fields', '') for r in h.calls)
    assert not any('/attachments/' in r.url.path for r in h.calls)


@pytest.mark.parametrize('external', [True, False])
def test_selected_save_is_get_only_exact_and_never_overwrites(tmp_path, external):
    h = Harness(parts=[attachment(external=external)])
    result = h.run(f'Download attachment 1 to "{tmp_path}"', 'save')
    assert result['verified'] and (tmp_path / 'report.txt').read_bytes() == h.raw
    assert result['size_bytes'] == len(h.raw) and len(result['sha256']) == 64
    assert 'PRIVATE FILE' not in json.dumps(result) and all(r.method == 'GET' for r in h.calls)
    count = len(h.calls)
    assert h.run(f'Download attachment 1 to "{tmp_path}"', 'save') == result
    assert len(h.calls) == count  # Replay of same runtime request does not even refetch.
    again = h.run(f'Download attachment 1 to "{tmp_path}"', 'save-again')
    assert not again['verified'] and 'already exists' in again['display'] and len(h.calls) == count
    assert not list(tmp_path.glob('.jarvis-file-*'))


def test_duplicate_names_are_numbered_not_merged(tmp_path):
    h = Harness(parts=[attachment(), attachment()])
    assert len(h.manager.entries['one']['files']) == 2
    assert not h.run(f'Download Gmail attachment to {tmp_path}')['verified']
    assert h.run(f'Download attachment 2 to {tmp_path}', 'save')['verified']


@pytest.mark.parametrize('name', ['../escape.txt', r'..\escape.txt', '/escape.txt', 'C:evil.txt', 'NUL.txt',
    '.env', 'credentials.json', 'report.txt.', 'name\nfile.txt', 'report\u202etxt.exe', 'a' * 181, 'a?b.txt'])
def test_remote_filename_cannot_escape_or_overwrite_private_paths(tmp_path, name):
    h = Harness(parts=[attachment(name)])
    result = h.run(f'Download attachment 1 to {tmp_path}')
    assert not result['verified'] and not list(tmp_path.iterdir())
    assert not any('/attachments/' in r.url.path for r in h.calls)


@pytest.mark.parametrize('folder', ['relative', r'\\server\share', r'C:\Windows',
                                    str(Path(__file__).resolve().parents[1]), r'D:\does-not-exist-attachment-check'])
def test_destination_must_be_explicit_existing_and_allowed(folder):
    h = Harness()
    result = h.run(f'Download attachment 1 to {folder}')
    assert not result['verified'] and not any('/attachments/' in r.url.path for r in h.calls)


def test_no_folder_or_selection_or_new_chat_cannot_save(tmp_path):
    h = Harness()
    assert h.run('Download attachment 1')['code'] == 'choose_folder'
    assert h.run(f'Download Gmail attachment 1 to {tmp_path}', owner='two')['code'] == 'choose_email'
    assert h.run(f'Download attachment 2 to {tmp_path}')['code'] == 'choose_attachment'
    assert not list(tmp_path.iterdir())
    assert not h.run('Download attachment 1 to D:\\' + 'x' * 1001, 'long-folder')['verified']


def test_new_search_and_failed_listing_invalidate_previous_files(tmp_path):
    h = Harness()
    h.reads.search(owner='one', goal='Find Gmail emails')
    assert h.run(f'Download attachment 1 to {tmp_path}')['code'] == 'choose_email'
    h.run('List attachments from email 1', 'relist')
    h.doc['payload']['parts'][0]['body']['size'] = 'untrusted'
    assert not h.run('List attachments from email 1', 'failed-list')['verified']
    assert not h.manager.entries['one']['files']
    assert h.run(f'Download attachment 1 to {tmp_path}', 'save')['code'] == 'choose_list'


@pytest.mark.parametrize('changed', ['account', 'metadata', 'selection'])
def test_changes_during_or_before_download_prevent_publication(tmp_path, changed):
    h = Harness()
    if changed == 'account': h.account['account']['sub'] = 'different-account'
    elif changed == 'metadata': h.doc['payload']['parts'][0]['filename'] = 'other.txt'
    else: h.on_download = lambda: h.reads.forget('one')
    result = h.run(f'Download attachment 1 to {tmp_path}')
    assert not result['verified'] and not list(tmp_path.iterdir())


def test_refreshed_download_reference_keeps_same_part_and_uses_fresh_reference(tmp_path, capsys):
    h = Harness()
    h.doc['payload']['parts'][0]['body']['attachmentId'] = 'fresh_private_ref'
    result = h.run(f'Download attachment 1 to {tmp_path}', 'refreshed')
    assert result['verified'] and (tmp_path / 'report.txt').read_bytes() == h.raw
    fetched = [r.url.path for r in h.calls if '/attachments/' in r.url.path]
    assert len(fetched) == 1 and fetched[0].endswith('/fresh_private_ref')
    logs = capsys.readouterr().out
    assert 'reference_refreshed=True' in logs
    assert 'fresh_private_ref' not in logs and 'private_attachment_ref' not in logs


@pytest.mark.parametrize('field,value', [('filename', 'changed.txt'), ('mimeType', 'application/pdf'),
    ('partId', '2'), ('size', 21), ('position', 'moved')])
def test_recheck_logs_changed_field_names_without_private_values(tmp_path, capsys, field, value):
    h = Harness()
    part = h.doc['payload']['parts'][0]
    part['body']['attachmentId'] = 'fresh_private_ref'
    if field == 'size': part['body']['size'] = value
    elif field == 'position': h.doc['payload']['parts'].insert(0, {'mimeType': 'text/plain', 'body': {'size': 0}})
    else: part[field] = value
    result = h.run(f'Download attachment 1 to {tmp_path}')
    assert result['code'] == 'attachment_changed' and not list(tmp_path.iterdir())
    assert not any('/attachments/' in r.url.path for r in h.calls)
    logs = capsys.readouterr().out
    key = {'filename': 'name', 'mimeType': 'type', 'partId': 'part_id'}.get(field, field)
    assert 'changed_fields=' in logs and key in logs
    assert 'changed.txt' not in logs and 'fresh_private_ref' not in logs


@pytest.mark.parametrize('invalid', [
    {'size': 20, 'data': '%%%'}, {'size': 2, 'data': 'eA'}, {'size': 20, 'data': 'eA'},
    {'size': True, 'data': ''}, {'size': 20},
])
def test_invalid_or_changed_bytes_are_never_saved(tmp_path, invalid):
    h = Harness(); h.download_override = invalid
    assert not h.run(f'Download attachment 1 to {tmp_path}')['verified']
    assert not list(tmp_path.iterdir())


def test_oversized_attachment_is_listed_but_not_fetched(tmp_path):
    part = attachment(); part['body']['size'] = downloads.MAX_BYTES + 1
    h = Harness(parts=[part])
    assert 'exceeds' in h.run('List Gmail attachments', 'list')['display']
    assert not h.run(f'Download attachment 1 to {tmp_path}')['verified']
    assert not any('/attachments/' in r.url.path for r in h.calls)


def test_partial_and_nested_list_and_empty_files(tmp_path):
    h = Harness(parts=[{'mimeType': 'multipart/mixed', 'parts': [attachment(raw=b'', external=False)]}])
    assert h.run(f'Download attachment 1 to {tmp_path}')['verified']
    assert (tmp_path / 'report.txt').read_bytes() == b''
    h = Harness(parts=[attachment(f'{i}.txt') for i in range(25)])
    result = h.run('List Gmail attachments', 'list')
    assert result['partial'] and result['count'] == downloads.MAX_FILES


def test_cancellation_and_atomic_destination_race(tmp_path):
    h = Harness(); event = threading.Event(); h.on_download = event.set
    assert not h.run(f'Download attachment 1 to {tmp_path}', cancelled=event)['verified']
    assert not list(tmp_path.iterdir())
    h.on_download = lambda: (tmp_path / 'report.txt').write_bytes(b'EXISTING')
    result = h.run(f'Download attachment 1 to {tmp_path}', 'race')
    assert not result['verified'] and (tmp_path / 'report.txt').read_bytes() == b'EXISTING'


def test_context_expiry_and_topic_change():
    clock = [10.0]; h = Harness(now=lambda: clock[0])
    h.manager.observe('one', 'Play Spotify')
    assert not h.manager.entries
    assert not h.manager.route_requested('one', 'Show my Gmail draft attachment')
    h.run('List attachments from email 1', 'list')
    clock[0] += 601
    assert not h.manager.route_requested('one', 'Download attachment 1')


@pytest.mark.parametrize('goal', ['Send the Gmail attachment', 'Read WhatsApp attachments',
    'List WhatsApp attachments', 'Show my draft attachment', 'Attach file to Gmail draft: D:\\file.txt',
    'Open attachment 1', 'Play Spotify', 'List files to D:\\gmail\\attachment'])
def test_non_incoming_requests_never_route(goal):
    h = Harness()
    assert not h.manager.route_requested('one', goal)


def test_attachment_endpoint_is_fixed_get_only_and_rejects_bad_ids():
    h = Harness()
    with h.reads.opener() as api:
        for path in ['/messages/abc1/attachments/../x', '/messages/nothex/attachments/x',
                '/messages/abc1/attachments/x?url=evil', '/messages/abc1/attachments/x/y', '/messages/abc1/attachments/']:
            with pytest.raises(ValueError): api.get(path)


def test_network_failure_does_not_save_and_failed_list_clears_old_metadata(tmp_path):
    h = Harness()
    def fail(): raise httpx.ReadTimeout('PRIVATE_PROVIDER_PAYLOAD')
    h.on_download = fail
    result = h.run(f'Download attachment 1 to {tmp_path}', 'timeout')
    assert not result['verified'] and 'PRIVATE_PROVIDER' not in json.dumps(result)
    assert not list(tmp_path.iterdir())
    h.on_manifest = fail
    assert not h.run('List Gmail attachments', 'list-fails')['verified']
    assert not h.manager.entries['one']['files']


def test_same_attachment_number_never_selects_a_different_email():
    h = Harness()
    assert h.reads.attachment_selection('one', 'Download attachment 2')['id'] == 'abc1'
    assert h.reads.attachment_selection('one', 'List attachments from email 2') is None


@pytest.mark.asyncio
async def test_tool_cancellation_prevents_late_worker_publication(tmp_path, monkeypatch):
    from core.agent_contracts import Execution, current_execution
    from tools import gmail_tools
    h = Harness(); entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def wait():
        entered.set()
        assert release.wait(5)
    h.on_download = wait
    original = h.manager.execute
    def execute(**kwargs):
        try: return original(**kwargs)
        finally: finished.set()
    monkeypatch.setattr(h.manager, 'execute', execute)
    monkeypatch.setattr(gmail_tools, 'gmail_downloads', h.manager)
    token = current_execution.set(Execution(deadline=time.monotonic() + 50, max_calls=1, owner='one',
        user_goal=f'Download attachment 1 to {tmp_path}', request_id='cancel', input_source='gui'))
    try:
        task = asyncio.create_task(gmail_tools.gmail_attachment_files.ainvoke({}))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
    finally:
        release.set()
        current_execution.reset(token)
    assert await asyncio.to_thread(finished.wait, 5)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_long_metadata_stays_valid_json_in_evidence(monkeypatch):
    from core.agent_contracts import Execution, current_execution, record_evidence
    from tools import gmail_tools
    h = Harness(parts=[attachment('long' + str(i) + 'x' * 165 + '.txt') for i in range(20)])
    monkeypatch.setattr(gmail_tools, 'gmail_downloads', h.manager)
    token = current_execution.set(Execution(deadline=time.monotonic() + 50, max_calls=1,
        owner='one', user_goal='List Gmail attachments', input_source='gui'))
    try:
        value = await gmail_tools.gmail_attachment_files.ainvoke({})
        evidence = record_evidence('gmail_attachment_files', 'test', {}, value)
    finally: current_execution.reset(token)
    assert len(value) <= 5700 and json.loads(evidence.result)['verified']


@pytest.mark.asyncio
async def test_runtime_routes_directly_preserves_selection_and_has_no_model_or_desktop(tmp_path, monkeypatch):
    from core.nodes import supervisor_node, os_agent
    from core import memory
    from tools import gmail_tools
    from core.gmail_drafts import GmailDrafts
    h = Harness(); drafts = GmailDrafts(reads=h.reads)
    for module in (supervisor_node, os_agent, gmail_tools):
        monkeypatch.setattr(module, 'gmail_downloads', h.manager)
        monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', h.reads)
    model = MagicMock(side_effect=AssertionError('No model or UI fallback'))
    monkeypatch.setattr(os_agent, 'get_driver', model)
    for i, goal in enumerate(['List Gmail attachments', f'Download attachment 1 to {tmp_path}']):
        state = {'goal': goal, 'session_id': 'one', 'request_id': f'run-{i}', 'input_source': 'gui', 'dispatch_count': 0}
        route = await supervisor_node.run_supervisor(state)
        assert 'gmail_attachment_files' in route['supervisor_task']
        completed = await os_agent.run_os_agent({**state, **route})
        result = completed['completed_subtasks'][0]
        assert result['status'] == 'succeeded' and result['connection_checked']
        assert not memory.should_commit(completed)
        assert 'PRIVATE FILE CONTENT' not in json.dumps(result) and 'private_attachment_ref' not in json.dumps(result)
    assert (tmp_path / 'report.txt').read_bytes() == h.raw
    model.assert_not_called()


@pytest.mark.asyncio
async def test_tool_rejects_automated_source_and_no_model_paths(monkeypatch):
    from core.agent_contracts import Execution, current_execution
    from tools import gmail_tools
    h = Harness(); monkeypatch.setattr(gmail_tools, 'gmail_downloads', h.manager)
    token = current_execution.set(Execution(deadline=time.monotonic() + 50, max_calls=1,
        owner='one', user_goal='List Gmail attachments', input_source='internal_schedule'))
    count = len(h.calls)
    try: result = json.loads(await gmail_tools.gmail_attachment_files.ainvoke({}))
    finally: current_execution.reset(token)
    assert not result['verified'] and len(h.calls) == count
    assert not gmail_tools.gmail_attachment_files.args


@pytest.mark.asyncio
async def test_attachment_and_action_mixed_batch_executes_nothing(monkeypatch):
    from core.nodes import os_agent
    from langchain_core.messages import AIMessage
    execute = AsyncMock(side_effect=AssertionError('No mixed batch'))
    monkeypatch.setattr(os_agent, 'safe_os_tool_call', execute)
    await os_agent.os_tool_node({'messages': [AIMessage(content='', tool_calls=[
        {'name': 'gmail_attachment_files', 'args': {}, 'id': 'read'},
        {'name': 'open_app', 'args': {}, 'id': 'open'}])], 'tool_calls': 0})
    execute.assert_not_called()
