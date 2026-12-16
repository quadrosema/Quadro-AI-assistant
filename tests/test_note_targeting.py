import pytest
from tools import obsidian_tools as notes


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / 'Jarvis'
    (root / 'Sessions').mkdir(parents=True)
    monkeypatch.setattr(notes, 'JARVIS_ROOT', root)
    monkeypatch.setattr(notes, '_invalidate_profile_cache', lambda: None)
    return root


@pytest.mark.parametrize('tool,expected', [(notes.write_note, 'UPDATED VERSION'), (notes.append_note, 'ORIGINAL VERSIONUPDATED VERSION')])
def test_exact_path_updates_original_despite_routing(vault, tool, expected):
    original = vault / 'Sessions' / 'Note Protection Test.md'
    original.write_text('ORIGINAL VERSION', encoding='utf-8')
    result = tool.invoke(dict(title='Different title', content='UPDATED VERSION', category_hint='research_ai',
                              relative_path='Sessions/Note Protection Test.md'))
    assert result['status'] == 'success'
    assert result['path'] == 'Sessions/Note Protection Test.md'
    assert original.read_text() == expected
    assert (vault / result['backup']).read_bytes() == b'ORIGINAL VERSION'
    assert list(vault.rglob('*.md')) == [original]


@pytest.mark.parametrize('path', ['Sessions/Missing.md', '../outside.md', 'Skills/test.md', '.history/test.md', 'Sessions/test.txt', ''])
def test_invalid_update_creates_nothing(vault, path):
    result = notes.write_note.invoke(dict(title='Sample', content='data', relative_path=path))
    assert result['status'] == 'error'
    assert not list(vault.rglob('*.*'))


@pytest.mark.parametrize('title', ['Sessions/Note Protection Test', 'Sessions\\Note Protection Test'])
def test_path_in_title_rejected_instead_of_renamed(vault, title):
    result = notes.write_note.invoke(dict(title=title, content='UPDATED VERSION', category_hint='session'))
    assert result['status'] == 'error'
    assert 'relative_path' in result['reason']
    assert not list(vault.rglob('*.md'))


def test_title_extension_not_doubled(vault):
    result = notes.write_note.invoke(dict(title='Example.md', content='data', category_hint='session'))
    assert result['status'] == 'success'
    assert result['path'] == 'Sessions/Example.md'
