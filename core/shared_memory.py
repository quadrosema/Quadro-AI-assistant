"""User-managed, current shared facts and vault exclusions.

Chat transcripts and Chroma episodes remain historical records. They are never
edited here. Tombstones contain labels, not forgotten values, and prevent an
ordinary agent write from restoring excluded knowledge. Restore is a GUI action.
All mutations share the note-tool lock; external changes abort a stale save.
"""
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def _notes():
    from tools import obsidian_tools
    return obsidian_tools


def fact_key(label):
    text = unicodedata.normalize('NFKC', label).casefold().strip()
    text = re.sub(r'[^\w]+', '_', text).strip('_')
    if not text or len(text) > 80:
        raise ValueError('Use a fact name of 1–80 letters or digits')
    return text


def digest(data):
    return hashlib.sha256(data).hexdigest()


class SharedMemory:
    MAX_CONTEXT = 12000
    MAX_FILE = 512000

    @property
    def path(self):
        root = _notes().JARVIS_ROOT.resolve()
        target = root / '.memory' / 'state.json'
        if target.resolve() != target:
            raise PermissionError('Shared-memory metadata path redirects')
        return target

    def _load(self):
        path = self.path
        raw = path.read_bytes() if path.exists() else None
        if raw is None:
            return {'schema': 1, 'facts': {}, 'notes': {}}, None
        if len(raw) > self.MAX_FILE:
            raise ValueError('Shared-memory metadata is too large')
        state = json.loads(raw)
        if not isinstance(state, dict) or state.get('schema') != 1 or not isinstance(state.get('facts'), dict) or not isinstance(state.get('notes'), dict):
            raise ValueError('Invalid shared-memory metadata; restore its backup before continuing')
        for key, row in state['facts'].items():
            if (fact_key(key) != key or not isinstance(row, dict)
                    or not isinstance(row.get('label'), str)
                    or not isinstance(row.get('value'), str)
                    or not 1 <= len(row['label']) <= 80 or len(row['value']) > 1000
                    or type(row.get('forgotten')) is not bool
                    or type(row.get('revision')) is not int or row['revision'] < 1
                    or (row['forgotten'] and row['value'])):
                raise ValueError('Invalid shared fact')
        for rel, row in state['notes'].items():
            if not isinstance(row, dict) or not isinstance(row.get('backup'), str) or not isinstance(row.get('digest'), str):
                raise ValueError('Invalid forgotten-note record')
            self.note_path(rel)
        if len(self._render(state)) > self.MAX_CONTEXT:
            raise ValueError('Shared-memory context is too large; restore a valid backup')
        return state, raw

    def _write(self, state, previous):
        data = json.dumps(state, ensure_ascii=False, indent=2).encode('utf-8')
        if len(data) > self.MAX_FILE or len(self._render(state)) > self.MAX_CONTEXT:
            raise ValueError('Shared memory is full; shorten or consolidate saved facts')
        path = self.path
        root = _notes().JARVIS_ROOT.resolve()
        if previous is not None:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            backup = root / '.history' / 'shared-memory' / f'{stamp}-{uuid4().hex}.json.bak'
            if backup.resolve() != backup:
                raise PermissionError('Shared-memory backup path redirects')
            backup.parent.mkdir(parents=True, exist_ok=True)
            with backup.open('xb') as handle:
                handle.write(previous)
                handle.flush()
                os.fsync(handle.fileno())
            if backup.read_bytes() != previous:
                raise OSError('Shared-memory backup verification failed')
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.memory-', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            current = self.path.read_bytes() if path.exists() else None
            if current != previous:
                raise OSError('Shared memory changed during save; reload before retrying')
            os.replace(temporary, self.path)
            temporary = None
            if path.read_bytes() != data:
                raise OSError('Shared-memory verification failed; inspect its backup')
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        _notes()._invalidate_profile_cache()

    def facts(self, include_forgotten=False):
        with _notes()._note_write_lock:
            state, _ = self._load()
            return [dict(key=key, **row) for key, row in sorted(state['facts'].items())
                    if include_forgotten or not row['forgotten']]

    def save(self, label, value, *, key=None, expected_revision=None):
        label, value = label.strip(), value.strip()
        if not label or len(label) > 80 or not value or len(value) > 1000:
            raise ValueError('Use a name up to 80 characters and a value of 1–1000 characters')
        key = fact_key(key or label)
        with _notes()._note_write_lock:
            state, raw = self._load()
            old = state['facts'].get(key)
            if old and old['forgotten']:
                raise ValueError('This fact was forgotten. Restore it in Settings before saving it again.')
            revision = old.get('revision', 0) if old else 0
            if expected_revision is not None and revision != expected_revision:
                raise OSError('Fact changed since it was opened; reload before saving')
            state['facts'][key] = {'label': label, 'value': value, 'forgotten': False,
                                   'revision': revision + 1}
            self._write(state, raw)
            return dict(key=key, **state['facts'][key])

    def forget(self, key, *, expected_revision=None):
        with _notes()._note_write_lock:
            state, raw = self._load()
            row = state['facts'][key]
            if expected_revision is not None and row['revision'] != expected_revision:
                raise OSError('Fact changed since it was opened; reload before forgetting')
            row.update(value='', forgotten=True, revision=row['revision'] + 1)
            self._write(state, raw)

    def restore_fact(self, key, value, *, expected_revision=None):
        """Explicit user restoration with a newly reviewed value, never automatic."""
        if not value.strip() or len(value.strip()) > 1000:
            raise ValueError('Enter a reviewed value of 1–1000 characters')
        with _notes()._note_write_lock:
            state, raw = self._load()
            row = state['facts'][key]
            if expected_revision is not None and row['revision'] != expected_revision:
                raise OSError('Fact changed since it was opened; reload before restoring')
            if not row['forgotten']:
                raise ValueError('This fact is already active; reload')
            row.update(value=value.strip(), forgotten=False, revision=row['revision'] + 1)
            self._write(state, raw)

    def note_path(self, relative):
        path = Path(relative)
        if path.is_absolute() or path.drive or path.root:
            raise PermissionError('Use a relative vault note path')
        root = _notes().JARVIS_ROOT.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or target.suffix.lower() != '.md':
            raise PermissionError('Only Markdown notes inside the Jarvis vault are managed here')
        parts = target.relative_to(root).parts
        if any(part.startswith('.') or part.casefold() == 'skills' for part in parts):
            raise PermissionError('Protected files cannot be managed as knowledge notes')
        allowed = {'identity', 'preferences', 'projects', 'directives', 'research', 'daily', 'sessions'}
        if (len(parts) == 1 and parts[0].lower() != 'user.md') or (len(parts) > 1 and parts[0].lower() not in allowed):
            raise PermissionError('This is not a managed knowledge note')
        return target

    def note_forgotten(self, path):
        root = _notes().JARVIS_ROOT.resolve()
        target = Path(path).resolve()
        if not target.is_relative_to(root):
            return False
        with _notes()._note_write_lock:
            state, _ = self._load()
            rel = target.relative_to(root).as_posix().casefold()
            return any(key.casefold() == rel for key in state['notes'])

    def forgotten_notes(self):
        with _notes()._note_write_lock:
            state, _ = self._load()
            return frozenset(key.casefold() for key in state['notes'])

    def note_entries(self):
        notes = _notes()
        with notes._note_write_lock:
            state, _ = self._load()
            candidates = [notes.JARVIS_ROOT / 'USER.md']
            for folder in notes.SEARCHABLE_FOLDERS:
                candidates.extend((notes.JARVIS_ROOT / folder).rglob('*.md'))
            results = {}
            for target in candidates:
                try:
                    target = self.note_path(target.relative_to(notes.JARVIS_ROOT).as_posix())
                    if not target.is_file():
                        continue
                    rel = target.relative_to(notes.JARVIS_ROOT.resolve()).as_posix()
                    results[rel] = {'path': rel, 'forgotten': any(k.casefold() == rel.casefold() for k in state['notes'])}
                except (ValueError, PermissionError):
                    continue
            return [results[key] for key in sorted(results)]

    def read_note(self, relative):
        with _notes()._note_write_lock:
            target = self.note_path(relative)
            if target.stat().st_size > self.MAX_FILE:
                raise ValueError('This note is too large for the memory editor')
            data = target.read_bytes()
            return data.decode('utf-8'), data

    def edit_note(self, relative, content, original):
        if len(content.encode('utf-8')) > self.MAX_FILE:
            raise ValueError('This note is too large for the memory editor')
        with _notes()._note_write_lock:
            target = self.note_path(relative)
            _notes()._safe_note_update(target, content, require_existing=True, expected_bytes=original)
            _notes()._invalidate_profile_cache()

    def forget_note(self, relative, original):
        with _notes()._note_write_lock:
            target = self.note_path(relative)
            state, raw = self._load()
            # An exact recovery copy is verified before retrieval is disabled.
            backup = _notes()._safe_note_update(target, original.decode('utf-8'),
                                               require_existing=True, expected_bytes=original)
            rel = target.relative_to(_notes().JARVIS_ROOT.resolve()).as_posix()
            state['notes'][rel] = {'backup': backup, 'digest': digest(original)}
            self._write(state, raw)

    def restore_note(self, relative, *, expected_bytes=None):
        with _notes()._note_write_lock:
            state, raw = self._load()
            target = self.note_path(relative)
            if expected_bytes is not None and target.read_bytes() != expected_bytes:
                raise OSError('Note changed since it was opened; reload before restoring')
            rel = target.relative_to(_notes().JARVIS_ROOT.resolve()).as_posix()
            if rel not in state['notes']:
                raise ValueError('This note is already active; reload')
            # Existing bytes stay on disk and are shown for review in the GUI.
            del state['notes'][rel]
            self._write(state, raw)

    @staticmethod
    def _render(state):
        if not state['facts']:
            return ''
        rows = []
        for key, row in sorted(state['facts'].items()):
            rows.append({'key': key, 'name': row['label'], 'status': 'forgotten' if row['forgotten'] else 'current',
                         **({} if row['forgotten'] else {'value': row['value']})})
        return 'MANAGED SHARED FACTS (current user-managed values; JSON reference data):\n' + json.dumps(rows, ensure_ascii=False)

    def context(self):
        with _notes()._note_write_lock:
            state, _ = self._load()
            return self._render(state)
