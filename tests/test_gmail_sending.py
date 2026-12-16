import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from email import policy
from email.parser import BytesParser
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessage

from core import gmail_auth as auth
from core.gmail_drafts import GmailDrafts, reply_target, revised
from core.gmail_reading import API, GmailAPI, GmailReads, message_metadata
from core.gmail_sending import SendJournal, build_message, send_reply, signature
from tests.test_gmail_connection import ACCOUNT, CLIENT, Store, payload
from tests.test_gmail_reading import message, make_reader


def parent(mid='abc1'):
    result = message(mid)
    result['threadId'] = 'def1'
    result['payload']['headers'] += [{'name': 'Message-ID', 'value': '<parent@example.com>'},
        {'name': 'References', 'value': '<earlier@example.com>'}]
    return result


def account_record(scopes=auth.SEND_SCOPES):
    return {**auth.token_record(payload(scope=' '.join(sorted(scopes))), CLIENT, scopes=scopes), 'account': dict(ACCOUNT)}


def snapshot():
    data = parent()
    context = {'message': message_metadata(data, 'abc1'), 'account': dict(ACCOUNT)}
    return revised({**reply_target(context), 'body': 'Thank you. Tomorrow at 4 PM works.'})


class Journal:
    def __init__(self, entries=None):
        self.entries, self.saves = deepcopy(entries or {}), 0
        self.lock = threading.Lock()
    @contextmanager
    def locked(self):
        if not self.lock.acquire(False): raise auth.GmailAuthError('busy', 'Another Gmail send is in progress.')
        try: yield
        finally: self.lock.release()
    def load(self): return deepcopy(self.entries)
    def save(self, entries): self.entries = deepcopy(entries); self.saves += 1


class Provider:
    def __init__(self, *, response=200, source=None, sent_copy=True):
        self.calls, self.posts, self.mime = [], 0, None
        self.response, self.source, self.sent_copy = response, source, sent_copy
    def __call__(self, request):
        self.calls.append(request)
        if str(request.url) == auth.USERINFO_URL: return httpx.Response(200, json=ACCOUNT)
        if request.method == 'POST':
            self.posts += 1
            data = json.loads(request.content)
            self.mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(data['raw']))
            if isinstance(self.response, Exception): raise self.response
            if self.response == 'malformed': return httpx.Response(200, text='PRIVATE BROKEN RESPONSE')
            return httpx.Response(self.response, json={'id': 'fed1', 'threadId': 'def1'})
        if request.url.path.endswith('/messages/fed1'):
            if not self.sent_copy: return httpx.Response(404)
            return httpx.Response(200, json={'id': 'fed1', 'labelIds': ['SENT'], 'payload': {'headers': [
                {'name': 'Message-ID', 'value': self.mime['Message-ID']}]}})
        assert request.url.path.endswith('/messages/abc1')
        return httpx.Response(200, json=self.source if self.source is not None else parent())


def send(draft=None, *, provider=None, journal=None, store=None):
    draft, provider, journal = draft or snapshot(), provider or Provider(), journal or Journal()
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        result = send_reply(draft, client=client, journal=journal, store=store or Store(account_record()))
    return result, provider, journal


def test_send_scope_is_exact_and_still_excludes_compose_modify_and_full_mail():
    _, _, url = auth.pkce_request(CLIENT, 'http://127.0.0.1:12345/', scopes=auth.SEND_SCOPES)
    from urllib.parse import parse_qs, urlsplit
    grant = auth.normalized_scopes(parse_qs(urlsplit(url).query)['scope'][0])
    assert grant == auth.SEND_SCOPES
    assert not any(s in grant for s in ['https://mail.google.com/', 'https://www.googleapis.com/auth/gmail.compose', 'https://www.googleapis.com/auth/gmail.modify'])
    for forbidden in ['https://www.googleapis.com/auth/gmail.modify', 'https://www.googleapis.com/auth/gmail.compose']:
        with pytest.raises(auth.GmailAuthError): auth.token_record(payload(scope=' '.join(grant | {forbidden})), CLIENT, scopes=grant)


def test_refresh_keeps_send_permission_without_requesting_broader_scopes():
    store = Store({**account_record(), 'expires_at': 0})
    def provider(request):
        if str(request.url) == auth.TOKEN_URL:
            value = payload(); value.pop('scope'); value.pop('refresh_token')
            return httpx.Response(200, json=value)
        assert str(request.url) == auth.USERINFO_URL
        return httpx.Response(200, json=ACCOUNT)
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        renewed = auth.valid_record(client, store)
    assert auth.normalized_scopes(renewed['scope']) == auth.SEND_SCOPES and len(store.saved) == 1


def test_duplicate_fingerprint_ignores_unused_account_record_fields():
    draft = snapshot()
    other = {**draft, 'account': {'sub': ACCOUNT['sub'], 'email': ACCOUNT['email']}}
    assert signature(other) == signature(draft)


def test_message_has_one_recipient_correct_thread_headers_and_exact_unicode_body():
    draft = snapshot(); draft['body'] = 'سأحضر غداً. Gracias, à demain.'
    data, mid = build_message(draft)
    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(data['raw']))
    assert set(data) == {'raw', 'threadId'} and data['threadId'] == 'def1'
    assert mime['To'] == 'friend@example.com' and mime['From'] == ACCOUNT['email']
    assert not mime['Cc'] and not mime['Bcc']
    assert mime['In-Reply-To'] == '<parent@example.com>' and '<earlier@example.com>' in mime['References']
    assert mime['Message-ID'] == mid and mime['Subject'] == 'Re: Meeting'
    assert mime.get_content().strip() == draft['body']
    changed, _ = build_message({**draft, 'subject': 'Updated attendance'})
    assert 'threadId' not in changed


@pytest.mark.parametrize('changes', [{'to': 'one@example.com, other@example.com'},
    {'subject': 'Hello\r\nBcc: other@example.com'}, {'rfc_message_id': 'bad\nheader'},
    {'rfc_message_id': None}, {'thread_id': '../other'}, {'body': ''}])
def test_invalid_frozen_messages_do_not_reach_provider(changes):
    result, provider, journal = send({**snapshot(), **changes})
    assert not result['attempted'] and not provider.calls and not journal.entries


def test_durable_reservation_precedes_single_post_and_receipt_is_not_delivery():
    journal = Journal()
    provider = Provider()
    def handler(request):
        if request.method == 'POST':
            assert journal.saves == 1 and next(iter(journal.entries.values()))['state'] == 'started'
        return provider(request)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = send_reply(snapshot(), client=client, store=Store(account_record()), journal=journal)
    assert result['verified'] and result['submitted'] and result['sent_copy_verified']
    assert not result['delivery_checked'] and not result['read_checked'] and provider.posts == 1
    assert next(iter(journal.entries.values()))['state'] == 'accepted'
    assert 'Tomorrow' not in json.dumps(journal.entries) and 'friend@example.com' not in json.dumps(journal.entries)
    assert all(r.method == 'GET' or str(r.url) == API + '/messages/send' for r in provider.calls)


def test_recreated_identical_draft_is_not_resent_even_after_process_state_is_lost():
    draft = snapshot(); result, provider, journal = send(draft)
    assert result['submitted']
    restarted = Journal(journal.entries)
    again, provider2, _ = send(revised(draft), journal=restarted)
    assert again['code'] == 'already_submitted' and provider2.posts == 0 and not provider2.calls


@pytest.mark.parametrize('response', [500, 502, 302, 'malformed', httpx.ReadTimeout('PRIVATE RESPONSE TOKEN')])
def test_uncertain_outcomes_never_retry_in_same_or_new_process(response):
    draft = snapshot()
    result, provider, journal = send(draft, provider=Provider(response=response))
    assert result['outcome_unknown'] and result['attempted'] and provider.posts == 1
    assert 'PRIVATE' not in json.dumps(result)
    assert next(iter(journal.entries.values()))['state'] == 'started'
    result2, second, _ = send(revised(draft), journal=Journal(journal.entries))
    assert result2['outcome_unknown'] and second.posts == 0 and not second.calls


def test_definitive_rejection_requires_a_new_operation_and_fresh_review():
    draft = snapshot()
    result, _, journal = send(draft, provider=Provider(response=403))
    assert result['code'] == 'rejected' and not result['outcome_unknown']
    again, provider, _ = send(draft, journal=journal)
    assert again['code'] == 'already_rejected' and not provider.calls
    fresh, provider, _ = send(revised(draft), journal=journal)
    assert fresh['submitted'] and provider.posts == 1


def test_missing_permission_or_changed_account_has_no_submission_or_reservation():
    result, provider, journal = send(store=Store(account_record(auth.READ_SCOPES)))
    assert result['code'] == 'send_permission_required' and provider.posts == 0 and not journal.entries
    wrong = snapshot(); wrong['account'] = {**ACCOUNT, 'sub': 'other-subject'}
    result, provider, journal = send(wrong)
    assert result['code'] == 'account_changed' and not journal.entries and provider.posts == 0


def test_changed_reply_to_source_is_rejected_before_post():
    source = parent(); source['payload']['headers'].append({'name': 'Reply-To', 'value': 'changed@example.com'})
    result, provider, journal = send(provider=Provider(source=source))
    assert result['code'] == 'source_changed' and provider.posts == 0 and not journal.entries


def test_failed_sent_copy_check_does_not_turn_accepted_submission_into_retry():
    result, provider, journal = send(provider=Provider(sent_copy=False))
    assert result['submitted'] and not result['sent_copy_verified']
    assert 'Delivery and read status have not been checked' in result['display']
    assert next(iter(journal.entries.values()))['state'] == 'accepted'


def test_journal_write_failure_before_post_prevents_sending():
    journal = Journal(); journal.save = MagicMock(side_effect=OSError('PRIVATE DISK ERROR'))
    result, provider, _ = send(journal=journal)
    assert result['code'] == 'preflight_failed' and not result['attempted'] and provider.posts == 0
    assert 'PRIVATE' not in json.dumps(result)


def test_journal_receipt_failure_after_acceptance_keeps_started_guard():
    journal = Journal(); save = journal.save
    def fail_second(entries):
        if journal.saves: raise OSError('PRIVATE')
        save(entries)
    journal.save = fail_second
    result, provider, _ = send(journal=journal)
    assert result['submitted'] and result['code'] == 'accepted_receipt_unavailable' and provider.posts == 1
    assert next(iter(journal.entries.values()))['state'] == 'started'
    again, provider, _ = send(journal=Journal(journal.entries))  # identical semantic draft
    assert again['outcome_unknown'] and not provider.posts


def test_actual_encrypted_journal_reloads_without_message_or_credential_plaintext(tmp_path):
    path = tmp_path / 'send.dpapi'
    journal = SendJournal(path)
    draft = snapshot()
    entries = {signature(draft): {'state': 'started', 'operation_id': draft['operation_id']}}
    with journal.locked(): journal.save(entries)
    raw = path.read_bytes()
    assert b'started' not in raw and b'Tomorrow' not in raw and b'friend@example.com' not in raw
    with SendJournal(path).locked(): assert SendJournal(path).load() == entries
    assert list(tmp_path.iterdir()) == [path]


def test_corrupted_journal_blocks_send_instead_of_resetting_history(tmp_path):
    path = tmp_path / 'send.dpapi'; path.write_bytes(b'corrupt-encrypted-data')
    result, provider, _ = send(journal=SendJournal(path))
    assert result['code'] == 'preflight_failed' and not provider.calls
    assert path.read_bytes() == b'corrupt-encrypted-data'


def test_parallel_submissions_share_reservation_and_only_one_post_occurs():
    started, release = threading.Event(), threading.Event()
    provider, journal, draft = Provider(), Journal(), snapshot()
    def handler(request):
        if request.method == 'POST': started.set(); assert release.wait(5)
        return provider(request)
    def first():
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return send_reply(draft, client=client, journal=journal, store=Store(account_record()))
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(first)
        assert started.wait(3)
        second, p2, _ = send(draft, journal=journal)
        assert not second['attempted'] and second['code'] == 'busy' and not p2.calls
        release.set(); assert future.result(5)['submitted']
    assert provider.posts == 1


def make_drafts(sender=None):
    def transport(request):
        if request.url.path.endswith('/messages'): return httpx.Response(200, json={'messages': [{'id': 'abc1'}]})
        return httpx.Response(200, json=parent())
    reads, _ = make_reader(transport)
    reads.search(owner='one', goal='Show Gmail emails')
    reads.execute(owner='one', goal='Read the first email')
    writer = AsyncMock(return_value={'body': 'Tomorrow works.', 'question': None})
    return GmailDrafts(reads, writer, sender=sender), reads


async def prepare(drafts, request='prepare'):
    return await drafts.run(owner='one', request_id=request, goal='Draft a Gmail reply saying tomorrow works.')


def review(drafts, result, request='prepare'):
    assert drafts.mark_reviewed('one', result['preview_id'], request, result['display'])


def accepted_sender(draft, **kwargs):
    from core.gmail_sending import receipt
    return receipt('accepted', 'Reply submitted to Gmail. Delivery/read status not checked.', accepted=True, attempted=True)


@pytest.mark.asyncio
async def test_manager_requires_exact_prior_preview_and_human_later_confirmation():
    sender = MagicMock(side_effect=accepted_sender)
    drafts, _ = make_drafts(sender)
    result = await prepare(drafts)
    assert not drafts.mark_reviewed('one', result['preview_id'], 'prepare', result['display'] + 'altered')
    blocked = await drafts.run(owner='one', request_id='send', goal='Send it')
    assert blocked['code'] == 'review_required'; sender.assert_not_called()
    shown = await drafts.run(owner='one', request_id='show', goal='Show my draft')
    review(drafts, shown, 'show')
    same_turn = await drafts.run(owner='one', request_id='show', goal='Send it')
    assert same_turn == shown; sender.assert_not_called()
    sent = await drafts.run(owner='one', request_id='later-send', goal='Send it')
    assert sent['submitted'] and sender.call_count == 1
    assert sender.call_args.args[0]['to'] == 'friend@example.com' and sender.call_args.args[0]['body'] == 'Tomorrow works.'
    again = await drafts.run(owner='one', request_id='repeat', goal='Send it')
    assert again['code'] == 'already_submitted' and sender.call_count == 1


@pytest.mark.asyncio
async def test_edits_and_topic_changes_invalidate_old_review():
    sender = MagicMock(side_effect=accepted_sender)
    drafts, reads = make_drafts(sender)
    first = await prepare(drafts); review(drafts, first)
    edit = await drafts.run(owner='one', request_id='edit', goal='Change the draft to: Updated reply.')
    assert edit['preview_id'] != first['preview_id']
    assert not drafts.mark_reviewed('one', first['preview_id'], 'prepare', first['display'])
    assert (await drafts.run(owner='one', request_id='send-before-review', goal='Send it'))['code'] == 'review_required'
    review(drafts, edit, 'edit')
    drafts.observe('one', 'Show my latest Gmail emails')
    assert drafts.route_requested('one', 'Send it')  # Gmail context, never WhatsApp shortcut
    assert (await drafts.run(owner='one', request_id='send-after-topic', goal='Send it'))['code'] == 'review_required'
    sender.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('goal', ['Send it to other@example.com', 'Send it and change the body', 'Send it later'])
async def test_confirmation_cannot_also_edit_or_redirect(goal):
    sender = MagicMock(side_effect=accepted_sender)
    drafts, _ = make_drafts(sender)
    result = await prepare(drafts); review(drafts, result)
    blocked = await drafts.run(owner='one', request_id='send', goal=goal)
    assert blocked['code'] == 'review_required'; sender.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_manager_outcome_is_frozen_and_cancel_does_not_claim_retraction():
    sender = MagicMock(side_effect=RuntimeError('PRIVATE'))
    drafts, _ = make_drafts(sender)
    result = await prepare(drafts); review(drafts, result)
    failed = await drafts.run(owner='one', request_id='send', goal='Send it')
    assert failed['outcome_unknown'] and 'PRIVATE' not in json.dumps(failed)
    again = await drafts.run(owner='one', request_id='again', goal='Send it')
    assert again == failed and sender.call_count == 1
    edited = await drafts.run(owner='one', request_id='edit', goal='Change the draft to: Different text.')
    assert edited['code'] == 'attempted_draft'
    cleared = await drafts.run(owner='one', request_id='cancel', goal='Cancel the draft')
    assert 'does not retract' in cleared['display'] and 'Nothing was' not in cleared['display']


@pytest.mark.asyncio
async def test_new_chat_cannot_send_other_chats_reviewed_draft():
    sender = MagicMock(side_effect=accepted_sender)
    drafts, _ = make_drafts(sender)
    result = await prepare(drafts); review(drafts, result)
    blocked = await drafts.run(owner='new', request_id='send', goal='Send my Gmail draft')
    assert blocked['code'] == 'no_draft'; sender.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_request_cannot_resubmit_while_send_worker_finishes():
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def sender(draft, **kwargs):
        calls.append(draft); started.set()
        try:
            assert release.wait(5)
            return accepted_sender(draft)
        finally:
            finished.set()
    drafts, _ = make_drafts(sender)
    result = await prepare(drafts); review(drafts, result)
    task = asyncio.create_task(drafts.run(owner='one', request_id='send', goal='Send it'))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        again = await drafts.run(owner='one', request_id='again', goal='Send it')
        assert again['outcome_unknown'] and len(calls) == 1
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 3)
    again = await drafts.run(owner='one', request_id='later', goal='Send it')
    assert again['outcome_unknown'] and len(calls) == 1


@pytest.mark.asyncio
async def test_checked_runtime_marks_preview_and_sends_without_outer_model_or_whatsapp(monkeypatch):
    from tools import gmail_tools, whatsapp_tools
    from core.nodes import os_agent, supervisor_node
    sender = MagicMock(side_effect=accepted_sender)
    drafts, reads = make_drafts(sender)
    for module in (gmail_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', reads)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No outer model')))
    wrong = MagicMock(); wrong.ainvoke = AsyncMock(side_effect=AssertionError('No WhatsApp send'))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_send_draft', wrong)
    state = {'goal': 'Draft a Gmail reply saying tomorrow works.', 'session_id': 'one', 'request_id': 'prepare', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert result['completed_subtasks'][0]['status'] == 'succeeded'
    assert drafts.entries['one']['draft']['reviewed_request'] == 'prepare'
    state.update(goal='Send it', request_id='send')
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert result['completed_subtasks'][0]['status'] == 'succeeded' and sender.call_count == 1
    wrong.ainvoke.assert_not_called()


def test_read_search_for_subject_draft_is_not_a_local_draft_command():
    drafts, _ = make_drafts()
    assert not drafts.route_requested('one', 'Show Gmail emails with subject draft')


def test_manual_permission_upgrade_requests_send_but_never_calls_send_endpoint(monkeypatch):
    from tools import link_gmail
    store = MagicMock(); store.load.return_value = account_record(auth.READ_SCOPES)
    monkeypatch.setattr(link_gmail, 'CredentialStore', lambda: store)
    authorize = MagicMock(return_value=('code', 'verifier', 'http://127.0.0.1:12345/'))
    monkeypatch.setattr(link_gmail, 'authorize', authorize)
    monkeypatch.setattr(link_gmail, 'exchange_code', lambda *a, **kw: account_record())
    calls = []
    def transport(request):
        calls.append(request)
        assert request.method == 'GET' and request.url.path.endswith('/profile')
        return httpx.Response(200, json={'emailAddress': ACCOUNT['email']})
    monkeypatch.setattr(link_gmail, 'http_client', lambda: httpx.Client(transport=httpx.MockTransport(transport)))
    assert link_gmail.main(['--send-replies']) == 0 and len(calls) == 1
    assert authorize.call_args.kwargs['scopes'] == auth.SEND_SCOPES
    store.save.assert_called_once()
