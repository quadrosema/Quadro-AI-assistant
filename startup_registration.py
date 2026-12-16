"""Opt-in Windows sign-in registration for this Jarvis checkout."""
import subprocess
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Jarvis"


class StartupRegistration:
    def __init__(self, root=None, *, registry=None):
        if registry is None:
            import winreg
            registry = winreg
        self.registry = registry
        self.root = Path(root or Path(__file__).resolve().parent).resolve()

    @property
    def command(self):
        pythonw = self.root / "venv311" / "Scripts" / "pythonw.exe"
        launcher = self.root / "gui_startup.py"
        return subprocess.list2cmdline([str(pythonw), str(launcher), "--hidden"])

    def _current(self):
        try:
            with self.registry.OpenKey(self.registry.HKEY_CURRENT_USER, RUN_KEY,
                                       0, self.registry.KEY_READ) as key:
                return self.registry.QueryValueEx(key, VALUE_NAME)[0]
        except FileNotFoundError:
            return None

    def status(self):
        current = self._current()
        if current is None:
            return "disabled"
        return "enabled" if current == self.command else "another-installation"

    def set_enabled(self, enabled):
        status = self.status()
        if status == "another-installation":
            raise ValueError("A different Jarvis installation owns the startup entry.")
        if enabled:
            if status == "enabled":
                return
            pythonw = self.root / "venv311" / "Scripts" / "pythonw.exe"
            launcher = self.root / "gui_startup.py"
            if not pythonw.is_file() or not launcher.is_file():
                raise FileNotFoundError("Jarvis startup files are missing from this project.")
            with self.registry.CreateKeyEx(self.registry.HKEY_CURRENT_USER, RUN_KEY,
                                           0, self.registry.KEY_SET_VALUE) as key:
                self.registry.SetValueEx(key, VALUE_NAME, 0,
                                         self.registry.REG_SZ, self.command)
            if self.status() != "enabled":
                raise OSError("Windows did not save the Jarvis startup entry.")
        elif status == "enabled":
            with self.registry.OpenKey(self.registry.HKEY_CURRENT_USER, RUN_KEY,
                                       0, self.registry.KEY_SET_VALUE) as key:
                self.registry.DeleteValue(key, VALUE_NAME)
            if self.status() != "disabled":
                raise OSError("Windows did not remove the Jarvis startup entry.")
