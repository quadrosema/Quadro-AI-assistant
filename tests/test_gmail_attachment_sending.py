import asyncio
import base64
from copy import deepcopy
from email import policy
from email.parser import BytesParser
import json
import os
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import gmail_sending as sending
from core.gmail_auth import USERINFO_URL
from core.local_attachments import MAX_ATTACHMENT_BYTES, attachment_snapshot
from tests.test_gmail_new_sending import (NewProvider, manager, prepare, snapshot, send)
from tests.test_gmail_sending import (Journal, Provider, Store, account_record, snapshot as reply_snapshot,
    send as send_reply, review)
from tests.test_gmail_attachments import run


@pytest.fixture
def file(tmp_path):
    path = tmp_path / 'reviewed document.txt'
    path.write_bytes(b'EXACT REVIEWED DOCUMENT\x00\xff\r\n')
    return path


def attached(file, *, reply=False):
    draft = reply_snapshot() if reply else snapshot()
    draft['attachment'] = attachment_snapshot(str(file))
    return draft


def attachment_part(mime):
    parts = list(mime.iter_attachments())
    assert len(parts) == 1
    return parts[0]


def test_document_submission_contains_one_exact_file_and_body(file):
    draft = attached(file)
    result, provider, journal = send(draft)
    assert result['submitted'] and result['sent_copy_verified'] and provider.posts == 1
    part = attachment_part(provider.mime)
    assert part.get_filename() == file.name and part.get_content_disposition() == 'attachment'
    assert part.get_content_type() == draft['attachment']['mime_type']
    assert part.get_payload(decode=True) == file.read_bytes()
    assert provider.mime.get_body(preferencelist=('plain',)).get_content().strip() == draft['body']
    assert not provider.mime['Cc'] and not provider.mime['Bcc'] and not provider.mime['In-Reply-To']
    recorded = json.dumps(journal.entries)
    assert str(file) not in recorded and file.name not in recorded and 'EXACT REVIEWED DOCUMENT' not in recorded


def test_photo_submission_is_a_named_attachment_with_unmodified_bytes(file):
    photo = file.with_name('صورة.png')
    photo.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZ1kAAAAASUVORK5CYII='))
    result, provider, _ = send(attached(photo))
    assert result['submitted']
    part = attachment_part(provider.mime)
    assert part.get_filename() == photo.name and part.get_content_type() == 'image/png'
    assert part.get_content_disposition() == 'attachment' and part.get_payload(decode=True) == photo.read_bytes()


def test_reply_attachment_preserves_the_source_thread_and_reply_headers(file):
    draft = attached(file, reply=True)
    result, provider, _ = send_reply(draft, provider=Provider())
    assert result['submitted'] and provider.mime['In-Reply-To'] == '<parent@example.com>'
    assert '<earlier@example.com>' in provider.mime['References']
    request = next(r for r in provider.calls if r.method == 'POST')
    assert json.loads(request.content)['threadId'] == draft['thread_id']
    assert attachment_part(provider.mime).get_payload(decode=True) == file.read_bytes()


@pytest.mark.parametrize('changes', [{'name': 'bad\r\nBcc: other@example.com'}, {'mime_type': 'text/plain\r\nInjected: yes'},
    {'size_bytes': 0}, {'size_bytes': MAX_ATTACHMENT_BYTES + 1}, {'sha256': 'invalid'}, {'path': None}, {'modified_ns': True}])
def test_invalid_attachment_metadata_cannot_reach_provider_or_journal(file, changes):
    draft = attached(file); draft['attachment'].update(changes)
    result, provider, journal = send(draft)
    assert not result['attempted'] and not provider.calls and not journal.entries


def test_mime_builder_requires_bytes_matching_the_reviewed_fingerprint(file):
    draft = attached(file)
    for data in (None, b'other content'):
        with pytest.raises(ValueError): sending.build_message(draft, attachment_bytes=data)
    payload, _ = sending.build_message(draft, attachment_bytes=file.read_bytes())
    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload['raw']))
    assert attachment_part(mime).get_payload(decode=True) == file.read_bytes()


@pytest.mark.parametrize('change', ['same-size-restored-time', 'deleted', 'oversized'])
def test_changed_file_blocks_before_post_and_does_not_reserve_send(file, change):
    draft = attached(file); original = file.stat()
    if change == 'same-size-restored-time':
        file.write_bytes(b'x' * original.st_size)
        os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
    elif change == 'deleted': file.unlink()
    else:
        with file.open('r+b') as stream: stream.truncate(MAX_ATTACHMENT_BYTES + 1)
    result, provider, journal = send(draft)
    assert result['code'] == 'gmail_attachment_changed' and not result['attempted']
    assert provider.posts == 0 and not journal.entries


def test_file_swapped_during_identity_check_is_rejected_before_post(file):
    draft = attached(file); provider, journal = NewProvider(), Journal()
    def transport(request):
        if str(request.url) == USERINFO_URL: file.write_bytes(b'SWAPPED AFTER REVIEW')
        return provider(request)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = sending.send_draft(draft, client=client, journal=journal, store=Store(account_record()))
    assert result['code'] == 'gmail_attachment_changed' and provider.posts == 0 and not journal.entries


def test_file_changed_during_mime_encoding_is_caught_by_final_recheck(file, monkeypatch):
    draft = attached(file); original_builder = sending.build_message
    def changed_after_encoding(*args, **kwargs):
        result = original_builder(*args, **kwargs)
        if kwargs.get('attachment_bytes') is not None: file.write_bytes(b'CHANGED DURING ENCODING')
        return result
    monkeypatch.setattr(sending, 'build_message', changed_after_encoding)
    result, provider, journal = send(draft)
    assert result['code'] == 'gmail_attachment_changed' and provider.posts == 0 and not journal.entries


def test_post_uses_frozen_reviewed_bytes_and_reserves_before_submission(file):
    draft = attached(file); reviewed = file.read_bytes()
    provider, journal = NewProvider(), Journal()
    def transport(request):
        if request.method == 'POST':
            assert next(iter(journal.entries.values()))['state'] == 'started'
            file.write_bytes(b'CHANGED AFTER PAYLOAD WAS FROZEN')
        return provider(request)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = sending.send_draft(draft, client=client, journal=journal, store=Store(account_record()))
    assert result['submitted'] and provider.posts == 1
    assert attachment_part(provider.mime).get_payload(decode=True) == reviewed


@pytest.mark.parametrize('response', [500, 302, 'malformed', httpx.WriteTimeout('PRIVATE ERROR')])
def test_uncertain_attachment_send_never_retries_even_after_file_is_gone(file, response):
    draft = attached(file)
    result, provider, journal = send(draft, provider=NewProvider(response=response))
    assert result['outcome_unknown'] and provider.posts == 1 and 'PRIVATE' not in json.dumps(result)
    file.unlink()
    restarted = deepcopy(draft); restarted['operation_id'] = 'd' * 32
    again, second, _ = send(restarted, journal=Journal(journal.entries))
    assert again['outcome_unknown'] and not second.calls


def test_accepted_attachment_send_never_repeats_after_restart_or_path_move(file):
    draft = attached(file)
    result, provider, journal = send(draft)
    assert result['submitted'] and provider.posts == 1
    moved = file.parent / 'moved' / file.name
    moved.parent.mkdir(); moved.write_bytes(file.read_bytes()); file.unlink()
    recreated = snapshot(); recreated['attachment'] = attachment_snapshot(str(moved))
    assert sending.signature(recreated) == sending.signature(draft)
    assert sending.review_signature(recreated) != sending.review_signature(draft)
    again, second, _ = send(recreated, journal=Journal(journal.entries))
    assert again['code'] == 'already_submitted' and not second.calls


def test_text_and_attachment_fingerprints_are_distinct_and_legacy_text_keys_stable(file):
    plain = snapshot(); draft = deepcopy(plain); draft['attachment'] = attachment_snapshot(str(file))
    assert sending.signature(plain) != sending.signature(draft)
    assert sending.review_signature(plain) == sending.signature(plain)
    assert sending.review_signature(draft) != sending.signature(draft)


@pytest.mark.asyncio
async def test_manager_requires_fresh_attachment_review_and_forwards_metadata_only(file):
    drafts, _, _, sender = manager()
    text = await prepare(drafts); review(drafts, text)
    preview = await run(drafts, f'Attach file: {file}')
    assert (await run(drafts, 'Send it', 'old-review'))['code'] == 'review_required'
    sender.assert_not_called()
    review(drafts, preview, 'attach')
    assert (await run(drafts, 'Send it', 'send'))['submitted']
    frozen = sender.call_args.args[0]
    assert frozen['attachment'] == attachment_snapshot(str(file))
    assert 'EXACT REVIEWED DOCUMENT' not in json.dumps(frozen)
    file.unlink()
    assert (await run(drafts, 'Send it', 'again'))['code'] == 'already_submitted'
    assert sender.call_count == 1


@pytest.mark.asyncio
async def test_manager_detects_file_changed_after_preview_and_invalidates_review(file):
    drafts, _, _, sender = manager()
    await prepare(drafts)
    preview = await run(drafts, f'Attach file: {file}'); review(drafts, preview, 'attach')
    file.write_bytes(b'UPDATED')
    failed = await run(drafts, 'Send it', 'send')
    assert failed['code'] == 'gmail_attachment_changed' and not drafts.entries['one']['draft']['reviewed_request']
    sender.assert_not_called()
    updated = await run(drafts, f'Replace the attachment with: {file}', 'replace')
    assert (await run(drafts, 'Send it', 'before-review'))['code'] == 'review_required'
    review(drafts, updated, 'replace')
    assert (await run(drafts, 'Send it', 'new-send'))['submitted']


@pytest.mark.asyncio
async def test_replacement_requires_review_and_new_chat_cannot_use_the_attachment(file):
    drafts, _, _, sender = manager(); await prepare(drafts)
    original = await run(drafts, f'Attach file: {file}'); review(drafts, original, 'attach')
    other = file.with_name('replacement.txt'); other.write_bytes(b'REPLACEMENT')
    updated = await run(drafts, f'Replace the attachment with: {other}', 'replace')
    assert not drafts.mark_reviewed('one', original['preview_id'], 'old', original['display'])
    assert (await run(drafts, 'Send it', 'before-review'))['code'] == 'review_required'
    assert (await run(drafts, 'Send my Gmail draft', 'new-chat', 'other'))['code'] == 'no_draft'
    sender.assert_not_called()
    review(drafts, updated, 'replace')
    assert (await run(drafts, 'Send it', 'send'))['submitted']
    assert sender.call_args.args[0]['attachment']['path'] == str(other)


@pytest.mark.asyncio
async def test_cancelled_attachment_send_keeps_uncertain_result_and_never_retries(file):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def blocked_sender(draft, **kwargs):
        calls.append(draft); started.set()
        try:
            assert release.wait(5)
            return sending.receipt('accepted', 'Submitted.', accepted=True, attempted=True)
        finally: finished.set()
    drafts, _, _, _ = manager(sender=blocked_sender); await prepare(drafts)
    ready = await run(drafts, f'Attach file: {file}'); review(drafts, ready, 'attach')
    task = asyncio.create_task(run(drafts, 'Send it', 'send'))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert (await run(drafts, 'Send it', 'repeat'))['outcome_unknown']
        assert len(calls) == 1 and calls[0]['attachment']['sha256'] == attachment_snapshot(str(file))['sha256']
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 3)
    assert (await run(drafts, 'Send it', 'later'))['outcome_unknown'] and len(calls) == 1


@pytest.mark.asyncio
async def test_silent_path_or_filename_mutation_cannot_reuse_review(file):
    drafts, _, _, sender = manager(); await prepare(drafts)
    preview = await run(drafts, f'Attach file: {file}'); review(drafts, preview, 'attach')
    drafts.entries['one']['draft']['attachment']['path'] += '.different'
    assert (await run(drafts, 'Send it', 'send'))['code'] == 'review_required'
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_attachment_attempt_cannot_be_edited_or_replaced(file):
    drafts, _, _, sender = manager(sender=MagicMock(return_value=sending.unknown_receipt()))
    await prepare(drafts)
    preview = await run(drafts, f'Attach file: {file}'); review(drafts, preview, 'attach')
    assert (await run(drafts, 'Send it', 'send'))['outcome_unknown']
    assert (await run(drafts, f'Replace the attachment with: {file}', 'replace'))['code'] == 'attempted_draft'
    assert (await run(drafts, 'Change the draft to: Retry', 'edit'))['code'] == 'attempted_draft'
    assert (await run(drafts, 'Send it', 'again'))['outcome_unknown'] and sender.call_count == 1


@pytest.mark.asyncio
async def test_runtime_submission_builds_correct_mime_without_model_or_whatsapp(file, monkeypatch):
    from tools import gmail_tools, whatsapp_tools
    from core.nodes import os_agent, supervisor_node
    provider, journal = NewProvider(), Journal()
    def submit(draft, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(provider)) as client:
            return sending.send_draft(draft, client=client, store=Store(account_record()), journal=journal, **kwargs)
    drafts, reads, _, _ = manager(sender=submit); await prepare(drafts)
    for module in (gmail_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', reads)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No outer model')))
    wrong = MagicMock(); wrong.ainvoke = AsyncMock(side_effect=AssertionError('No WhatsApp send'))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_send_draft', wrong)
    state = {'goal': f'Attach file to my Gmail draft: {file}', 'session_id': 'one', 'request_id': 'attach', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    await os_agent.run_os_agent({**state, **route})
    state.update(goal='Send it', request_id='send')
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert result['completed_subtasks'][0]['status'] == 'succeeded' and provider.posts == 1
    assert attachment_part(provider.mime).get_payload(decode=True) == file.read_bytes()
    wrong.ainvoke.assert_not_called(); reads.execute.assert_not_called()
