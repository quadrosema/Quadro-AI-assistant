from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from tools import obsidian_tools as notes


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / 'Jarvis'
    root.mkdir()
    monkeypatch.setattr(notes, 'JARVIS_ROOT', root)
    monkeypatch.setattr(notes, 'VAULT_ROOT', tmp_path)
    monkeypatch.setattr(notes, '_invalidate_profile_cache', lambda: None)
    return root


def invoke(tool, text):
    return tool.invoke({'title': 'Sample', 'content': text, 'category_hint': 'session'})


def test_tool_write_append_and_recovery(vault):
    first = invoke(notes.write_note, 'مرحبا\n[[Reference]]')
    assert first['status'] == 'success' and first['backup'] is None
    target = vault / 'Sessions' / 'Sample.md'
    original = target.read_bytes()
    second = invoke(notes.write_note, 'Replacement')
    assert second['status'] == 'success'
    assert (vault / second['backup']).read_bytes() == original
    third = invoke(notes.append_note, '\nMore')
    assert third['status'] == 'success'
    assert target.read_text(encoding='utf-8') == 'Replacement\nMore'
    assert (vault / third['backup']).read_bytes() == b'Replacement'
    assert second['backup'] != third['backup']
    assert all('.history' not in str(p) for p in notes._update_vault_index())


@pytest.mark.parametrize('operation', ['write', 'append'])
def test_replace_failure_preserves_original(vault, monkeypatch, operation):
    invoke(notes.write_note, 'Original')
    def fail(*args):
        raise PermissionError('injected replacement failure')
    monkeypatch.setattr(notes.os, 'replace', fail)
    tool = notes.write_note if operation == 'write' else notes.append_note
    assert invoke(tool, 'New')['status'] == 'error'
    assert (vault / 'Sessions' / 'Sample.md').read_bytes() == b'Original'
    assert not list(vault.rglob('*.tmp'))
    assert next((vault / '.history').rglob('*.bak')).read_bytes() == b'Original'


def test_backup_failure_aborts_write(vault, monkeypatch):
    invoke(notes.write_note, 'Original')
    original_open = Path.open
    def fail_backup(self, *args, **kwargs):
        if self.suffix == '.bak':
            raise PermissionError('injected backup failure')
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', fail_backup)
    assert invoke(notes.write_note, 'New')['status'] == 'error'
    assert (vault / 'Sessions' / 'Sample.md').read_bytes() == b'Original'


@pytest.mark.parametrize('relative', ['Skills/test.md', '.history/test.md', '../outside.md'])
def test_write_gate_preserved(vault, relative):
    with pytest.raises(PermissionError):
        notes._safe_note_update(vault / relative, 'blocked')
    assert not (vault / relative).exists()


def test_concurrent_appends_do_not_lose_content(vault):
    target = vault / 'Sessions' / 'parallel.md'
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: notes._safe_note_update(target, f'{i}\n', append=True), range(12)))
    assert sorted(map(int, target.read_text().splitlines())) == list(range(12))
    assert len(list((vault / '.history').rglob('*.bak'))) == 11


def test_external_change_detected(vault, monkeypatch):
    invoke(notes.write_note, 'Original')
    target = vault / 'Sessions' / 'Sample.md'
    real_temp = notes.tempfile.NamedTemporaryFile
    def external_edit(*args, **kwargs):
        result = real_temp(*args, **kwargs)
        target.write_bytes(b'External edit')
        return result
    monkeypatch.setattr(notes.tempfile, 'NamedTemporaryFile', external_edit)
    assert invoke(notes.write_note, 'Overwrite')['status'] == 'error'
    assert target.read_bytes() == b'External edit'
    assert not list(vault.rglob('*.tmp'))


def test_daily_prefix_only_on_creation(vault):
    target = vault / 'Daily' / 'sample.md'
    notes._safe_note_update(target, 'First\n', append=True, initial_prefix='# Day\n')
    backup = notes._safe_note_update(target, 'Second\n', append=True, initial_prefix='# Day\n')
    assert target.read_text() == '# Day\nFirst\nSecond\n'
    assert (vault / backup).read_bytes() == b'# Day\nFirst\n'
