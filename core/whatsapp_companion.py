"""Own the background WhatsApp Node/browser process tree and private profile."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from core.whatsapp_connection import PROJECT, STATE_ROOT, ENDPOINT, protect_token
from core.worker_process import WorkerJob


def private_state_root(root=STATE_ROOT):
    import win32api
    import win32con
    import win32security
    from ntsecuritycon import FILE_ALL_ACCESS
    root = Path(root).absolute()
    # Do not follow a redirected profile or data directory when changing ACLs.
    for path in (root.parent, root):
        if path.exists() and path.stat(follow_symlinks=False).st_file_attributes & 0x400:
            raise OSError('A redirected WhatsApp profile is not supported')
    root.mkdir(parents=True, exist_ok=True)
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    system = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
    acl = win32security.ACL()
    for identity in (sid, system):
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION_DS, 3, FILE_ALL_ACCESS, identity)
    win32security.SetNamedSecurityInfo(str(root), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None)
    return root


def browser_executable():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as driver:
        executable = Path(driver.chromium.executable_path)
    if not executable.is_file():
        raise OSError('Jarvis Chromium is missing; run venv311/Scripts/python.exe -m playwright install chromium')
    return str(executable)


class Companion:
    def __init__(self, root=STATE_ROOT, browser=None):
        if os.name != 'nt':
            raise OSError('The WhatsApp prototype currently requires Windows')
        self.root = private_state_root(root)
        self.endpoint_path = self.root / 'endpoint.json'
        self.token, self.instance = secrets.token_hex(32), secrets.token_hex(16)
        self.browser = browser or browser_executable()
        self.process, self.job = None, None

    def start(self):
        service = PROJECT / 'services' / 'whatsapp'
        node = shutil.which('node.exe')
        if not node or not (service / 'node_modules' / 'whatsapp-web.js').is_dir():
            raise OSError('WhatsApp dependencies are missing. Run services/whatsapp/install.ps1 first.')
        environment = {**os.environ, 'JARVIS_WA_TOKEN': self.token, 'JARVIS_WA_INSTANCE': self.instance,
            'JARVIS_WA_ROOT': str(self.root), 'JARVIS_WA_BROWSER': self.browser}
        self.job = WorkerJob()
        try:
            self.process = subprocess.Popen([node, str(service / 'server.cjs')], cwd=service, env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW | 4)
            self.job.attach_and_resume(self.process.pid)
        except BaseException:
            self.close()
            raise

    def receive_endpoint(self):
        raw = self.process.stdout.readline(1025)
        if len(raw) > 1024:
            raise ValueError('Invalid service startup')
        data = json.loads(raw)
        if data.get('instance') != self.instance or type(data.get('port')) is not int or not 1024 <= data['port'] <= 65535:
            raise ValueError('Invalid service endpoint')
        data['token'] = protect_token(self.token)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.root, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream)
            os.replace(temporary, self.endpoint_path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
        return data['port']

    def close(self):
        try:
            if self.job:
                job, self.job = self.job, None
                asyncio.run(job.close())
        finally:
            if self.process:
                try:
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait(timeout=3)
                finally:
                    self.process.stdout.close()
                    self.process = None
            try:
                if json.loads(self.endpoint_path.read_text(encoding='utf-8')).get('instance') == self.instance:
                    self.endpoint_path.unlink()
            except (FileNotFoundError, ValueError):
                pass
