import json
import time
from unittest.mock import MagicMock

import pytest

from core.gmail_reading import simple_read_request, explicit_request
from tests.test_gmail_reading import make_reader, default_transport
from tests.test_gmail_forwarding import manager, run, GOAL, ORIGINAL


@pytest.mark.parametrize('goal,count', [
    ('last 5 gmails', 5), ('show my latest email', 1), ('latest 5', 5),
    ('show the latest 4 emails', 4), ('Show my latest five Gmail emails', 5),
    ('read the last 10 emails', 10), ('“show my latest email”', 1),
    ('Show my unread Gmail emails', 5), ('list Gmail emails', 5)])
def test_basic_listing_wording_has_exact_human_limit(goal, count):
    assert simple_read_request(goal) == {'action': 'search', 'query': '', 'choice': None, 'limit': count}


@pytest.mark.parametrize('goal,choice', [('read message 4', 4), ('read email 4', 4),
    ('read 1', 1), ('the second one', 2), ('“Read email 1”', 1), ('read result 2', 2), ('2.', 2)])
def test_basic_read_wording_uses_one_number(goal, choice):
    assert simple_read_request(goal)['action'] == 'read'
    assert simple_read_request(goal)['choice'] == choice


@pytest.mark.parametrize('goal', ['Read email', 'Read the email', 'Read this email'])
def test_read_without_recency_or_count_preserves_selected_message(goal):
    assert simple_read_request(goal) == {'action': 'read', 'query': '', 'choice': None, 'limit': 5}


@pytest.mark.parametrize('goal', ['Search Gmail from Friend', 'Read D:\\gmail\\email.txt',
    'Read WhatsApp message 4', 'latest 5 AI news', 'Find the first Iron Man movie',
    'Forward this email to friend@example.com', 'Read email 1 and send it',
    'Summarize file.txt', 'Show emails about Spotify'])
def test_other_topics_and_complex_queries_do_not_use_basic_mail_parser(goal):
    assert simple_read_request(goal) is None


def test_short_listing_preserves_context_and_never_crosses_chats():
    reads, calls = make_reader(default_transport)
    assert explicit_request('last 5 gmails')
    assert reads.search(owner='one', goal='last 5 gmails')['verified']
    reads.observe('one', 'latest 5')
    assert reads.has_context('one') and reads.route_requested('one', 'latest 5')
    assert reads.search(owner='one', goal='latest 5')['verified']
    assert reads.execute(owner='one', goal='read message 2')['message']['id'] == 'abc2'
    count = len(calls)
    assert not reads.route_requested('two', 'latest 5')
    assert not reads.search(owner='two', goal='latest 5')['verified'] and len(calls) == count
    reads.observe('one', 'Find my WhatsApp chat with Friend')
    assert not reads.has_context('one') and not reads.route_requested('one', 'latest 5')


@pytest.mark.asyncio
async def test_actual_human_basic_request_overrides_model_action_query_choice_limit(monkeypatch):
    from tools import gmail_tools
    from core.agent_contracts import Execution, current_execution
    reads, calls = make_reader(default_transport)
    monkeypatch.setattr(gmail_tools, 'gmail_reads', reads)
    goals = [('last 5 gmails', 'search'), ('latest 5', 'search'), ('read message 2', 'read')]
    for goal, action in goals:
        token = current_execution.set(Execution(deadline=time.monotonic() + 50,
            max_calls=1, owner='one', input_source='gui', user_goal=goal))
        try:
            result = json.loads(await gmail_tools.gmail_read_emails.ainvoke({
                'action': 'summarize', 'query': 'from:unrequested@example.com', 'choice': 9, 'limit': 1}))
        finally: current_execution.reset(token)
        assert result['verified'] and result['action'] == action
    searches = [r for r in calls if r.url.path.endswith('/messages')]
    assert len(searches) == 2 and all(r.url.params['maxResults'] == '5' and r.url.params['q'] == 'in:inbox' for r in searches)
    assert calls[-1].url.path.endswith('/messages/abc2')


@pytest.mark.asyncio
async def test_runtime_wording_sequence_keeps_numbered_list_without_outer_model(monkeypatch):
    from tools import gmail_tools
    from core.nodes import os_agent, supervisor_node
    reads, calls = make_reader(default_transport)
    drafts, _, _, _ = manager()
    drafts.reads = reads
    for module in (gmail_tools, os_agent, supervisor_node):
        monkeypatch.setattr(module, 'gmail_reads', reads)
        monkeypatch.setattr(module, 'gmail_drafts', drafts)
    model = MagicMock(side_effect=AssertionError('Basic Gmail actions need no outer model'))
    monkeypatch.setattr(os_agent, 'get_driver', model)
    for i, goal in enumerate(['last 5 gmails', 'latest 5', 'read message 2', 'read email 1']):
        state = {'goal': goal, 'session_id': 'one', 'request_id': str(i), 'input_source': 'gui', 'dispatch_count': 0}
        route = await supervisor_node.run_supervisor(state)
        assert 'gmail_read_emails' in route['supervisor_task']
        completed = await os_agent.run_os_agent({**state, **route})
        item = completed['completed_subtasks'][0]
        assert item['status'] == 'succeeded' and item['connection_checked']
    assert reads.attachment_selection('one')['id'] == 'abc1'
    state = {'goal': '“' + GOAL, 'session_id': 'one', 'request_id': 'quoted-forward', 'input_source': 'gui', 'dispatch_count': 0}
    route = await supervisor_node.run_supervisor(state)
    assert 'gmail_reply_draft' in route['supervisor_task']
    completed = await os_agent.run_os_agent({**state, **route})
    assert completed['completed_subtasks'][0]['status'] == 'succeeded'
    assert drafts.entries['one']['draft']['to'] == 'friend@example.com'
    model.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('opening,closing', [('“', ''), ('“', '”'), ('"', ''), ('"', '"')])
async def test_pasted_quote_cannot_block_forward_or_change_note(opening, closing):
    drafts, _, sender, generator = manager()
    result = await run(drafts, opening + GOAL + closing)
    assert result['code'] == 'forward_ready'
    draft = drafts.entries['one']['draft']
    assert draft['to'] == 'friend@example.com' and draft['note'] == 'Please review this invoice.'
    assert draft['body'].endswith(ORIGINAL)
    sender.assert_not_called(); generator.assert_not_called()


@pytest.mark.asyncio
async def test_large_list_count_returns_actionable_limit_without_mail_access(monkeypatch):
    from tools import gmail_tools
    from core.agent_contracts import Execution, current_execution
    reads, calls = make_reader(default_transport)
    monkeypatch.setattr(gmail_tools, 'gmail_reads', reads)
    token = current_execution.set(Execution(deadline=time.monotonic() + 50, max_calls=1,
        owner='one', input_source='gui', user_goal='show the latest 20 emails'))
    try: result = json.loads(await gmail_tools.gmail_read_emails.ainvoke({}))
    finally: current_execution.reset(token)
    assert result['code'] == 'limit_exceeded' and '1 and 10' in result['display'] and not calls
