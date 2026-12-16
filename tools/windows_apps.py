"""Discover and activate installed Windows applications by their registered name.

These functions run on Jarvis's existing STA COM worker thread. Never interpret
an LLM-supplied app name as a shell command or a filesystem path.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import winreg

import psutil
import win32com.client
import win32con
import win32gui
import win32process

from tools.app_catalog import AppEntry, match_application, normalize_name


_catalog = ()
_catalog_at = 0.0
_CATALOG_LIFETIME = 60.0
_APPS_FOLDER = 'shell:AppsFolder'


def _registered_apps():
    found = []
    try:
        shell = win32com.client.Dispatch('Shell.Application')
        folder = shell.NameSpace(_APPS_FOLDER)
        if folder is not None:
            for item in folder.Items():
                name, app_id = str(item.Name or '').strip(), str(item.Path or '').strip()
                if name and app_id:
                    found.append(AppEntry(name, 'appsfolder', app_id))
    except Exception as exc:
        print(f'[Apps] Windows AppsFolder lookup failed: {exc}')
    return found


def _shortcut_apps():
    found = []
    dirs = (
        os.path.expandvars(r'%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs'),
        os.path.expandvars(r'%APPDATA%\Microsoft\Windows\Start Menu\Programs'),
    )
    for directory in dirs:
        if not os.path.isdir(directory):
            continue
        for root, _, files in os.walk(directory):
            for filename in files:
                if filename.lower().endswith('.lnk'):
                    found.append(AppEntry(Path(filename).stem, 'shortcut', os.path.join(root, filename)))
    return found


def _app_path_apps():
    found = []
    key_name = r'Software\Microsoft\Windows\CurrentVersion\App Paths'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key_name, 0, winreg.KEY_READ | view) as parent:
                    count = winreg.QueryInfoKey(parent)[0]
                    for index in range(count):
                        name = winreg.EnumKey(parent, index)
                        if not name.lower().endswith('.exe'):
                            continue
                        try:
                            with winreg.OpenKey(parent, name) as child:
                                path = os.path.expandvars(winreg.QueryValueEx(child, '')[0])
                            if os.path.isfile(path):
                                found.append(AppEntry(name[:-4], 'app_path', path))
                        except (OSError, ValueError, TypeError):
                            continue
            except OSError:
                continue
    return found


def discover_applications(*, refresh=False):
    global _catalog, _catalog_at
    if not refresh and _catalog and time.monotonic() - _catalog_at < _CATALOG_LIFETIME:
        return _catalog
    _catalog = tuple(_registered_apps() + _shortcut_apps() + _app_path_apps())
    _catalog_at = time.monotonic()
    return _catalog


def _path_command(name):
    # Only a simple command name may be searched on PATH. Do not run an
    # arbitrary path, command line, URL, or shell fragment supplied by a model.
    name = name.strip()
    if not re.fullmatch(r'[\w .+-]+', name):
        return None
    target = shutil.which(name)
    if not target:
        return None
    return AppEntry(Path(name).stem, 'path', target)


def _existing_window(entry):
    key = normalize_name(entry.name)
    matches = []

    def inspect(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            process = Path(psutil.Process(pid).name()).stem
        except (OSError, psutil.Error):
            process = ''
        title_key = normalize_name(title)
        process_key = normalize_name(process)
        if process_key == key or (len(key) >= 5 and title_key.endswith(key)):
            matches.append((hwnd, title))

    win32gui.EnumWindows(inspect, None)
    return matches[0] if matches else None


def _result(status, *, name='', reason='', choices=()):
    value = {'status': status, 'action': 'open_application', 'reason': reason}
    if name:
        value['name'] = name
    if choices:
        value['choices'] = list(choices)
    return json.dumps(value)


def _wait_for_window(entry, seconds=4.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        current = _existing_window(entry)
        if current:
            return current
        time.sleep(0.2)
    return None


def open_application_raw(app_name):
    """Find, focus or request launch; distinguish verification from dispatch."""
    requested = str(app_name).strip()
    entries = list(discover_applications())
    path_entry = _path_command(requested)
    if path_entry:
        entries.append(path_entry)
    match = match_application(requested, entries)
    if match.status == 'not_found':
        # A newly installed app may not be in the cached catalog yet.
        match = match_application(requested, [*discover_applications(refresh=True), *([path_entry] if path_entry else [])])
    if match.status == 'ambiguous':
        names = [entry.name for entry in match.choices]
        return _result('ambiguous', reason=f"Which app did you mean by '{requested}'?", choices=names)
    if match.status != 'resolved':
        return _result('error', reason=f"I couldn't find an installed app named '{requested}'.")

    entry = match.entry
    try:
        current = _existing_window(entry)
        if current:
            hwnd, title = current
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
            if win32gui.GetForegroundWindow() == hwnd:
                return _result('success', name=entry.name, reason=f"Focused the existing '{title}' window.")
            return _result('requested', name=entry.name,
                           reason=f"Found '{entry.name}' running and requested focus, but Windows did not confirm focus.")

        if entry.source == 'appsfolder':
            os.startfile(f'{_APPS_FOLDER}\\{entry.target}')
        elif entry.source == 'shortcut':
            os.startfile(entry.target)
        else:
            subprocess.Popen([entry.target], shell=False)

        current = _wait_for_window(entry)
        if current:
            return _result('success', name=entry.name,
                           reason=f"Opened '{entry.name}' and found its window: '{current[1]}'.")
        return _result('requested', name=entry.name,
                       reason=f"Windows accepted the launch request for '{entry.name}', but no window was confirmed yet.")
    except Exception as exc:
        return _result('error', name=entry.name, reason=f"Could not open '{entry.name}': {exc}")
