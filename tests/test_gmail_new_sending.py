import base64
from email import policy
from email.parser import BytesParser
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import gmail_auth as auth
from core.gmail_drafts import GmailDrafts, revised
from core.gmail_sending import FIELDS, build_message, draft_account, send_draft, signature
from tests.test_gmail_connection import ACCOUNT, Store
from tests.test_gmail_sending import (Journal, Provider, account_record, snapshot as reply_snapshot,
    accepted_sender, review)

GOAL = 'Draft a new email to friend@example.com with subject Jarvis test saying exactly: Hello, this is a test.'


def snapshot(**changes):
    return revised({'kind': 'new', 'to': 'friend@example.com', 'subject': 'Jarvis test',
        'body': 'Hello, this is a test.', 'account': dict(ACCOUNT), **changes})


class NewProvider(Provider):
    def __call__(self, request):
        if request.method == 'GET':
            assert str(request.url) == auth.USERINFO_URL or request.url.path.endswith('/messages/fed1'), 'New sends cannot read a source email'
        return super().__call__(request)


def send(draft=None, *, provider=None, journal=None, store=None):
    draft, provider, journal = draft or snapshot(), provider or NewProvider(), journal or Journal()
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        result = send_draft(draft, client=client, journal=journal, store=store or Store(account_record()))
    return result, provider, journal


def manager(*, loader=None, sender=None):
    reads = MagicMock(); reads.has_context.return_value = False
    reads.execute.side_effect = AssertionError('No source-email read for composition')
    writer = AsyncMock(side_effect=AssertionError('Exact dictation needs no model'))
    sender = sender or MagicMock(side_effect=accepted_sender)
    loader = loader or MagicMock(return_value=dict(ACCOUNT))
    return GmailDrafts(reads, sender=sender, account_loader=loader, new_generator=writer), reads, loader, sender


async def prepare(drafts, request='prepare', goal=GOAL):
    return await drafts.run(owner='one', request_id=request, goal=goal)


def test_new_mime_has_no_thread_or_reply_headers_and_preserves_unicode():
    draft = snapshot(subject='موعد الغد', body='سأحضر غداً. Gracias, à demain.')
    payload, mid = build_message(draft)
    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload['raw']))
    assert set(payload) == {'raw'} and not mime['In-Reply-To'] and not mime['References']
    assert mime['From'] == ACCOUNT['email'] and mime['To'] == 'friend@example.com'
    assert mime['Subject'] == draft['subject'] and mime.get_content().strip() == draft['body']
    assert mime['Message-ID'] == mid and not mime['Cc'] and not mime['Bcc']


@pytest.mark.parametrize('changes', [{'to': 'a@example.com, b@example.com'},
    {'subject': 'Test\r\nBcc: other@example.com'}, {'account': {**ACCOUNT, 'email_verified': False}},
    {'kind': 'unknown'}, {'message_id': 'abc1'}, {'thread_id': 'def1'},
    {'rfc_message_id': '<parent@example.com>'}, {'references': '<parent@example.com>'}])
def test_invalid_or_reply_contaminated_new_message_never_reaches_provider(changes):
    result, provider, journal = send(snapshot(**changes))
    assert not result['attempted'] and not provider.calls and not journal.entries


def test_explicit_new_email_to_self_is_allowed_without_source_email():
    result, provider, _ = send(snapshot(to=ACCOUNT['email']))
    assert result['submitted'] and provider.posts == 1 and provider.mime['To'] == ACCOUNT['email']


def test_new_send_acceptance_checks_only_identity_and_new_sent_copy():
    result, provider, _ = send()
    assert result['submitted'] and result['sent_copy_verified'] and provider.posts == 1
    assert not result['delivery_checked'] and not result['read_checked']
    assert 'Email submitted to Gmail' in result['display']
    assert len([r for r in provider.calls if r.method == 'GET']) == 2


def test_preview_account_helper_verifies_identity_only_and_returns_no_credentials():
    calls = []
    def transport(request):
        calls.append(request)
        assert request.method == 'GET' and str(request.url) == auth.USERINFO_URL
        return httpx.Response(200, json=ACCOUNT)
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        account = draft_account(client=client, store=Store(account_record()))
    assert account == ACCOUNT and len(calls) == 1
    assert set(account) == {'sub', 'email', 'email_verified'}


def test_reply_journal_fingerprints_are_unchanged_by_new_email_support():
    draft = reply_snapshot()
    legacy = {k: draft.get(k) for k in FIELDS}
    legacy['account'] = {'sub': ACCOUNT['sub'], 'email': ACCOUNT['email'].casefold()}
    old_key = hashlib.sha256(json.dumps(legacy, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    assert signature(draft) == old_key
    new = snapshot(); assert signature(new) != signature({k: v for k, v in new.items() if k != 'kind'})


def test_duplicate_new_message_is_blocked_even_if_recreated_after_restart():
    draft = snapshot()
    result, provider, journal = send(draft)
    assert result['submitted'] and provider.posts == 1
    again, provider, _ = send(revised(draft), journal=Journal(journal.entries))
    assert again['code'] == 'already_submitted' and not provider.calls


@pytest.mark.parametrize('response', [500, 302, 'malformed', httpx.ReadTimeout('PRIVATE TOKEN')])
def test_uncertain_new_send_never_reposts_after_restart(response):
    draft = snapshot()
    result, provider, journal = send(draft, provider=NewProvider(response=response))
    assert result['outcome_unknown'] and provider.posts == 1
    assert 'PRIVATE' not in json.dumps(result)
    again, provider, _ = send(revised(draft), journal=Journal(journal.entries))
    assert again['outcome_unknown'] and not provider.calls


def test_changed_account_or_missing_send_scope_blocks_before_reservation():
    for draft, store in [(snapshot(account={**ACCOUNT, 'sub': 'other'}), Store(account_record())),
            (snapshot(account={**ACCOUNT, 'email': 'other@example.com'}), Store(account_record())),
            (snapshot(), Store(account_record(auth.READ_SCOPES)))]:
        result, provider, journal = send(draft, store=store)
        assert not result['attempted'] and provider.posts == 0 and not journal.entries
        assert result['code'] in {'account_changed', 'send_permission_required'}


def test_known_new_send_rejection_needs_a_new_operation_before_retry():
    draft = snapshot()
    result, _, journal = send(draft, provider=NewProvider(response=403))
    assert result['code'] == 'rejected' and not result['outcome_unknown']
    again, provider, _ = send(draft, journal=journal)
    assert again['code'] == 'already_rejected' and not provider.calls
    fresh, provider, _ = send(revised(draft), journal=journal)
    assert fresh['submitted'] and provider.posts == 1


@pytest.mark.asyncio
async def test_new_preview_binds_from_and_requires_later_exact_review_before_send():
    drafts, reads, loader, sender = manager()
    result = await prepare(drafts)
    assert result['verified'] and f'From: {ACCOUNT["email"]}' in result['display']
    assert 'not saved to Gmail or sent' in result['display']
    loader.assert_called_once(); reads.execute.assert_not_called(); sender.assert_not_called()
    blocked = await drafts.run(owner='one', request_id='no-review', goal='Send it')
    assert blocked['code'] == 'review_required'; sender.assert_not_called()
    assert not drafts.mark_reviewed('one', result['preview_id'], 'prepare', result['display'] + 'changed')
    review(drafts, result)
    sent = await drafts.run(owner='one', request_id='send', goal='Send the new email')
    assert sent['submitted'] and sender.call_count == 1
    frozen = sender.call_args.args[0]
    assert set(frozen) == {'kind', 'to', 'subject', 'body', 'account', 'operation_id'}
    assert frozen['kind'] == 'new' and frozen['to'] == 'friend@example.com' and frozen['account'] == ACCOUNT
    again = await drafts.run(owner='one', request_id='again', goal='Send it')
    assert again['code'] == 'already_submitted' and sender.call_count == 1


@pytest.mark.asyncio
async def test_summary_to_self_reports_refused_refresh_and_recovers_after_relink():
    refused = auth.GmailAuthError('reauthorization_required', 'Token refresh: Google refused this authorization.')
    drafts, reads, _, sender = manager(loader=MagicMock(side_effect=[dict(ACCOUNT), refused, dict(ACCOUNT)]))
    await prepare(drafts)
    old = dict(drafts.entries['one']['draft'])
    fields = dict(owner='one', recipient='me', subject='Notes', summary='The workshop covers data classification.')
    blocked = await drafts.prepare_summary(request_id='blocked', **fields)
    assert blocked['code'] == 'reauthorization_required' and 'Reconnect Gmail' in blocked['display']
    assert drafts.entries['one']['draft'] == old
    ready = await drafts.prepare_summary(request_id='after-relink', **fields)
    assert ready['code'] == 'draft_ready' and f'To: {ACCOUNT["email"]}' in ready['display']
    assert drafts.entries['one']['draft']['body'] == fields['summary']
    reads.execute.assert_not_called()
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_account_binding_failure_keeps_local_draft_unsendable_until_shown_again():
    loader = MagicMock(side_effect=[RuntimeError('PRIVATE TOKEN'), dict(ACCOUNT)])
    drafts, _, _, sender = manager(loader=loader)
    result = await prepare(drafts)
    assert result['verified'] and 'linked sender could not be verified' in result['display']
    assert 'PRIVATE' not in json.dumps(result)
    assert not drafts.mark_reviewed('one', result['preview_id'], 'prepare', result['display'])
    result = await drafts.run(owner='one', request_id='send', goal='Send it')
    assert result['code'] == 'new_email_sending_disabled'; sender.assert_not_called()
    shown = await drafts.run(owner='one', request_id='show', goal='Show my new email draft')
    assert f'From: {ACCOUNT["email"]}' in shown['display'] and loader.call_count == 2
    review(drafts, shown, 'show')
    assert (await drafts.run(owner='one', request_id='send-after-show', goal='Send it'))['submitted']


@pytest.mark.asyncio
@pytest.mark.parametrize('goal', ['Send it and change the body to yes', 'Send it to other@example.com', 'Send it tomorrow'])
async def test_combined_or_delayed_send_cannot_use_an_old_review(goal):
    drafts, _, _, sender = manager()
    result = await prepare(drafts); review(drafts, result)
    blocked = await drafts.run(owner='one', request_id='send', goal=goal)
    assert blocked['code'] == 'review_required'; sender.assert_not_called()


@pytest.mark.asyncio
async def test_recipient_subject_body_edits_each_require_a_fresh_complete_preview():
    drafts, _, _, sender = manager()
    old = await prepare(drafts); review(drafts, old)
    for i, goal in enumerate(['Change the recipient to: other@example.com',
            'Change the subject to: Updated subject', 'Change the draft to: Updated body.']):
        new = await drafts.run(owner='one', request_id=f'edit{i}', goal=goal)
        assert new['verified'] and not drafts.mark_reviewed('one', old['preview_id'], 'old', old['display'])
        assert (await drafts.run(owner='one', request_id=f'blocked{i}', goal='Send it'))['code'] == 'review_required'
        sender.assert_not_called()
        review(drafts, new, f'edit{i}'); old = new
    assert (await drafts.run(owner='one', request_id='send', goal='Send it'))['submitted']
    frozen = sender.call_args.args[0]
    assert frozen['to'] == 'other@example.com' and frozen['subject'] == 'Updated subject' and frozen['body'] == 'Updated body.'


@pytest.mark.asyncio
async def test_rejected_edit_or_silent_mutation_invalidates_review():
    drafts, _, _, sender = manager()
    result = await prepare(drafts); review(drafts, result)
    failed = await drafts.run(owner='one', request_id='bad-edit', goal='Change the recipient to: Boss')
    assert not failed['verified']
    assert (await drafts.run(owner='one', request_id='send1', goal='Send it'))['code'] == 'review_required'
    result = await drafts.run(owner='one', request_id='show', goal='Show my draft'); review(drafts, result, 'show')
    drafts.entries['one']['draft']['to'] = 'different@example.com'
    assert (await drafts.run(owner='one', request_id='send2', goal='Send it'))['code'] == 'review_required'
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_same_turn_confirmation_and_new_chat_cannot_send():
    drafts, _, _, sender = manager()
    result = await prepare(drafts); review(drafts, result, 'send')
    assert (await drafts.run(owner='one', request_id='send', goal='Send it'))['code'] == 'review_required'
    assert (await drafts.run(owner='other', request_id='other', goal='Send my Gmail draft'))['code'] == 'no_draft'
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_attempted_new_email_is_frozen_and_cancelling_does_not_retract():
    from core.gmail_sending import unknown_receipt
    drafts, _, _, sender = manager(sender=MagicMock(return_value=unknown_receipt()))
    result = await prepare(drafts); review(drafts, result)
    assert (await drafts.run(owner='one', request_id='send', goal='Send it'))['outcome_unknown']
    assert (await drafts.run(owner='one', request_id='edit', goal='Change the draft to: Retry'))['code'] == 'attempted_draft'
    assert (await drafts.run(owner='one', request_id='repeat', goal='Send it'))['outcome_unknown']
    assert sender.call_count == 1
    cleared = await drafts.run(owner='one', request_id='cancel', goal='Cancel the draft')
    assert 'does not retract' in cleared['display']


@pytest.mark.asyncio
async def test_runtime_marks_new_email_review_and_never_routes_send_to_whatsapp(monkeypatch):
    from tools import gmail_tools, whatsapp_tools
    from core.nodes import os_agent, supervisor_node
    drafts, reads, _, sender = manager()
    for module in (gmail_tools, os_agent, supervisor_node): monkeypatch.setattr(module, 'gmail_drafts', drafts)
    monkeypatch.setattr(supervisor_node, 'gmail_reads', reads)
    monkeypatch.setattr(os_agent, 'get_driver', MagicMock(side_effect=AssertionError('No outer model')))
    wrong = MagicMock(); wrong.ainvoke = AsyncMock(side_effect=AssertionError('No WhatsApp send'))
    monkeypatch.setattr(whatsapp_tools, 'whatsapp_send_draft', wrong)
    state = {'goal': GOAL, 'session_id': 'one', 'request_id': 'prepare', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert drafts.entries['one']['draft']['reviewed_request'] == 'prepare'
    state.update(goal='Send it', request_id='send')
    route = await supervisor_node.run_supervisor(state)
    result = await os_agent.run_os_agent({**state, **route})
    assert result['completed_subtasks'][0]['status'] == 'succeeded' and sender.call_count == 1
    reads.execute.assert_not_called(); wrong.ainvoke.assert_not_called()
