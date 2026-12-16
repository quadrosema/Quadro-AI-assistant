import asyncio
import json
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from PySide6.QtWidgets import QApplication, QMessageBox
from tools import obsidian_tools as notes
from core.shared_memory import SharedMemory, fact_key
from core.nodes import context_node, supervisor_node, memory_agent
from interfaces.memory_settings import MemoryDialog


@pytest.fixture
def memory(tmp_path, monkeypatch):
    root = tmp_path / 'Jarvis'
    root.mkdir()
    monkeypatch.setattr(notes, 'JARVIS_ROOT', root)
    monkeypatch.setattr(notes, 'VAULT_ROOT', tmp_path)
    notes._VAULT_CACHE.clear()
    return SharedMemory()


def test_fact_update_forget_restart_restore_and_backup(memory):
    row = memory.save('Test plant', 'Copper Fern', expected_revision=0)
    assert row['key'] == 'test_plant'
    updated = SharedMemory().save('Test plant', 'Silver Moss', key=row['key'], expected_revision=1)
    assert updated['revision'] == 2
    assert 'Copper Fern' not in SharedMemory().context()
    assert 'Silver Moss' in SharedMemory().context()
    memory.forget(row['key'], expected_revision=2)
    assert memory.facts() == []
    assert 'Silver Moss' not in memory.context()
    assert 'forgotten' in SharedMemory().context()
    with pytest.raises(ValueError, match='forgotten'):
        memory.save('Test plant', 'Copper Fern')
    memory.restore_fact(row['key'], 'Gold Reed')
    assert SharedMemory().facts()[0]['value'] == 'Gold Reed'
    backups = list((notes.JARVIS_ROOT / '.history').rglob('*.bak'))
    assert any(b'Copper Fern' in p.read_bytes() for p in backups)
    assert any(b'Silver Moss' in p.read_bytes() for p in backups)
    assert notes.search_vault.invoke({'query': 'Silver Moss'}) == []
    assert notes.read_note.invoke({'relative_path': backups[0].relative_to(notes.JARVIS_ROOT).as_posix()}).startswith('[read_note error]')


def test_tool_contract_reuses_key_and_rejects_stale_revision(memory):
    first = notes.save_shared_fact.invoke(dict(key='test_language', label='Preferred language', value='Arabic', expected_revision=0))
    assert first['status'] == 'success'
    listed = notes.inspect_shared_facts.invoke({})
    assert listed[0]['key'] == 'test_language'
    assert notes.save_shared_fact.invoke(dict(key='test_language', label='Preferred language', value='French', expected_revision=0))['status'] == 'error'
    assert notes.forget_shared_fact.invoke(dict(key='test_language', expected_revision=1))['status'] == 'success'
    assert notes.inspect_shared_facts.invoke({})[0]['value'] == ''


def test_concurrent_updates_preserve_all_facts(memory):
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: memory.save(f'Fact {i}', str(i), expected_revision=0), range(15)))
    assert len(SharedMemory().facts()) == 15
    assert not list(memory.path.parent.glob('*.tmp'))


def test_metadata_replace_failure_preserves_current_and_backup(memory, monkeypatch):
    memory.save('Plant', 'Copper Fern')
    raw = memory.path.read_bytes()
    def fail(*args):
        raise PermissionError('injected failure')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(PermissionError):
        memory.save('Plant', 'Gold Reed', expected_revision=1)
    assert memory.path.read_bytes() == raw
    assert next((notes.JARVIS_ROOT / '.history').rglob('*.bak')).read_bytes() == raw
    assert not list(memory.path.parent.glob('*.tmp'))


def test_backup_failure_aborts_forget(memory, monkeypatch):
    memory.save('Plant', 'Copper Fern')
    raw = memory.path.read_bytes()
    original_open = Path.open
    def fail(self, *args, **kwargs):
        if self.suffix == '.bak':
            raise PermissionError('injected backup failure')
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', fail)
    with pytest.raises(PermissionError):
        memory.forget('plant')
    assert memory.path.read_bytes() == raw


def test_invalid_metadata_fails_closed(memory):
    memory.path.parent.mkdir()
    memory.path.write_text('{broken', encoding='utf-8')
    with pytest.raises(ValueError):
        memory.context()
    result = notes.write_note.invoke(dict(title='New', content='No', category_hint='session'))
    assert result['status'] == 'error'
    assert not (notes.JARVIS_ROOT / 'Sessions' / 'New.md').exists()


def test_note_edit_then_forget_blocks_all_agent_paths_and_late_writes(memory):
    result = notes.write_note.invoke(dict(title='Plant', content='Copper Fern\n[[Reference]]', category_hint='identity'))
    path = result['path']
    text, original = memory.read_note(path)
    memory.edit_note(path, 'Silver Moss\n[[Reference]]', original)
    assert notes.search_vault.invoke({'query': 'Silver Moss'})
    text, original = memory.read_note(path)
    memory.forget_note(path, original)
    assert SharedMemory().note_entries()[0]['forgotten']
    assert notes.search_vault.invoke({'query': 'Silver Moss'}) == []
    assert notes.read_note.invoke({'relative_path': path}).startswith('[read_note error]')
    assert notes.follow_links.invoke({'relative_path': 'Jarvis/' + path}) == []
    assert notes.write_note.invoke(dict(title='Plant', content='Stale archive', category_hint='identity'))['status'] == 'error'
    assert notes.append_note.invoke(dict(title='Plant', content='Stale append', relative_path=path))['status'] == 'error'
    assert memory.read_note(path)[0] == text  # Recovery view still available to user.
    SharedMemory().restore_note(path)
    assert notes.read_note.invoke({'relative_path': path}) == text
    assert notes.search_vault.invoke({'query': 'Silver Moss'})


def test_stale_note_editor_does_not_overwrite_external_edit(memory):
    notes.write_note.invoke(dict(title='Example', content='Original', category_hint='session'))
    path = 'Sessions/Example.md'
    _, original = memory.read_note(path)
    memory.note_path(path).write_text('External', encoding='utf-8')
    with pytest.raises(OSError, match='changed'):
        memory.edit_note(path, 'Stale', original)
    with pytest.raises(OSError, match='changed'):
        memory.forget_note(path, original)
    assert notes.read_note.invoke({'relative_path': path}) == 'External'


def test_restore_rejects_changed_reviewed_data(memory):
    memory.save('Plant', 'Copper Fern')
    memory.forget('plant')
    revision = memory.facts(True)[0]['revision']
    memory.restore_fact('plant', 'Gold Reed', expected_revision=revision)
    memory.forget('plant')
    with pytest.raises(OSError, match='changed'):
        memory.restore_fact('plant', 'Stale', expected_revision=revision)
    notes.write_note.invoke(dict(title='Example', content='Original', category_hint='session'))
    _, original = memory.read_note('Sessions/Example.md')
    memory.forget_note('Sessions/Example.md', original)
    memory.note_path('Sessions/Example.md').write_text('External', encoding='utf-8')
    with pytest.raises(OSError, match='changed'):
        memory.restore_note('Sessions/Example.md', expected_bytes=original)
    assert memory.note_forgotten(memory.note_path('Sessions/Example.md'))


@pytest.mark.parametrize('path', ['Skills/example.md', '.history/example.md', '.memory/example.md',
    '../outside.md', 'Identity/.history/example.md'])
def test_management_preserves_scope(memory, path):
    with pytest.raises(PermissionError):
        memory.note_path(path)


def test_profiles_use_same_sources_observe_external_changes_and_forget(memory):
    root = notes.JARVIS_ROOT
    (root / 'USER.md').write_text('Focus: Orchard', encoding='utf-8')
    (root / 'Identity').mkdir()
    (root / 'Identity' / 'Profile.md').write_text('Language: Arabic', encoding='utf-8')
    assert 'Orchard' in context_node.load_user_profile()
    assert 'Arabic' in context_node.load_user_profile()
    (root / 'USER.md').write_text('Focus: Garden', encoding='utf-8')
    assert 'Garden' in context_node.load_user_profile()
    _, raw = memory.read_note('USER.md')
    memory.forget_note('USER.md', raw)
    assert 'Garden' not in context_node.load_user_profile()
    assert 'Arabic' in context_node.load_user_profile()


def test_managed_context_bypasses_obsolete_deterministic_profile(memory, monkeypatch):
    memory.save('Current focus', 'Cobalt Garden')
    class Driver:
        seen = None
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            self.seen = messages[-1].content
            return AIMessage(content='{"next":"FINISH","synthesis":"Cobalt Garden, sir."}')
    driver = Driver()
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    result = asyncio.run(supervisor_node.run_supervisor(dict(goal='What is my current focus?',
        user_profile='Focus: Retired Orchard', shared_memory=memory.context(), completed_subtasks=[])))
    assert result['messages'][0].content == 'Cobalt Garden, sir.'
    assert 'current_focus' in driver.seen


def test_actual_fetch_context_observes_shared_updates_between_turns(memory, monkeypatch):
    sys = dict(active_window='Test', vram_ok=True, gpu_util_percent=0, vram_used_gb=1,
        vram_total_gb=16, net_upload_mb=0, net_download_mb=0, cpu_percent=0, ram_percent=20)
    monkeypatch.setattr(context_node, 'get_system_context', lambda: sys)
    monkeypatch.setattr(context_node, 'get_pending_alerts', lambda: [])
    monkeypatch.setattr(context_node, 'fetch_relevant', lambda *a: [])
    state = dict(messages=[HumanMessage(content='What is my test plant?')], session_id='chat_test')
    memory.save('Test plant', 'Copper Fern')
    first = asyncio.run(context_node.fetch_context(state))
    assert 'Copper Fern' in first['shared_memory']
    memory.save('Test plant', 'Silver Moss', expected_revision=1)
    second = asyncio.run(context_node.fetch_context({**state, **first}))
    assert 'Silver Moss' in second['shared_memory'] and 'Copper Fern' not in second['shared_memory']
    memory.forget('test_plant')
    third = asyncio.run(context_node.fetch_context({**state, **second}))
    assert 'forgotten' in third['shared_memory'] and 'Silver Moss' not in third['shared_memory']


def test_two_conflicting_legacy_profiles_do_not_take_deterministic_shortcut(memory, monkeypatch):
    (notes.JARVIS_ROOT / 'USER.md').write_text('Focus: Old Orchard', encoding='utf-8')
    (notes.JARVIS_ROOT / 'Identity').mkdir()
    (notes.JARVIS_ROOT / 'Identity' / 'Profile.md').write_text('Focus: New Garden', encoding='utf-8')
    class Driver:
        seen = None
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages):
            self.seen = messages[-1].content
            return AIMessage(content='{"next":"FINISH","synthesis":"Which focus is current, sir?"}')
    driver = Driver()
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    result = asyncio.run(supervisor_node.run_supervisor(dict(goal='What is my current focus?',
        user_profile=context_node.load_user_profile(), completed_subtasks=[])))
    assert result['messages'][0].content == 'Which focus is current, sir?'
    assert 'Old Orchard' in driver.seen and 'New Garden' in driver.seen


def test_dialog_vault_editor_preserves_unsaved_changes_on_stale_save(memory, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **kw: None)
    notes.write_note.invoke(dict(title='Example', content='Original', category_hint='session'))
    dialog = MemoryDialog(memory=memory)
    dialog.mode.setCurrentIndex(1)
    dialog.items.setCurrentRow(0)
    dialog.value.setPlainText('Reviewed correction')
    (notes.JARVIS_ROOT / 'Sessions' / 'Example.md').write_text('External change', encoding='utf-8')
    dialog.save_current()
    assert dialog.value.toPlainText() == 'Reviewed correction'
    assert 'Not saved' in dialog.notice.text()
    assert dialog.dirty
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Cancel)
    dialog.mode.setCurrentIndex(0)
    assert dialog.mode.currentIndex() == 1 and dialog.current['path'] == 'Sessions/Example.md'
    dialog.dirty = False
    dialog.reject()


def test_actual_memory_subgraph_saves_and_verifies_without_note_duplicate(memory, monkeypatch):
    responses = iter([
        AIMessage(content='', tool_calls=[dict(name='inspect_shared_facts', args={}, id='inspect')]),
        AIMessage(content='', tool_calls=[dict(name='save_shared_fact', args=dict(key='test_plant', label='Test plant', value='Copper Fern', expected_revision=0), id='save')]),
        AIMessage(content='', tool_calls=[dict(name='inspect_shared_facts', args={}, id='verify')]),
        AIMessage(content='The test plant is saved as Copper Fern.')])
    class Driver:
        def bind_tools(self, tools): return self
        async def ainvoke(self, messages): return next(responses)
    monkeypatch.setattr(memory_agent, 'get_driver', Driver)
    result = asyncio.run(memory_agent.run_memory_agent(dict(goal='Remember permanently: my test plant is Copper Fern.')))
    assert not result['completed_subtasks'][0].get('error')
    assert memory.facts()[0]['value'] == 'Copper Fern'
    assert not list(notes.JARVIS_ROOT.rglob('*.md'))


def test_failed_memory_tool_surfaces_structured_failure(memory, monkeypatch):
    memory.save('Plant', 'Copper Fern')
    memory.forget('plant')
    class Driver:
        def bind_tools(self, tools): return self
        async def ainvoke(self, messages):
            return AIMessage(content='', tool_calls=[dict(name='save_shared_fact', args=dict(key='plant', label='Plant', value='Silver Moss', expected_revision=2), id='save')])
    monkeypatch.setattr(memory_agent, 'get_driver', Driver)
    result = asyncio.run(memory_agent.run_memory_agent(dict(goal='Remember Plant as Silver Moss')))
    assert 'forgotten' in result['completed_subtasks'][0]['error']
    assert memory.facts() == []


def test_dialog_user_add_edit_forget_restart_and_restore(memory, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **kw: None)
    dialog = MemoryDialog(memory=memory)
    dialog.add_fact()
    dialog.name.setText('Test plant')
    dialog.value.setPlainText('Copper Fern')
    dialog.save_current()
    assert memory.facts()[0]['value'] == 'Copper Fern'
    dialog.items.setCurrentRow(0)
    dialog.value.setPlainText('Silver Moss')
    dialog.save_current()
    assert memory.facts()[0]['value'] == 'Silver Moss'
    dialog.items.setCurrentRow(0)
    dialog.forget_current()
    assert memory.facts() == []
    dialog.accept()
    reopened = MemoryDialog(memory=SharedMemory())
    reopened.mode.setCurrentIndex(2)
    reopened.items.setCurrentRow(0)
    assert reopened.value.toPlainText() == ''
    reopened.value.setPlainText('Gold Reed')
    reopened.restore_current()
    assert memory.facts()[0]['value'] == 'Gold Reed'
    reopened.accept()


@pytest.mark.parametrize('label', ['اللغة المفضلة', 'Langue préférée', 'Idioma preferido'])
def test_multilingual_fact_keys(memory, label):
    row = memory.save(label, 'العربية / Español / Français')
    assert row['key'] == fact_key(label)
    assert SharedMemory().facts()[0]['value'] == 'العربية / Español / Français'
