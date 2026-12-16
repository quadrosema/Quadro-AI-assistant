import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from core.agent_service import AgentService, TurnRequest
from core.conversation_context import context_for_turn, _related
from core.conversation_store import ConversationStore
from core.nodes import supervisor_node


def _exchange(store, key, user, reply, rid):
    store.append(key, 'user', user, request_id=rid)
    store.complete_turn(key, rid, reply)


def test_restart_context_is_per_chat_and_never_includes_pending_actions(tmp_path):
    path = tmp_path / 'chats.sqlite3'
    store = ConversationStore(path)
    a, b = store.create(), store.create()
    _exchange(store, a, 'My test plant is named Copper Fern.', 'I will remember that in this chat.', 'a1')
    _exchange(store, b, 'My test plant is named Blue Iris.', 'Understood.', 'b1')
    store.append(a, 'user', 'Delete my files', request_id='interrupted')
    store.set_turn_status(a, 'interrupted', 'interrupted')
    store.close()

    reopened = ConversationStore(path)
    try:
        context_a = asyncio.run(context_for_turn(reopened, a, 'current', 'What is my plant named?'))
        context_b = asyncio.run(context_for_turn(reopened, b, 'current', 'What is my plant named?'))
        assert 'Copper Fern' in context_a and 'Blue Iris' not in context_a
        assert 'Blue Iris' in context_b and 'Copper Fern' not in context_b
        assert 'Delete my files' not in context_a
        assert reopened.db.execute('PRAGMA user_version').fetchone()[0] == 4
    finally:
        reopened.close()


def test_summary_persists_and_is_removed_with_chat(tmp_path):
    store = ConversationStore(tmp_path / 'chats.sqlite3')
    key = store.create()
    for i in range(13):
        _exchange(store, key, f'Fact {i}: Cedar {i}', f'Understood, Cedar {i}.', f'r{i}')

    calls = []
    class Summarizer:
        async def ainvoke(self, messages):
            calls.append(messages[-1].content)
            return AIMessage(content='Older facts include Cedar 0, Cedar 1, and Cedar 2.')

    try:
        context = asyncio.run(context_for_turn(
            store, key, 'new', 'What was fact 0?', model_factory=lambda: Summarizer()))
        assert len(calls) == 1
        assert 'Cedar 0' in context and 'Cedar 12' in context
        summary, sequence = store.summary_state(key)
        assert sequence > 0 and 'Cedar 0' in summary
        context = asyncio.run(context_for_turn(
            store, key, 'newer', 'Tell me more', model_factory=lambda: Summarizer()))
        assert len(calls) == 1  # persisted summary avoids resummarizing after restart
        assert 'Cedar 0' in context
        store.delete(key)
        assert store.db.execute('SELECT COUNT(*) FROM conversation_summaries').fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_local_pdf_exchange_stays_out_of_conversation_context(tmp_path):
    store = ConversationStore(tmp_path / 'chats.sqlite3')
    try:
        key = store.create()
        _exchange(store, key, 'Summarize "Private.pdf" in Downloads locally.', 'Private invoice text.', 'pdf')
        for i in range(12):
            _exchange(store, key, f'Fact {i}', f'Confirmed fact {i}.', f'regular{i}')
        calls = []

        class Summarizer:
            async def ainvoke(self, messages):
                calls.append(messages[-1].content)
                return AIMessage(content='Earlier facts confirmed.')

        context = await context_for_turn(store, key, 'next', 'private invoice', model_factory=Summarizer)
        assert len(calls) == 1
        assert all('Private' not in text for text in [context, calls[0]])
        assert any(row['content'] == 'Private invoice text.' for row in store.messages(key))
    finally:
        store.close()


def test_incomplete_and_failed_turns_are_excluded_and_reply_is_atomic(tmp_path):
    store = ConversationStore(tmp_path / 'chats.sqlite3')
    key = store.create()
    try:
        store.append(key, 'user', 'Unsent instruction', request_id='pending')
        store.append(key, 'user', 'Failed instruction', request_id='failed')
        store.set_turn_status(key, 'failed', 'failed')
        assert store.completed_exchanges(key) == []
        _exchange(store, key, 'The answer is Quartz.', 'Noted.', 'ok')
        pairs = store.completed_exchanges(key)
        assert len(pairs) == 1 and pairs[0][1] == 'The answer is Quartz.'
        with pytest.raises(KeyError):
            store.complete_turn(key, 'pending-missing', 'Bad reply')
        assert len(store.messages(key)) == 4
    finally:
        store.close()


def test_v2_migration_preserves_existing_messages(tmp_path):
    path = tmp_path / 'old.sqlite3'
    db = sqlite3.connect(path)
    db.executescript('''
        CREATE TABLE conversations(id TEXT PRIMARY KEY,title TEXT,created_at TEXT,updated_at TEXT,custom_title INTEGER);
        CREATE TABLE messages(sequence INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,conversation_id TEXT,role TEXT,content TEXT,status TEXT,created_at TEXT);
        CREATE TABLE attachments(id TEXT PRIMARY KEY,message_id TEXT,name TEXT,mime TEXT,data BLOB);
        CREATE TABLE preferences(key TEXT PRIMARY KEY,value TEXT);
        INSERT INTO conversations VALUES('old','Old chat','','',0);
        INSERT INTO messages(id,conversation_id,role,content,status,created_at) VALUES('u','old','user','My plant is Fern','saved','');
        INSERT INTO messages(id,conversation_id,role,content,status,created_at) VALUES('a','old','assistant','Understood','completed','');
        PRAGMA user_version=2;
    ''')
    db.close()
    store = ConversationStore(path)
    try:
        assert store.db.execute('PRAGMA user_version').fetchone()[0] == 4
        assert [m['content'] for m in store.messages('old')] == ['My plant is Fern', 'Understood']
        assert store.completed_exchanges('old')[0][1:] == ('My plant is Fern', 'Understood')
    finally:
        store.close()


def test_agent_service_injects_saved_context_without_resuming_old_graph(tmp_path):
    store = ConversationStore(tmp_path / 'chats.sqlite3')
    key = store.create()
    _exchange(store, key, 'The plant is Copper Fern.', 'Understood.', 'older')
    seen = []

    class Graph:
        async def astream(self, inputs, config):
            seen.append((inputs, config))
            yield {'supervisor_node': {'messages': [AIMessage(content='Copper Fern, sir.')]}}
        def get_state(self, config):
            return SimpleNamespace(values={})

    async def scenario():
        async def provider(session_id, request_id, goal):
            return await context_for_turn(store, session_id[5:], request_id, goal)
        service = AgentService(Graph(), 'legacy', asyncio.get_running_loop(), provider)
        await service._process_turn(TurnRequest('current', 'What is my plant named?', 'gui', 'chat_' + key))

    try:
        asyncio.run(scenario())
        inputs, config = seen[0]
        assert config['configurable']['thread_id'] == 'chat_' + key
        assert 'Copper Fern' in inputs['conversation_context']
        assert [message.content for message in inputs['messages']] == ['What is my plant named?']
        assert 'pending_confirmation' not in inputs
    finally:
        store.close()


def test_supervisor_reads_saved_history_as_reference_not_a_new_command(monkeypatch):
    class Driver:
        seen = None
        def bind(self, **kwargs):
            return self
        async def ainvoke(self, messages):
            self.seen = messages
            return AIMessage(content='{"next":"FINISH","synthesis":"Copper Fern, sir."}')
    driver = Driver()
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    result = asyncio.run(supervisor_node.run_supervisor({
        'goal': 'What was the plant called?',
        'messages': [HumanMessage(content='What was the plant called?')],
        'conversation_context': 'User: My plant is Copper Fern.\nJarvis: Understood.',
        'completed_subtasks': [],
        'dispatch_count': 0,
    }))
    assert result['next_agent'] == 'FINISH'
    prompt = driver.seen[1].content
    assert 'Copper Fern' in prompt
    assert 'READ-ONLY REFERENCE' in prompt
    assert 'CURRENT GOAL: What was the plant called?' in prompt


def test_related_corrections_are_presented_chronologically():
    old = (2, 'The project vehicle is Orbit Coupe; vehicle chosen for project.', 'Noted.')
    correction = (20, 'The project vehicle is now Cedar Wagon.', 'Correction noted.')
    assert _related([old, correction], 'project vehicle chosen') == [old, correction]


def test_legacy_system_failures_are_excluded_without_rewriting_history(tmp_path):
    store = ConversationStore(tmp_path / 'legacy.sqlite3')
    key = store.create()
    try:
        store.append(key, 'user', 'Remember this failed command')
        store.append(key, 'assistant', "I'm sorry, sir. My routing logic timed out. Let's try that again.", status='completed')
        _exchange(store, key, 'Explain a timeout error', 'A timeout error means waiting too long.', 'normal')
        pairs = store.completed_exchanges(key)
        assert len(pairs) == 1 and pairs[0][1] == 'Explain a timeout error'
        assert len(store.messages(key)) == 4
        assert store.messages(key)[1]['status'] == 'completed'  # Preserve original transcript.
    finally:
        store.close()


@pytest.mark.parametrize('goal', [
    'What have I told you in this chat?',
    'What have I told you in this conversation?',
    'What have I told you في هذه المحادثة؟',
    'What have I told you en esta conversación?',
    'What have I told you dans cette conversation?',
])
def test_explicit_chat_recall_does_not_force_vault_search(monkeypatch, goal):
    class Driver:
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            return AIMessage(content='{"next":"FINISH","synthesis":"Unknown in this chat."}')
    monkeypatch.setattr(supervisor_node, 'get_driver', Driver)
    result = asyncio.run(supervisor_node.run_supervisor({
        'goal': goal, 'messages': [HumanMessage(content=goal)],
        'conversation_context': '', 'completed_subtasks': [],
    }))
    assert result['next_agent'] == 'FINISH'
    assert not result.get('turn_error')


def test_chat_context_prevents_outdated_profile_shortcut(monkeypatch):
    class Driver:
        seen = None
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            self.seen = messages[-1].content
            return AIMessage(content='{"next":"FINISH","synthesis":"Cobalt Garden."}')
    driver = Driver()
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    result = asyncio.run(supervisor_node.run_supervisor({
        'goal': 'What is my current focus?',
        'user_profile': 'Focus: Retired Orchard',
        'conversation_context': 'User: Correction: my focus is now Cobalt Garden.\nJarvis: Noted.',
        'completed_subtasks': [],
    }))
    assert result['messages'][0].content == 'Cobalt Garden.'
    assert 'Cobalt Garden' in driver.seen and 'Retired Orchard' in driver.seen


def test_existing_chat_recall_without_explicit_scope_is_not_forced_into_vault(monkeypatch):
    class Driver:
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            return AIMessage(content='{"next":"FINISH","synthesis":"Cedar Wagon."}')
    monkeypatch.setattr(supervisor_node, 'get_driver', Driver)
    result = asyncio.run(supervisor_node.run_supervisor({
        'goal': 'What have I told you about the project vehicle?',
        'conversation_context': 'User: The project vehicle is Cedar Wagon.\nJarvis: Noted.',
        'completed_subtasks': [],
    }))
    assert result['next_agent'] == 'FINISH'
    assert result['messages'][0].content == 'Cedar Wagon.'


def test_summary_failure_preserves_prior_cursor_and_recent_correction_after_restart(tmp_path):
    path = tmp_path / 'summary.sqlite3'
    store = ConversationStore(path)
    key = store.create()
    for i in range(25):
        _exchange(store, key, f'Project fact {i}', 'Noted.', f'r{i}')
    through = store.completed_exchanges(key)[7][0]
    store.save_summary(key, 'Earlier project vehicle: Orbit Coupe.', through)
    _exchange(store, key, 'Correction: project vehicle now Cedar Wagon.', 'Noted.', 'correction')
    store.close()
    reopened = ConversationStore(path)
    class Offline:
        async def ainvoke(self, messages):
            raise RuntimeError('simulated provider outage')
    try:
        context = asyncio.run(context_for_turn(reopened, key, 'new', 'project vehicle', model_factory=Offline))
        assert reopened.summary_state(key) == ('Earlier project vehicle: Orbit Coupe.', through)
        assert 'Cedar Wagon' in context and 'Additional earlier exchanges' in context
        assert '[Exchange ending at message' in context
        assert len(reopened.messages(key)) == 52
    finally:
        reopened.close()
