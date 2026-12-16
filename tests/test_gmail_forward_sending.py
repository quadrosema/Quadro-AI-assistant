import base64
import copy
import json
from unittest.mock import MagicMock

import httpx
import pytest

from core.gmail_drafts import revised, preview
from core.gmail_forward_sending import freeze, build, validate
from core.gmail_sending import build_message, signature, send_draft
from tests.test_gmail_forwarding import manager, run, GOAL, ORIGINAL
from tests.test_gmail_downloads import attachment
from tests.test_gmail_sending import Provider, Journal, Store, account_record
from tests.test_gmail_connection import ACCOUNT


class ForwardProvider(Provider):
    def __init__(self, harness, **kwargs):
        super().__init__(**kwargs)
        self.harness = harness
        self.on_source = None

    def __call__(self, request):
        if '/messages/abc1' in request.url.path:
            self.calls.append(request)
            if self.on_source: self.on_source(request)
            return self.harness.transport(request)
        return super().__call__(request)


def submit(draft, h, *, provider=None, journal=None, record=None):
    provider, journal = provider or ForwardProvider(h), journal or Journal()
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        result = send_draft(draft, client=client, store=Store(record or account_record()), journal=journal)
    return result, provider, journal


async def prepared(**kwargs):
    drafts, h, _, _ = manager(**kwargs)
    result = await run(drafts)
    assert result['code'] == 'forward_ready' and result['review_complete']
    return drafts, h, drafts.entries['one']['draft']


@pytest.mark.asyncio
@pytest.mark.parametrize('external', [True, False])
async def test_forward_mime_has_exact_files_note_source_and_no_reply_thread(external):
    _, h, draft = await prepared(files=[attachment('invoice.pdf', external=external)])
    result, provider, _ = submit(draft, h)
    assert result['submitted'] and result['sent_copy_verified'] and provider.posts == 1
    assert not result['delivery_checked'] and not result['read_checked']
    mime = provider.mime
    assert mime['To'] == 'friend@example.com' and mime['From'] == ACCOUNT['email']
    assert mime['Subject'] == 'Fwd: Meeting'
    assert not any(mime[k] for k in ('In-Reply-To', 'References', 'Cc', 'Bcc'))
    post = next(r for r in provider.calls if r.method == 'POST')
    assert set(json.loads(post.content)) == {'raw'}
    text = mime.get_body(preferencelist=('plain',)).get_content().replace('\r\n', '\n').rstrip('\n')
    assert text == draft['body'] and ORIGINAL in text and text.startswith(draft['note'])
    files = list(mime.iter_attachments())
    assert len(files) == 1 and files[0].get_filename() == 'invoice.pdf'
    assert files[0].get_payload(decode=True) == h.raw
    assert files[0].get_content_type() == 'text/plain'  # Preserve original MIME, not filename guesses.


@pytest.mark.asyncio
async def test_all_original_files_preserved_including_duplicate_names_and_unicode():
    first, second = attachment('تقرير.txt', external=False), attachment('تقرير.txt', external=False)
    second['partId'] = '2'
    second['body'] = {'size': 3, 'data': base64.urlsafe_b64encode(b'NEW').decode()}
    _, h, draft = await prepared(files=[first, second])
    result, provider, _ = submit(draft, h)
    assert result['submitted']
    assert [(p.get_filename(), p.get_payload(decode=True)) for p in provider.mime.iter_attachments()] == [
        ('تقرير.txt', h.raw), ('تقرير.txt', b'NEW')]


@pytest.mark.asyncio
async def test_no_attachment_forward_needs_no_download_and_can_forward_to_self():
    _, h, draft = await prepared(files=[])
    draft = revised(draft, to=ACCOUNT['email'])
    result, provider, _ = submit(draft, h)
    assert result['submitted'] and not list(provider.mime.iter_attachments())
    assert not any('/attachments/' in r.url.path for r in h.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['body', 'subject', 'sender', 'date', 'filename', 'mime', 'size', 'removed', 'added', 'bytes', 'unavailable'])
async def test_source_or_attachment_changes_never_post(change):
    _, h, draft = await prepared()
    if change == 'body':
        h.doc['payload']['parts'][0]['body']['data'] = base64.urlsafe_b64encode(b'CHANGED').decode()
    elif change in {'subject', 'sender', 'date'}:
        name = {'subject': 'Subject', 'sender': 'From', 'date': 'Date'}[change]
        header = next((v for v in h.doc['payload']['headers'] if v['name'].lower() == name.lower()), None)
        if header: header['value'] = 'changed@example.com' if name == 'From' else 'CHANGED'
        else: h.doc['payload']['headers'].append({'name': name, 'value': 'CHANGED'})
    elif change == 'filename': h.doc['payload']['parts'][1]['filename'] = 'other.txt'
    elif change == 'mime': h.doc['payload']['parts'][1]['mimeType'] = 'application/pdf'
    elif change == 'size': h.doc['payload']['parts'][1]['body']['size'] += 1
    elif change == 'removed': h.doc['payload']['parts'].pop()
    elif change == 'added': h.doc['payload']['parts'].append(attachment('extra.txt'))
    elif change == 'bytes': h.raw = b'X' * len(h.raw)  # Same size; hash must detect this.
    elif change == 'unavailable': h.on_download = lambda: (_ for _ in ()).throw(httpx.ReadTimeout('PRIVATE TOKEN'))
    result, provider, journal = submit(draft, h)
    assert result['code'] == 'forward_source_changed' and not result['attempted']
    assert not provider.posts and not journal.entries and 'PRIVATE TOKEN' not in json.dumps(result)


@pytest.mark.asyncio
async def test_retrieval_reference_refresh_is_not_a_file_change():
    _, h, draft = await prepared()
    h.doc['payload']['parts'][1]['body']['attachmentId'] = 'refreshed_ref'
    assert submit(draft, h)[0]['submitted']


@pytest.mark.asyncio
async def test_duplicate_fingerprint_survives_new_chat_generation_and_process():
    _, h, draft = await prepared()
    result, _, journal = submit(draft, h)
    assert result['submitted']
    again = revised(copy.deepcopy(draft))
    again['forward_source']['selection']['generation'] = 'different-generation'
    assert signature(again) == signature(draft)
    result, second, _ = submit(again, h, journal=Journal(journal.entries))
    assert result['code'] == 'already_submitted' and not second.calls
    assert 'invoice.pdf' not in json.dumps(journal.entries) and ORIGINAL not in json.dumps(journal.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [500, 'malformed', httpx.ReadTimeout('PRIVATE TOKEN')])
async def test_unknown_submission_is_not_retried_after_restart(response):
    _, h, draft = await prepared()
    result, provider, journal = submit(draft, h, provider=ForwardProvider(h, response=response))
    assert result['outcome_unknown'] and provider.posts == 1
    again, second, _ = submit(revised(draft), h, journal=Journal(journal.entries))
    assert again['outcome_unknown'] and not second.calls


@pytest.mark.asyncio
async def test_account_change_or_missing_send_consent_never_posts():
    _, h, draft = await prepared()
    record = account_record(); record['account']['sub'] = 'other'
    result, provider, _ = submit(draft, h, record=record)
    assert result['code'] == 'account_changed' and not provider.posts
    from core.gmail_auth import READ_SCOPES
    result, provider, _ = submit(draft, h, record=account_record(READ_SCOPES))
    assert result['code'] == 'send_permission_required' and not provider.posts


@pytest.mark.asyncio
async def test_incomplete_unshown_or_tampered_sources_block_before_network():
    _, h, draft = await prepared()
    variants = []
    for field, value in [('shortened', True), ('text', '')]:
        other = copy.deepcopy(draft); other['forward_source']['message'][field] = value; variants.append(other)
    other = copy.deepcopy(draft); other['forward_source']['attachments_partial'] = True; variants.append(other)
    other = copy.deepcopy(draft); other['body'] += '\nHidden text'; variants.append(other)
    other = copy.deepcopy(draft); other['attachment'] = {}; variants.append(other)
    other = copy.deepcopy(draft); other['thread_id'] = 'abc1'; variants.append(other)
    other = copy.deepcopy(draft); other['forward_source']['attachments'][0].pop('sha256'); variants.append(other)
    other = copy.deepcopy(draft); other['forward_source']['message']['text'] = 'x' * 6000
    from core.gmail_forwarding import body
    other['body'] = body(other['forward_source'], other['note']); variants.append(other)
    for other in variants:
        result, provider, _ = submit(other, h)
        assert result['code'] == 'preflight_failed' and not provider.calls


@pytest.mark.asyncio
async def test_frozen_bytes_required_and_not_reread_during_encoding():
    _, h, draft = await prepared()
    with h.reads.opener() as api: frozen = freeze(api, draft)
    h.raw = b'Y' * len(h.raw)
    data, _ = build_message(draft, forward_bytes=frozen)
    from email.parser import BytesParser
    from email import policy
    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(data['raw']))
    assert list(mime.iter_attachments())[0].get_payload(decode=True) == frozen[0]
    for bad in [None, [], [b'bad'], [frozen[0], frozen[0]]]:
        with pytest.raises(ValueError): build_message(draft, forward_bytes=bad)


@pytest.mark.asyncio
async def test_manager_requires_exact_preview_separate_send_and_invalidates_after_edit():
    drafts, h, draft = await prepared()
    sender = MagicMock(return_value={'operation': 'gmail_send', 'submitted': True, 'attempted': True})
    drafts.sender = sender
    assert (await run(drafts, 'Send it', 'premature'))['code'] == 'review_required'
    shown = await run(drafts, 'Show my draft', 'show')
    assert not drafts.mark_reviewed('one', draft['preview_id'], 'review', 'different display')
    assert drafts.mark_reviewed('one', draft['preview_id'], 'review', shown['display'])
    assert (await run(drafts, 'Send it', 'review'))['code'] == 'review_required'
    assert drafts.mark_reviewed('one', draft['preview_id'], 'review2', shown['display'])
    edited = await run(drafts, 'Change the note to: Updated note.', 'edit')
    assert (await run(drafts, 'Send it', 'not-reviewed'))['code'] == 'review_required'
    draft = drafts.entries['one']['draft']
    assert drafts.mark_reviewed('one', draft['preview_id'], 'edit', edited['display'])
    assert (await run(drafts, 'Send it', 'send'))['submitted']
    sent = sender.call_args.args[0]
    assert sent['kind'] == 'forward' and sent['note'] == 'Updated note.' and sent['forward_source']
    assert (await run(drafts, 'Send it', 'send-again'))['code'] == 'already_submitted'
    assert (await run(drafts, 'Change the note to: again', 'attempted-edit'))['code'] == 'attempted_draft'
    assert (await run(drafts, 'Send my Gmail draft', 'new-chat', owner='two'))['code'] == 'no_draft'
    assert sender.call_count == 1


@pytest.mark.asyncio
async def test_show_rechecks_source_and_does_not_mark_failed_preview_reviewed():
    drafts, h, draft = await prepared(); drafts.sender = MagicMock()
    h.raw = b'Z' * len(h.raw)
    shown = await run(drafts, 'Show my draft', 'show')
    assert shown['code'] == 'forward_source_changed'
    assert not drafts.mark_reviewed('one', draft['preview_id'], 'show', shown['display'])
    assert (await run(drafts, 'Send it', 'send'))['code'] == 'review_required'
    drafts.sender.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_file_total_is_rejected_before_fetching_attachment_bytes():
    files = [attachment(f'large-{n}.pdf') for n in range(3)]
    for file in files: file['body']['size'] = 6 * 1024 * 1024
    drafts, h, _, _ = manager(files=files)
    result = await run(drafts)
    assert result['code'] == 'forward_failed' and not drafts.entries['one']['draft']
    assert not any('/attachments/' in r.url.path for r in h.calls)


@pytest.mark.asyncio
async def test_manager_cannot_review_or_send_shortened_preview():
    drafts, h, _, _ = manager(text='x' * 6000, files=[])
    drafts.sender = MagicMock()
    result = await run(drafts)
    draft = drafts.entries['one']['draft']
    assert result['code'] == 'forward_incomplete' and not result['review_complete']
    assert not drafts.mark_reviewed('one', draft['preview_id'], 'review', result['display'])
    assert (await run(drafts, 'Send it', 'send'))['code'] == 'forward_incomplete'
    drafts.sender.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_forward_send_phrase_preserves_separate_review():
    drafts, h, draft = await prepared()
    drafts.sender = MagicMock(return_value={'operation': 'gmail_send', 'submitted': True, 'attempted': True})
    assert drafts.mark_reviewed('one', draft['preview_id'], 'review', preview(draft)['display'])
    assert (await run(drafts, 'Send my Gmail forward draft', 'send'))['submitted']
    drafts.sender.assert_called_once()


@pytest.mark.asyncio
async def test_runtime_marks_only_actual_human_checked_preview_and_sends_once(monkeypatch):
    from tools import gmail_tools
    from core.nodes import os_agent, supervisor_node
    drafts, h, _, _ = manager()
    provider, journal = ForwardProvider(h), Journal()
    drafts.sender = lambda draft, **kwargs: submit(draft, h, provider=provider, journal=journal)[0]
    for module in (gmail_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', h.reads)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No outer model')))
    for index, goal in enumerate([GOAL, 'Send it', 'Send it']):
        state = {'goal': goal, 'session_id': 'one', 'request_id': str(index), 'input_source': 'gui', 'dispatch_count': 0}
        route = await supervisor_node.run_supervisor(state)
        result = await os_agent.run_os_agent({**state, **route})
        assert result['completed_subtasks'][0]['status'] == 'succeeded'
    assert provider.posts == 1
