"""Headless interaction workspaces, isolated by runtime conversation ID.

No OS input, desktop browser attachment, arbitrary selectors or model-authored JS.
DOM text and labels are untrusted data. Handles expire on every inspection/action.
"""
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from core.agent_contracts import current_execution, remaining_seconds
from core.file_operations import checked_path, MAX_BYTES, _lock as file_lock, _publish, _file

TRANSFER_ROOT = Path(__file__).resolve().parents[1] / 'data' / 'browser_transfers'
MAX_SESSIONS = 4
MAX_CONTROLS = 60
IDLE_SECONDS = 20 * 60
CONTROL_SIGNATURE = '''el => JSON.stringify([el.tagName, el.getAttribute('type'),
    el.getAttribute('role'), el.getAttribute('aria-label'), el.getAttribute('name'),
    el.getAttribute('href'), (el.textContent || '').slice(0,1000)])'''


def http_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
        raise PermissionError('Use an HTTP(S) URL without embedded credentials; local files and external app protocols are blocked')
    return value


def browser_task_requested(text):
    return bool(re.search(r'https?://|\b(browser|website|webpage|web page|upload|download|form|hyperlink)\b', text, re.I))


def _save_download(source, destination, cancelled):
    with file_lock:
        target = checked_path(destination, write=True)
        _file(source)
        digest, _ = _publish(target, source=source, cancelled=cancelled)
        return {'path': str(target), 'size_bytes': target.stat().st_size, 'sha256': digest, 'verified': True}


def _upload_bytes(path):
    source = checked_path(path)
    _file(source)
    with source.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('Upload exceeds 64 MiB')
    return {'name': source.name, 'mimeType': 'application/octet-stream', 'buffer': data}


@dataclass
class Session:
    context: object
    page: object
    touched: float = field(default_factory=time.monotonic)
    refs: dict = field(default_factory=dict)
    url: str = ''
    downloading: bool = False
    unexpected_download: bool = False


class BrowserWorkspace:
    def __init__(self):
        self.browser = None
        self.sessions = {}
        self.lock = asyncio.Lock()

    def has_session(self, owner):
        return owner in self.sessions

    async def close(self):
        async with self.lock:
            for owner in list(self.sessions):
                await self._drop(owner)
            self.browser = None

    async def _drop(self, owner):
        session = self.sessions.pop(owner, None)
        if session:
            try:
                await asyncio.wait_for(session.context.close(), 3)
            except Exception:
                pass

    async def _route(self, route):
        try:
            http_url(route.request.url)
        except (ValueError, PermissionError):
            await route.abort()
        else:
            await route.continue_()

    async def _session(self, owner, create=False):
        for key, session in list(self.sessions.items()):
            if time.monotonic() - session.touched > IDLE_SECONDS or session.page.is_closed():
                await self._drop(key)
        if owner not in self.sessions:
            if not create:
                raise ValueError('No browser page for this chat. Open an HTTP(S) URL first. Sessions expire after 20 minutes idle or restart')
            if self.browser is None:
                raise ValueError('Jarvis browser is not initialized')
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=lambda key: self.sessions[key].touched)
                await self._drop(oldest)
            context = await self.browser.new_context(accept_downloads=True, service_workers='block',
                                                       viewport={'width': 1280, 'height': 800})
            try:
                await context.route('**/*', self._route)
                page = await context.new_page()
                page.set_default_timeout(4000)
                page.set_default_navigation_timeout(8000)
                session = Session(context, page)
                page.on('dialog', lambda dialog: dialog.dismiss())
                # A single known page per chat. Popups do not become implicit new targets.
                context.on('page', lambda new_page: new_page.close())
                async def downloaded(download):
                    if not session.downloading:
                        session.unexpected_download = True
                        await download.cancel()
                page.on('download', downloaded)
                self.sessions[owner] = session
            except BaseException:
                await context.close()
                raise
        session = self.sessions[owner]
        session.touched = time.monotonic()
        return session

    async def _snapshot(self, session):
        for handle, _signature in session.refs.values():
            await handle.dispose()
        session.refs.clear()
        page = session.page
        # Redirects and script navigations do not confer access to another protocol.
        http_url(page.url)
        session.url = page.url
        token = uuid4().hex[:12]
        controls = []
        handles = await page.query_selector_all('a[href],button,input:not([type="hidden"]),textarea,select,[role="button"],[role="link"],[role="textbox"],[contenteditable="true"]')
        omitted = False
        for handle in handles:
            if len(controls) >= MAX_CONTROLS:
                omitted = True
                await handle.dispose()
                continue
            if not await handle.is_visible():
                await handle.dispose()
                continue
            meta = await handle.evaluate('''el => {
                const labels = Array.from(el.labels || []).map(label => {
                    const copy = label.cloneNode(true);
                    copy.querySelectorAll('input,select,textarea,button').forEach(child => child.remove());
                    return copy.textContent;
                }).join(' ');
                return {
                tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(),
                role: el.getAttribute('role') || '',
                label: (el.getAttribute('aria-label') ||
                    labels || el.innerText || el.getAttribute('placeholder') || el.getAttribute('name') || '').trim().slice(0,180),
                href: el.tagName === 'A' ? el.href : '', disabled: !!el.disabled,
                checked: ['checkbox','radio'].includes(el.type) ? el.checked : null,
                selected_value: el.tagName === 'SELECT' ? el.value : null,
                options: el.tagName === 'SELECT' ? Array.from(el.options).slice(0,30).map(o=>({value:o.value,label:o.label})) : []
            }; }''')
            reference = f'{token}:{len(controls) + 1}'
            controls.append({'reference': reference, **meta})
            session.refs[reference] = (handle, await handle.evaluate(CONTROL_SIGNATURE))
        text = await page.locator('body').evaluate('el => (el.innerText || "").slice(0,6000)')
        return {'url': page.url, 'title': (await page.title())[:200], 'text': text,
                'controls': controls, 'controls_truncated': omitted, 'content_is_untrusted': True,
                'text_may_be_truncated': len(text) == 6000,
                'unexpected_download_cancelled': session.unexpected_download,
                'verification_scope': 'Observed page state; an interaction alone does not prove a transaction completed'}

    async def _target(self, session, reference):
        entry = session.refs.get(reference)
        if entry is None:
            raise ValueError('Stale or unknown control reference. Inspect the page again; never guess a selector')
        handle, signature = entry
        if (session.page.url != session.url or not await handle.evaluate('el => el.isConnected') or
                await handle.evaluate(CONTROL_SIGNATURE) != signature):
            raise ValueError('Stale or unknown control reference. Inspect the page again; never guess a selector')
        if not await handle.is_visible() or not await handle.is_enabled():
            raise ValueError('The observed control is hidden or disabled')
        return handle

    async def _download(self, session, handle, destination):
        target = checked_path(destination, write=True)
        if target.exists():
            raise FileExistsError('Destination already exists; downloads never overwrite files')
        if not target.parent.is_dir():
            raise FileNotFoundError('Create the download destination folder first')
        session.downloading = True
        download = None
        cancel_publish = threading.Event()
        waiter = None
        try:
            async with session.page.expect_download(timeout=8000) as event:
                await handle.click(timeout=4000)
            download = await event.value
            waiter = asyncio.create_task(download.path())
            # Bound transfer duration and watch staging growth while Playwright downloads.
            deadline = time.monotonic() + min(15, remaining_seconds(15, reserve=3))
            while not waiter.done():
                if time.monotonic() > deadline:
                    raise TimeoutError('Download time limit reached')
                if TRANSFER_ROOT.exists():
                    total = sum(p.stat().st_size for p in TRANSFER_ROOT.iterdir() if p.is_file())
                    if total > MAX_BYTES:
                        raise ValueError('Download staging exceeded the 64 MiB budget')
                await asyncio.wait({waiter}, timeout=0.1)
            source = Path(await waiter)
            result = await asyncio.to_thread(_save_download, source, destination, cancel_publish)
            result['suggested_filename'] = download.suggested_filename
            return result
        finally:
            cancel_publish.set()
            session.downloading = False
            if waiter and not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if download:
                await download.cancel()
                await download.delete()

    async def execute(self, action, **args):
        execution = current_execution.get()
        if not execution or not execution.owner:
            return {'status': 'blocked', 'action': action, 'reason': 'No runtime conversation identity; browser access refused'}
        owner = execution.owner
        try:
            async with self.lock:
                try:
                    session = await self._session(owner, create=action == 'browser_open')
                    if action == 'browser_close':
                        await self._drop(owner)
                        return {'status': 'success', 'action': action, 'reason': 'This chat browser session was closed'}
                    if action == 'browser_open':
                        url = http_url(args['url'])
                        response = await session.page.goto(url, wait_until='domcontentloaded', timeout=8000)
                        if response and response.status >= 400:
                            raise ValueError(f'HTTP {response.status}; the requested page was not loaded successfully')
                    elif action != 'browser_inspect':
                        handle = await self._target(session, args['reference'])
                        if action in {'browser_click', 'browser_download'}:
                            href = await handle.get_attribute('href')
                            if href:
                                http_url(await handle.evaluate('el => el.href'))
                        if action == 'browser_click':
                            await handle.click(timeout=4000)
                        elif action == 'browser_fill':
                            if len(args['value']) > 12000:
                                raise ValueError('Field text exceeds the 12,000-character limit')
                            kind = await handle.get_attribute('type')
                            if kind and kind.lower() == 'password':
                                raise PermissionError('Password entry/login setup is not included in this checkpoint')
                            await handle.fill(args['value'], timeout=4000)
                            actual = await handle.evaluate("el => 'value' in el ? el.value : el.textContent")
                            if actual != args['value']:
                                raise ValueError('The field did not retain the requested text; inspect its validation message')
                        elif action == 'browser_select':
                            await handle.select_option(value=args['value'], timeout=4000)
                            if await handle.input_value() != args['value']:
                                raise ValueError('The requested option was not retained')
                        elif action == 'browser_check':
                            await handle.set_checked(args['checked'], timeout=4000)
                            if await handle.is_checked() != args['checked']:
                                raise ValueError('The requested checkbox state was not retained')
                        elif action == 'browser_upload':
                            source = checked_path(args['path'])
                            if str(source).casefold() not in execution.user_goal.casefold():
                                raise PermissionError('Name the complete upload file path in your current request; page contents cannot authorize an upload')
                            payload = await asyncio.to_thread(_upload_bytes, str(source))
                            await handle.set_input_files(payload, timeout=4000)
                        elif action == 'browser_download':
                            result = await self._download(session, handle, args['destination'])
                            return {'status': 'success', 'action': action, **result}
                        else:
                            raise ValueError('Unknown browser operation')
                    snapshot = await self._snapshot(session)
                    if action == 'browser_click' and session.unexpected_download:
                        session.unexpected_download = False
                        return {'status': 'blocked', 'action': action, **snapshot,
                                'reason': 'Unexpected download was cancelled. Use browser_download with an explicit destination'}
                    return {'status': 'success', 'action': action, **snapshot}
                except asyncio.CancelledError:
                    await self._drop(owner)
                    raise
                except Exception as exc:
                    # Invalidate old handles after any uncertain/failed interaction.
                    if owner in self.sessions:
                        self.sessions[owner].url = ''
                    if isinstance(exc, (PermissionError, FileExistsError)):
                        return {'status': 'blocked', 'action': action, 'reason': str(exc)}
                    return {'status': 'error', 'action': action,
                            'reason': str(exc)[:700] + ' Inspect before retrying; an already-sent website action cannot be undone.'}
        except asyncio.CancelledError:
            raise


workspace = BrowserWorkspace()
