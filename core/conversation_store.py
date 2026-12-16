"""Local transcripts only. Agent checkpoints and shared knowledge are separate.

One connection per store, owned by its creating thread. Each mutation commits
atomically before the UI reports success. No model/runtime imports.
"""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from core.attachments import Attachment, MAX_FILES, validate_snapshot

DEFAULT_PATH = Path(__file__).resolve().parents[1] / 'data' / 'conversations.sqlite3'

# Exact system fallback replies from before structured TurnError was introduced.
# Keep the original transcript unchanged, but do not reconstruct these as success.
_LEGACY_FAILURE_REPLIES = frozenset({
    "I'm sorry, sir. My routing logic timed out. Let's try that again.",
    'I encountered a routing error. Please try again.',
    'I encountered an internal routing error. Please try again.',
    'Ceiling hit. Terminating loop to save VRAM.',
})


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


class ConversationStore:
    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        try:
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, 2, 3, 4):
                raise ValueError(f'Unsupported conversation database version: {version}')
            if version == 0:
                self.db.executescript('''
                    BEGIN;
                    CREATE TABLE conversations (
                        id TEXT PRIMARY KEY, title TEXT NOT NULL,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                        custom_title INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE messages (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        id TEXT NOT NULL UNIQUE,
                        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                        role TEXT NOT NULL CHECK(role IN ('user','assistant')),
                        content TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('saved','completed','failed','interrupted')),
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX messages_by_conversation ON messages(conversation_id, sequence);
                    CREATE TABLE preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    PRAGMA user_version=1;
                    COMMIT;
                ''')
                version = 1
            if version == 1:
                self.db.executescript('''
                    BEGIN;
                    CREATE TABLE IF NOT EXISTS attachments (
                        id TEXT PRIMARY KEY,
                        message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                        name TEXT NOT NULL,
                        mime TEXT NOT NULL,
                        data BLOB NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS attachments_by_message ON attachments(message_id);
                    PRAGMA user_version=2;
                    COMMIT;
                ''')
                version = 2
            if version == 2:
                columns = {row['name'] for row in self.db.execute('PRAGMA table_info(messages)')}
                add_request_id = ('' if 'request_id' in columns else
                                  'ALTER TABLE messages ADD COLUMN request_id TEXT;')
                self.db.executescript(f'''
                    BEGIN;
                    {add_request_id}
                    CREATE INDEX IF NOT EXISTS messages_by_request ON messages(request_id);
                    CREATE TABLE IF NOT EXISTS conversation_summaries (
                        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
                        summary TEXT NOT NULL,
                        through_sequence INTEGER NOT NULL DEFAULT 0
                    );
                    PRAGMA user_version=3;
                    COMMIT;
                ''')
                version = 3
            if version == 3:
                columns = {row['name'] for row in self.db.execute('PRAGMA table_info(messages)')}
                add_detail = ('' if 'detail' in columns else
                              "ALTER TABLE messages ADD COLUMN detail TEXT NOT NULL DEFAULT '';")
                self.db.executescript(f'''
                    BEGIN;
                    {add_detail}
                    PRAGMA user_version=4;
                    COMMIT;
                ''')
        except Exception:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def preference(self, key):
        row = self.db.execute('SELECT value FROM preferences WHERE key=?', (key,)).fetchone()
        return row['value'] if row else None

    def set_preference(self, key, value):
        with self.db:
            self.db.execute('INSERT INTO preferences VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, value))

    def preference(self, key):
        row = self.db.execute('SELECT value FROM preferences WHERE key=?', (key,)).fetchone()
        return row['value'] if row else None

    def set_preference(self, key, value):
        with self.db:
            self.db.execute('INSERT INTO preferences VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, value))

    def list_conversations(self):
        return [dict(row) for row in self.db.execute(
            'SELECT * FROM conversations ORDER BY updated_at DESC, id')]

    def get(self, conversation_id):
        row = self.db.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if row is None:
            raise KeyError('Conversation no longer exists')
        return dict(row)

    def create(self):
        key, timestamp = uuid4().hex, now()
        with self.db:
            self.db.execute('INSERT INTO conversations VALUES (?,?,?,?,0)',
                            (key, 'New conversation', timestamp, timestamp))
            self._set_active(key)
        return key

    def _set_active(self, key):
        self.db.execute("INSERT INTO preferences VALUES ('active',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key,))

    def set_active(self, key):
        self.get(key)
        with self.db:
            self._set_active(key)

    def active(self):
        row = self.db.execute("SELECT value FROM preferences WHERE key='active'").fetchone()
        if row and self.db.execute('SELECT 1 FROM conversations WHERE id=?', (row[0],)).fetchone():
            return row[0]
        chats = self.list_conversations()
        return chats[0]['id'] if chats else None

    def messages(self, key):
        self.get(key)
        rows = [dict(row) for row in self.db.execute(
            'SELECT * FROM messages WHERE conversation_id=? ORDER BY sequence', (key,))]
        for row in rows:
            row['attachments'] = [Attachment(item['name'], item['mime'], item['data'])
                                  for item in self.db.execute(
                                      'SELECT name,mime,data FROM attachments WHERE message_id=? ORDER BY rowid',
                                      (row['id'],))]
        return rows

    def append(self, key, role, content, status='saved', attachments=(), request_id=None):
        if not isinstance(content, str) or (not content.strip() and not attachments):
            raise ValueError('Message cannot be empty')
        if role not in ('user', 'assistant') or status not in ('saved', 'completed', 'failed', 'interrupted'):
            raise ValueError('Invalid message role or status')
        if role != 'user' and attachments:
            raise ValueError('Only user messages may have attachments')
        if len(attachments) > MAX_FILES or any(not isinstance(item, Attachment) for item in attachments):
            raise ValueError('Invalid attachments')
        message_id, timestamp = uuid4().hex, now()
        with self.db:
            chat = self.get(key)
            first_user = not self.db.execute("SELECT 1 FROM messages WHERE conversation_id=? AND role='user' LIMIT 1", (key,)).fetchone()
            self.db.execute('INSERT INTO messages(id,conversation_id,role,content,status,created_at,request_id) VALUES (?,?,?,?,?,?,?)',
                            (message_id, key, role, content, status, timestamp, request_id))
            for item in attachments:
                self.db.execute('INSERT INTO attachments(id,message_id,name,mime,data) VALUES (?,?,?,?,?)',
                                (uuid4().hex, message_id, item.name, item.mime, item.data))
            title = chat['title']
            if role == 'user' and first_user and not chat['custom_title']:
                title = (' '.join(content.split()) or attachments[0].name)[:60]
            self.db.execute('UPDATE conversations SET title=?, updated_at=? WHERE id=?', (title, timestamp, key))
        return message_id

    def attachment_catalog(self, key, before_request_id=None):
        """Metadata only, scoped to one chat and optionally strictly before a turn.
        Saved files from failed turns remain reviewable; no old action is replayed.
        """
        self.get(key)
        cutoff = self._attachment_cutoff(key, before_request_id)
        return [dict(row) for row in self.db.execute(
            'SELECT a.id,a.name,a.mime,length(a.data) AS bytes,m.sequence,m.created_at,m.status,'
            'substr(m.content,1,160) AS message FROM attachments a JOIN messages m ON m.id=a.message_id '
            "WHERE m.conversation_id=? AND m.role='user' AND m.sequence<? ORDER BY m.sequence DESC,a.rowid",
            (key, cutoff))]

    def _attachment_cutoff(self, key, request_id):
        if request_id is None:
            return 9223372036854775807
        row = self.db.execute("SELECT sequence FROM messages WHERE conversation_id=? AND request_id=? AND role='user'",
                              (key, request_id)).fetchone()
        if not row:
            raise KeyError('Attachment request does not belong to this conversation')
        return row['sequence']

    def load_attachments(self, key, ids, before_request_id=None):
        """Load exact stored versions; reject wrong-chat/future/missing IDs as a unit."""
        self.get(key)
        if not ids or len(ids) > MAX_FILES or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise ValueError(f'Select 1–{MAX_FILES} distinct saved files')
        cutoff = self._attachment_cutoff(key, before_request_id)
        placeholders = ','.join('?' for _ in ids)
        rows = self.db.execute(
            'SELECT a.id,a.name,a.mime,a.data FROM attachments a JOIN messages m ON m.id=a.message_id '
            f"WHERE m.conversation_id=? AND m.role='user' AND m.sequence<? AND a.id IN ({placeholders})",
            (key, cutoff, *ids)).fetchall()
        if len(rows) != len(ids):
            raise KeyError('A selected snapshot is unavailable in this conversation; choose it again in Chat files')
        by_id = {row['id']: Attachment(row['name'], row['mime'], row['data']) for row in rows}
        selected = tuple(by_id[i] for i in ids)
        for attachment in selected:
            validate_snapshot(attachment)
        return selected

    def complete_turn(self, key, request_id, reply):
        """Save the reply and mark its user turn complete in one transaction."""
        if not reply or not reply.strip():
            raise ValueError('Reply cannot be empty')
        message_id, timestamp = uuid4().hex, now()
        with self.db:
            cursor = self.db.execute(
                "UPDATE messages SET status='completed' WHERE conversation_id=? AND request_id=? AND role='user' AND status='saved'",
                (key, request_id),
            )
            if cursor.rowcount != 1:
                raise KeyError('Submitted user turn is missing or already finished')
            self.db.execute(
                'INSERT INTO messages(id,conversation_id,role,content,status,created_at,request_id) VALUES (?,?,?,?,?,?,?)',
                (message_id, key, 'assistant', reply, 'completed', timestamp, request_id),
            )
            self.db.execute('UPDATE conversations SET updated_at=? WHERE id=?', (timestamp, key))
        return message_id

    def set_turn_status(self, key, request_id, status, detail=''):
        if status not in ('completed', 'failed', 'interrupted'):
            raise ValueError('Invalid turn status')
        with self.db:
            cursor = self.db.execute(
                "UPDATE messages SET status=?,detail=? WHERE conversation_id=? AND request_id=? AND role='user' AND status='saved'",
                (status, str(detail), key, request_id),
            )
            if cursor.rowcount != 1:
                raise KeyError('Submitted user turn is missing or already finished')

    def recover_interrupted(self):
        """Called once at GUI startup, after acquiring the single-instance lock."""
        with self.db:
            return self.db.execute(
                "UPDATE messages SET status='interrupted',detail=? "
                "WHERE role='user' AND status='saved' AND request_id IS NOT NULL",
                ('Interrupted when Jarvis closed. Review before retrying; an action may have already run.',),
            ).rowcount

    def completed_exchanges(self, key, exclude_request_id=None):
        """Text-only completed exchanges; no attachment bytes or pending commands."""
        self.get(key)
        rows = self.db.execute(
            'SELECT sequence, role, content, status, request_id FROM messages '
            'WHERE conversation_id=? ORDER BY sequence', (key,),
        )
        pending_by_request = {}
        pending_legacy = None
        exchanges = []
        for row in rows:
            rid = row['request_id']
            if rid and rid == exclude_request_id:
                continue
            if row['role'] == 'user':
                if rid:
                    pending_by_request[rid] = row
                else:
                    pending_legacy = row
            elif row['status'] == 'completed':
                user = pending_by_request.pop(rid, None) if rid else pending_legacy
                if not rid:
                    pending_legacy = None
                if (user and user['status'] in ('saved', 'completed')
                        and row['content'].strip() not in _LEGACY_FAILURE_REPLIES):
                    exchanges.append((row['sequence'], user['content'], row['content']))
        return exchanges

    def summary_state(self, key):
        self.get(key)
        row = self.db.execute(
            'SELECT summary, through_sequence FROM conversation_summaries WHERE conversation_id=?',
            (key,),
        ).fetchone()
        return (row['summary'], row['through_sequence']) if row else ('', 0)

    def save_summary(self, key, summary, through_sequence):
        if not isinstance(summary, str) or not summary.strip() or through_sequence <= 0:
            raise ValueError('Invalid conversation summary')
        with self.db:
            self.get(key)
            self.db.execute(
                'INSERT INTO conversation_summaries(conversation_id,summary,through_sequence) VALUES (?,?,?) '
                'ON CONFLICT(conversation_id) DO UPDATE SET summary=excluded.summary, '
                'through_sequence=excluded.through_sequence '
                'WHERE excluded.through_sequence > conversation_summaries.through_sequence',
                (key, summary.strip(), through_sequence),
            )

    def rename(self, key, title):
        title = title.strip()
        if not title or len(title) > 120:
            raise ValueError('Use a title between 1 and 120 characters')
        with self.db:
            self.get(key)
            self.db.execute('UPDATE conversations SET title=?, custom_title=1, updated_at=? WHERE id=?', (title, now(), key))

    def delete(self, key):
        """Delete this transcript only; never touch vault files or runtime memory."""
        with self.db:
            self.get(key)
            self.db.execute('DELETE FROM conversations WHERE id=?', (key,))
            self.db.execute("DELETE FROM preferences WHERE key='active' AND value=?", (key,))
