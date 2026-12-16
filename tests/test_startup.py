import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog

from startup_registration import StartupRegistration
from core.conversation_store import ConversationStore
from interfaces.live_chat import LiveChatWindow


class Registry:
    HKEY_CURRENT_USER = 1
    KEY_READ = 2
    KEY_SET_VALUE = 4
    REG_SZ = 1

    def __init__(self):
        self.values = {}
        self.writes = []

    def OpenKey(self, hive, path, reserved, access):
        assert hive == self.HKEY_CURRENT_USER
        assert path == r'Software\Microsoft\Windows\CurrentVersion\Run'
        return self

    def CreateKeyEx(self, hive, path, reserved, access):
        return self.OpenKey(hive, path, reserved, access)

    def __enter__(self): return self
    def __exit__(self, *args): pass

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        self.values[name] = value
        self.writes.append(('set', name, value))

    def DeleteValue(self, key, name):
        del self.values[name]
        self.writes.append(('delete', name))


def test_default_registration_root_is_current_project():
    startup = StartupRegistration(registry=Registry())
    assert startup.root == Path(__file__).resolve().parents[1]
    assert (startup.root / 'gui_startup.py').is_file()
    assert str(startup.root / 'venv311' / 'Scripts' / 'pythonw.exe') in startup.command


def test_installed_pythonw_is_present():
    env = Path(__file__).resolve().parents[1] / 'venv311'
    if not env.exists():
        pytest.skip('Installation check requires a project-local venv311')
    assert (env / 'Scripts' / 'pythonw.exe').is_file()


def test_startup_is_opt_in_and_uses_project_pythonw(tmp_path):
    root = tmp_path / 'Jarvis Project'
    scripts = root / 'venv311' / 'Scripts'
    scripts.mkdir(parents=True)
    (scripts / 'pythonw.exe').touch()
    (root / 'gui_startup.py').touch()
    reg = Registry()
    startup = StartupRegistration(root, registry=reg)
    assert startup.status() == 'disabled'
    assert not reg.writes
    startup.set_enabled(True)
    assert startup.status() == 'enabled'
    assert str(scripts / 'pythonw.exe') in reg.values['Jarvis']
    assert str(root / 'gui_startup.py') in reg.values['Jarvis']
    assert reg.values['Jarvis'].endswith('--hidden')
    assert reg.values['Jarvis'].startswith('"')  # Spaces require quoting.
    startup.set_enabled(True)
    assert len(reg.writes) == 1
    startup.set_enabled(False)
    assert startup.status() == 'disabled'
    assert len(reg.writes) == 2


def test_startup_preserves_another_installation_and_missing_files(tmp_path):
    reg = Registry()
    startup = StartupRegistration(tmp_path, registry=reg)
    with pytest.raises(FileNotFoundError):
        startup.set_enabled(True)
    assert not reg.writes
    reg.values['Jarvis'] = 'some-other-jarvis.exe'
    assert startup.status() == 'another-installation'
    with pytest.raises(ValueError):
        startup.set_enabled(True)
    with pytest.raises(ValueError):
        startup.set_enabled(False)
    assert reg.values['Jarvis'] == 'some-other-jarvis.exe'


def test_settings_switch_stays_off_until_user_toggles(tmp_path, monkeypatch):
    import startup_registration
    app = QApplication.instance() or QApplication([])
    store = ConversationStore(tmp_path / 'settings.sqlite3')
    store.create()
    window = LiveChatWindow(store, SimpleNamespace(subscribe=lambda: asyncio.Queue()), asyncio.Event())
    calls = []
    class Setting:
        enabled = False
        def status(self): return 'enabled' if self.enabled else 'disabled'
        def set_enabled(self, value):
            calls.append(value)
            self.enabled = value
    monkeypatch.setattr(startup_registration, 'StartupRegistration', Setting)
    def interact(dialog):
        switch = dialog.findChild(QCheckBox, 'WindowsStartup')
        assert not switch.isChecked()
        assert calls == []
        switch.setChecked(True)
        switch.setChecked(False)
        return 0
    monkeypatch.setattr(QDialog, 'exec', interact)
    try:
        window.show_settings()
        assert calls == [True, False]
    finally:
        window.close()
        store.close()


def test_pythonw_launcher_sets_cwd_and_writable_stderr(tmp_path, monkeypatch):
    import gui_startup
    root = tmp_path / 'Jarvis Project'
    root.mkdir()
    monkeypatch.setattr(gui_startup, '__file__', str(root / 'gui_startup.py'))
    observed = {}
    def fake_gui():
        observed['cwd'] = Path.cwd()
        observed['args'] = sys.argv[:]
        observed['stream'] = sys.stderr
    monkeypatch.setitem(sys.modules, 'gui_live', SimpleNamespace(main=fake_gui))
    prior_out, prior_err, prior_args, prior_cwd = sys.stdout, sys.stderr, sys.argv[:], Path.cwd()
    try:
        gui_startup.main()
    finally:
        sys.stdout, sys.stderr, sys.argv = prior_out, prior_err, prior_args
        os.chdir(prior_cwd)
    assert observed['cwd'] == root
    assert observed['args'][-1] == '--hidden'
    assert observed['stream'].name == str(root / 'data' / 'startup.log')
    assert (root / 'data' / 'startup.log').is_file()
