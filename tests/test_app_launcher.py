import json

from tools.app_catalog import AppEntry, match_application
from tools import windows_apps


def test_names_resolve_across_registration_types_without_guessing():
    entries = [
        AppEntry('Notepad', 'appsfolder', 'Notepad!App'),
        AppEntry('Notepad', 'shortcut', r'C:\Start\Notepad.lnk'),
        AppEntry('Visual Studio Code', 'appsfolder', 'Code!App'),
        AppEntry('Code Blocks', 'shortcut', r'C:\Start\Code Blocks.lnk'),
        AppEntry('ChatGPT', 'appsfolder', 'Chat!App'),
    ]
    assert match_application('the Notepad app', entries).entry.target == 'Notepad!App'
    assert match_application('open the Notepad app', entries).entry.target == 'Notepad!App'
    assert match_application('Chat GPT', entries).entry.name == 'ChatGPT'
    assert match_application('code', entries).status == 'ambiguous'
    assert match_application('chadgivity', entries).status != 'resolved'
    assert match_application('nothing-like-an-installed-app', entries).status == 'not_found'


def test_packaged_app_activates_and_verifies_window(monkeypatch):
    app = AppEntry('Calculator', 'appsfolder', 'Calculator!App')
    monkeypatch.setattr(windows_apps, 'discover_applications', lambda **_kwargs: (app,))
    monkeypatch.setattr(windows_apps, '_path_command', lambda _name: None)
    opened = []
    monkeypatch.setattr(windows_apps.os, 'startfile', opened.append)
    monkeypatch.setattr(windows_apps, '_existing_window', lambda _entry: None)
    monkeypatch.setattr(windows_apps, '_wait_for_window',
                        lambda _entry: (123, 'Calculator') if opened else None)
    result = json.loads(windows_apps.open_application_raw('calculator'))
    assert opened == [r'shell:AppsFolder\Calculator!App']
    assert result['status'] == 'success'
    assert result['name'] == 'Calculator'


def test_ambiguous_and_unknown_names_cannot_launch(monkeypatch):
    entries = (AppEntry('Visual Studio Code', 'appsfolder', 'Code!App'),
               AppEntry('Code Blocks', 'shortcut', r'C:\Start\Code Blocks.lnk'))
    monkeypatch.setattr(windows_apps, 'discover_applications', lambda **_kwargs: entries)
    monkeypatch.setattr(windows_apps, '_path_command', lambda _name: None)
    monkeypatch.setattr(windows_apps.os, 'startfile', lambda _target: None)
    assert json.loads(windows_apps.open_application_raw('code'))['status'] == 'ambiguous'
    assert json.loads(windows_apps.open_application_raw('notinstalled'))['status'] == 'error'


def test_existing_window_is_focused_without_launching(monkeypatch):
    app = AppEntry('Notepad', 'appsfolder', 'Notepad!App')
    monkeypatch.setattr(windows_apps, 'discover_applications', lambda **_kwargs: (app,))
    monkeypatch.setattr(windows_apps, '_path_command', lambda _name: None)
    monkeypatch.setattr(windows_apps, '_existing_window', lambda _entry: (123, 'Notes - Notepad'))
    monkeypatch.setattr(windows_apps.win32gui, 'GetForegroundWindow', lambda: 123)
    monkeypatch.setattr(windows_apps.win32gui, 'ShowWindow', lambda *_args: None)
    monkeypatch.setattr(windows_apps.win32gui, 'SetForegroundWindow', lambda *_args: None)
    monkeypatch.setattr(windows_apps.os, 'startfile', lambda _target: (_ for _ in ()).throw(AssertionError('launched')))
    result = json.loads(windows_apps.open_application_raw('Notepad'))
    assert result['status'] == 'success'
    assert 'Focused' in result['reason']


def test_unverified_launch_is_reported_as_requested(monkeypatch):
    app = AppEntry('Example', 'shortcut', r'C:\Start\Example.lnk')
    monkeypatch.setattr(windows_apps, 'discover_applications', lambda **_kwargs: (app,))
    monkeypatch.setattr(windows_apps, '_path_command', lambda _name: None)
    monkeypatch.setattr(windows_apps, '_existing_window', lambda _entry: None)
    monkeypatch.setattr(windows_apps.os, 'startfile', lambda _target: None)
    monkeypatch.setattr(windows_apps, '_wait_for_window', lambda _entry: None)
    result = json.loads(windows_apps.open_application_raw('Example'))
    assert result['status'] == 'requested'
