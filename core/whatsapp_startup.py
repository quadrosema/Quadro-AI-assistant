"""Runtime-owned, on-demand saved-session connection. No chat or send operations."""
import asyncio
from collections import OrderedDict
from contextvars import ContextVar
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from core.whatsapp_connection import PROJECT, STATE_ROOT, status, status_reply

connection_provider = ContextVar('whatsapp_connection_provider', default=None)
HUMAN_SOURCES = frozenset({'gui', 'gui_text', 'text', 'terminal', 'user_audio', 'user_text'})


def saved_link(root=STATE_ROOT):
    """Read only the small link marker; never inspect authentication/profile data."""
    root = Path(root)
    marker = root / 'linked.json'
    try:
        for path in (root.parent, root, marker):
            info = path.stat(follow_symlinks=False)
            if path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
                return False
        if marker.stat().st_size > 512: return False
        data = json.loads(marker.read_text(encoding='utf-8'))
        return isinstance(data, dict) and set(data) == {'linked'} and data['linked'] is True
    except (OSError, ValueError):
        return False


def needs_connection(state):
    if state.get('input_source') not in HUMAN_SOURCES: return False
    goal = state.get('goal', '')
    # Local preview/cancellation and body/caption edits require no connection.
    if re.match(r'^\s*(?:cancel|discard|show)\b', goal, re.I) and re.search(r'\bdraft\b', goal, re.I):
        return False
    if re.match(r'^\s*(?:change|edit|replace|update)\b', goal, re.I) and re.search(r'\b(?:caption|text|message|draft)\s+(?:to|with)\b', goal, re.I):
        return False
    task = state.get('supervisor_task') or goal
    # Match routed tool names too. An independent Notepad task in a compound
    # request must not wait on WhatsApp just because the overall goal names it.
    return bool(re.search(r'whatsapp', task, re.I))


class HiddenConnection:
    """Own only the new helper and its descendants, using the existing job API."""
    def __init__(self):
        self.process = self.job = None

    def start(self):
        from core.worker_process import WorkerJob
        self.job = WorkerJob()
        self.process = subprocess.Popen([sys.executable, str(PROJECT / 'tools' / 'whatsapp_connection.py'), '--background'],
            cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW | 4)
        self.job.attach_and_resume(self.process.pid)

    async def close(self):
        try:
            if self.job:
                job, self.job = self.job, None
                await job.close()
        finally:
            if self.process:
                process, self.process = self.process, None
                if process.poll() is None: process.kill()
                await asyncio.to_thread(process.wait, timeout=3)


class OnDemandWhatsApp:
    def __init__(self, *, check=status, linked=saved_link, factory=HiddenConnection,
                 timeout=45.0, interval=0.5, now=time.monotonic):
        # Construction/startup has no file reads, account checks or browser work.
        self.check, self.linked, self.factory = check, linked, factory
        self.timeout, self.interval, self.now = timeout, interval, now
        self.lock = asyncio.Lock()
        self.child = None
        self.attempted = False
        self.closed = False
        self.failed_requests = OrderedDict()

    async def snapshot(self):
        return await asyncio.wait_for(asyncio.to_thread(self.check), 2.5)

    async def ensure(self, *, request_id=''):
        """Return None when connected, otherwise a static checked explanation."""
        reason = await self._ensure(request_id)
        if reason and request_id:
            self.failed_requests[request_id] = reason
            while len(self.failed_requests) > 64: self.failed_requests.popitem(last=False)
        return reason

    async def _ensure(self, request_id):
        async with self.lock:
            if request_id and request_id in self.failed_requests:
                return self.failed_requests[request_id]
            if self.closed: return 'Jarvis is shutting down; WhatsApp was not started.'
            started_here = False
            try:
                current = await self.snapshot()
                if self.closed: return 'Jarvis is shutting down; WhatsApp was not started.'
                if current.get('verified') and current.get('connected'): return None
                phase = current.get('phase')
                if current.get('verified') and phase in {'pairing', 'auth_failed', 'logged_out'}:
                    return 'WhatsApp needs manual pairing. Open the WhatsApp connection panel and link your phone; no task was executed.'
                if current.get('verified') and phase in {'stopped', 'stopping', 'disconnected', 'error'}:
                    return status_reply(current) + ' Use Connect / reconnect in the existing connection panel; Jarvis did not override its state.'
                if not (current.get('verified') and phase in {'starting', 'authenticated', 'reconnecting'}):
                    if self.attempted:
                        return 'WhatsApp connection is unavailable. Open its connection panel to check it; Jarvis will not repeatedly restart it.'
                    if not await asyncio.to_thread(self.linked):
                        return 'WhatsApp needs manual pairing. Open the WhatsApp connection panel and link your phone; nothing was started.'
                    if self.closed: return 'Jarvis is shutting down; WhatsApp was not started.'
                    self.attempted = True
                    self.child = self.factory()
                    started_here = True
                    # Local process creation only; network/page loading happens
                    # in the hidden child and readiness polling never blocks Qt.
                    self.child.start()
                    print('[WhatsAppStartup] Starting saved connection in the background.', flush=True)
                deadline = self.now() + self.timeout
                while self.now() < deadline and not self.closed:
                    await asyncio.sleep(self.interval)
                    current = await self.snapshot()
                    if current.get('verified') and current.get('connected'):
                        print('[WhatsAppStartup] Connected; no foreground window requested.', flush=True)
                        return None
                    if current.get('verified') and current.get('phase') in {'pairing', 'auth_failed', 'logged_out'}:
                        return 'WhatsApp needs manual pairing. Open its connection panel to link your phone; no task was executed.'
                    if current.get('verified') and current.get('phase') in {'stopped', 'disconnected', 'error'}:
                        return status_reply(current) + ' Open the WhatsApp connection panel to check it.'
                return 'WhatsApp is not ready yet. The requested task was not executed; check the connection panel or ask again once connected.'
            except asyncio.CancelledError:
                if started_here and self.child:
                    child, self.child = self.child, None
                    await child.close()
                raise
            except Exception as error:
                print(f'[WhatsAppStartup] Unavailable ({type(error).__name__}).', flush=True)
                if started_here and self.child:
                    child, self.child = self.child, None
                    await child.close()
                return 'WhatsApp could not start in the background. Open its connection panel to check it; no task was executed.'

    async def close(self):
        self.closed = True
        if self.child:
            child, self.child = self.child, None
            await child.close()
