"""Incoming Gmail attachment metadata and exact, user-selected local saves.

No message mutations, models, shell, browser, file opening or archive extraction.
Remote names and MIME types are data; only the human supplies the destination.
"""
import base64
from collections import OrderedDict
import copy
import re
import threading
import time
import unicodedata
import httpx

from core.file_operations import checked_path, _publish, _check_cancelled
from core.gmail_auth import GmailAuthError
from core.gmail_reading import gmail_reads, mailbox, clean, ID

MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 20
MAX_DEPTH = 12
ATTACHMENT_ID = re.compile(r'[A-Za-z0-9_-]{1,2048}')


def transport_failure(error, stage):
    """Static diagnostic categories only; exception strings can contain URLs/tokens."""
    categories = ((httpx.ConnectTimeout, 'connect_timeout'), (httpx.ReadTimeout, 'read_timeout'),
        (httpx.WriteTimeout, 'write_timeout'), (httpx.PoolTimeout, 'pool_timeout'),
        (httpx.TimeoutException, 'request_timeout'), (httpx.ConnectError, 'connection_failed'),
        (httpx.ReadError, 'connection_interrupted'), (httpx.RemoteProtocolError, 'protocol_error'),
        (httpx.ProxyError, 'proxy_error'))
    diagnostic = next((name for kind, name in categories if isinstance(error, kind)), 'transport_error')
    print(f'[GmailAttachment] stage={stage} status=error diagnostic={diagnostic}')
    if isinstance(error, httpx.TimeoutException):
        display = 'The Gmail attachment request timed out. Try again later.'
    elif isinstance(error, (httpx.ConnectError, httpx.ReadError)):
        display = 'The connection to Gmail failed while reading this attachment. Try again later.'
    else: display = 'Gmail could not return this attachment. Try again later.'
    return reply('read_unavailable', display, diagnostic=diagnostic, stage=stage)


def command(goal):
    if not isinstance(goal, str) or len(goal) > 4000: return None
    # Paths/URLs and quoted file names must not masquerade as service instructions.
    prefix = re.split(r'\s+to\s+(?:the\s+folder\s+)?(?=["\']?[A-Za-z]:[\\/])', goal, maxsplit=1, flags=re.I)[0]
    prefix = re.sub(r'https?://\S+|[A-Za-z]:[\\/][^\r\n]*', ' ', prefix)
    if re.search(r'\b(?:whatsapp|spotify|telegram|browser|desktop|notepad|draft|reply|compose|send|outgoing)\b', prefix, re.I): return None
    if not re.search(r'\battachments?\b', prefix, re.I): return None
    match = re.match(r'^\s*(?:please\s+)?(list|show|download|save|read|summari[sz]e)\b', prefix, re.I)
    if match:
        return {'show': 'list', 'save': 'download', 'summarise': 'summarize'}.get(match[1].lower(), match[1].lower())
    if (re.match(r'^\s*(?:what|which|when|how|find)\b', prefix, re.I)
            or re.match(r'^\s*in\s+(?:gmail\s+)?attachment\s*#?\s*\d{1,2}\b', prefix, re.I)): return 'question'
    return None


def explicit(goal):
    # Inspect only the instruction prefix, never a directory name or URL.
    prefix = re.split(r'https?://|[A-Za-z]:[\\/]', goal, maxsplit=1, flags=re.I)[0]
    return bool(re.search(r'\b(?:gmail|email|message)\b', prefix, re.I))


def fields(depth=MAX_DEPTH):
    part = 'partId,mimeType,filename,headers(name,value),body(attachmentId,size)'
    return part + (',parts(' + fields(depth - 1) + ')' if depth else ',parts(partId)')


def manifest(api, mid):
    if not isinstance(mid, str) or not ID.fullmatch(mid): raise ValueError('Invalid email selection')
    data = api.get('/messages/' + mid, {'format': 'full', 'fields': 'id,payload(' + fields() + ')'}, max_bytes=256_000)
    if data.get('id') != mid: raise ValueError('Gmail returned a different email')
    found, visited, partial = [], 0, False
    def walk(part, position=()):
        nonlocal visited, partial
        visited += 1
        if visited > 200 or len(position) > MAX_DEPTH or len(found) >= MAX_FILES:
            partial = True; return
        if not isinstance(part, dict): raise ValueError('Invalid attachment metadata')
        name, body = part.get('filename', ''), part.get('body', {})
        headers = part.get('headers', [])
        if not isinstance(headers, list) or not isinstance(name, str) or not isinstance(body, dict):
            raise ValueError('Invalid attachment metadata')
        attached = any(isinstance(h, dict) and str(h.get('name', '')).lower() == 'content-disposition'
            and re.match(r'\s*attachment\b', str(h.get('value', '')), re.I) for h in headers[:100])
        if name or attached:
            size = body.get('size')
            if type(size) is not int or size < 0: raise ValueError('Attachment size is unavailable')
            ref = body.get('attachmentId', '')
            if ref and (not isinstance(ref, str) or not ATTACHMENT_ID.fullmatch(ref)):
                raise ValueError('Invalid attachment reference')
            mime = clean(part.get('mimeType', ''), 120).replace('\n', ' ').replace('\t', ' ')
            found.append({'name': name or f'attachment-{len(found) + 1}.bin', 'type': mime or 'application/octet-stream',
                'size': size, 'ref': ref, 'position': position, 'part_id': part.get('partId', '')})
        children = part.get('parts', [])
        if not isinstance(children, list): raise ValueError('Invalid MIME parts')
        for i, child in enumerate(children[:200]): walk(child, position + (i,))
        if len(children) > 200: partial = True
    walk(data.get('payload'))
    return found, partial


def selected_bytes(api, mid, item):
    if item['size'] > MAX_BYTES: raise ValueError('This stage supports attachments up to 16 MiB')
    if item['ref']:
        data = api.get('/messages/' + mid + '/attachments/' + item['ref'],
            {'fields': 'size,data'}, max_bytes=MAX_BYTES * 4 // 3 + 65536)
    else:
        # Gmail may put small attachment bytes inline. Fields can restrict the
        # depth but cannot index arrays, so sibling bodies at that depth may also
        # be returned within the response cap. Save only the chosen part; never
        # retain these other bytes or pass any of them to a model.
        selector = 'body(size,data)'
        for _ in item['position']: selector = 'parts(' + selector + ')'
        data = api.get('/messages/' + mid, {'format': 'full', 'fields': 'id,payload(' + selector + ')'},
            max_bytes=MAX_BYTES * 4 // 3 + 65536)
        if data.get('id') != mid: raise ValueError('Email selection changed')
        part = data.get('payload', {})
        for index in item['position']: part = part['parts'][index]
        data = part.get('body', {})
    encoded = data.get('data')
    if not isinstance(encoded, str) or len(encoded) > (MAX_BYTES + 2) // 3 * 4:
        raise ValueError('Attachment data is missing or too large')
    if type(data.get('size')) is not int or data['size'] != item['size']:
        raise ValueError('Attachment size changed; list attachments again')
    raw = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
    if len(raw) != item['size']: raise ValueError('Downloaded attachment size did not match')
    return raw


def part_changes(item, current):
    return [key for key in ('name', 'type', 'size', 'position', 'part_id')
        if current is None or current[key] != item[key]]


def content_kind(item):
    """Filename/type are only hints; extraction still validates the actual bytes."""
    suffix = item['name'].rsplit('.', 1)[-1].casefold() if '.' in item['name'] else ''
    if suffix == 'pdf': return 'pdf'
    if suffix in {'txt', 'text', 'md', 'csv', 'log', 'rst'}: return 'text'
    raise ValueError('This reader supports PDFs and plain text files (.txt, .md, .csv, .log, .rst) only')


def safe_name(name):
    if (not name or len(name) > 180 or name in {'.', '..'} or name.endswith((' ', '.'))
            or any(c in name for c in '/\\:<>"|?*')
            or any(unicodedata.category(c).startswith('C') for c in name)):
        raise ValueError('The attachment has an unsafe filename; save it manually in Gmail')
    return name


def reply(code, display, *, verified=False, **extra):
    return {'operation': 'gmail_attachment_files', 'status': 'success' if verified else 'requested' if code.startswith('choose_') else 'error',
        'verified': verified, 'background': True, 'mailbox_read_only': True, 'code': code, 'display': display, **extra}


class GmailDownloads:
    def __init__(self, reads=gmail_reads, opener=mailbox, *, now=time.monotonic):
        self.reads, self.opener, self.now = reads, opener, now
        self.entries, self.lock = OrderedDict(), threading.Lock()

    def action(self, owner, goal):
        requested = command(goal)
        if requested: return requested
        if not isinstance(goal, str): return None
        followup = re.fullmatch(r'\s*(?:please\s+)?(read|summari[sz]e)\s+(?:it|that|this|the attachment)[.!?]?\s*', goal, re.I)
        if not followup: return None
        with self.lock:
            entry = self.entries.get(owner)
            selected = entry.get('last_attachment') if entry and entry['expires'] > self.now() else None
            selection = entry.get('selection') if entry else None
        if selected and selection == self.reads.attachment_selection(owner):
            return 'read' if followup[1].lower() == 'read' else 'summarize'
        return None

    def route_requested(self, owner, goal):
        if not owner or not self.action(owner, goal): return False
        with self.lock:
            entry = self.entries.get(owner)
            current = bool(entry and entry['expires'] > self.now())
        return explicit(goal) or current or self.reads.has_context(owner)

    def observe(self, owner, goal):
        if not self.route_requested(owner, goal):
            with self.lock:
                entry = self.entries.get(owner)
                if entry and not entry.get('busy'): self.entries.pop(owner, None)

    def execute(self, *, owner, goal, request_id, cancelled=None):
        if not self.route_requested(owner, goal):
            return reply('choose_email', 'Which Gmail email? Search and select an email in this chat first.')
        action = command(goal)
        if action not in {'list', 'download'}:
            return reply('use_content_reader', 'Use the Gmail attachment reader to read or summarize the selected file.')
        with self.lock:
            for key in list(self.entries):
                if self.entries[key]['expires'] <= self.now() and not self.entries[key].get('busy'): self.entries.pop(key)
            entry = self.entries.get(owner)
            if entry and entry.get('busy'): return reply('busy', 'A Gmail attachment request is still running in this chat.')
            if not entry:
                if len(self.entries) >= 64:
                    key = next((k for k, v in self.entries.items() if not v.get('busy')), None)
                    if key is None: return reply('busy', 'Attachment downloading is busy. Try again shortly.')
                    self.entries.pop(key)
                entry = {'expires': self.now() + 600, 'files': [], 'selection': None, 'requests': OrderedDict()}
                self.entries[owner] = entry
            if request_id and request_id in entry['requests']: return copy.deepcopy(entry['requests'][request_id])
            entry['busy'] = True
        result = None
        destination = None
        publishing = False
        try:
            _check_cancelled(cancelled)
            selection = self.reads.attachment_selection(owner, goal, select=action == 'list')
            if not selection:
                entry.update(files=[], selection=None)
                return reply('choose_email', 'Which Gmail email? Search and select an email in this chat, or say “List attachments from email 1”.')
            if action == 'list':
                entry.update(files=[], selection=None, last_attachment=None)
            else:
                if selection != entry['selection'] or not entry['files']:
                    entry.update(files=[], selection=None)
                    return reply('choose_list', 'List attachments for the selected Gmail email first.')
                number = re.search(r'\battachment\s*#?\s*(\d{1,2})\b', goal, re.I)
                if not number or not 1 <= int(number[1]) <= len(entry['files']):
                    return reply('choose_attachment', 'Which displayed attachment number should I download? Say “Download attachment 1 to D:\\Your Folder”.')
                folder_match = re.search(r'\bto\s+(?:the\s+folder\s+)?(.+?)\s*$', goal, re.I)
                if not folder_match:
                    return reply('choose_folder', 'Give an existing destination folder: “Download attachment 1 to D:\\Your Folder”.')
                folder_text = folder_match[1].strip()
                if folder_text[:1] in {'"', "'"} and folder_text[-1:] == folder_text[:1]: folder_text = folder_text[1:-1]
                if len(folder_text) > 1000: raise ValueError('Use a destination folder path of at most 1,000 characters')
                folder = checked_path(folder_text, write=True)
                if not folder.is_dir(): raise ValueError('Destination folder does not exist; create it first')
                item = entry['files'][int(number[1]) - 1]
                destination = checked_path(str(folder / safe_name(item['name'])), write=True)
                if destination.exists(): raise FileExistsError('Destination already exists. Choose a different folder; existing files are never overwritten.')
            with self.opener() as api:
                if api.record['account']['sub'] != selection['sub']:
                    entry.update(files=[], selection=None)
                    return reply('account_changed', 'The Gmail account changed. Search and select the email again.')
                fresh, partial = manifest(api, selection['id'])
                _check_cancelled(cancelled)
                if action == 'list':
                    entry.update(files=fresh, selection=selection)
                    lines = ['Gmail attachments:']
                    for n, item in enumerate(fresh, 1):
                        name = clean(item['name'], 100).replace('\n', ' ').replace('\t', ' ')
                        lines.append(f"{n}. {name} · {item['type'][:80]} · {item['size']} bytes" + (' · exceeds 16 MiB limit' if item['size'] > MAX_BYTES else ''))
                    if not fresh: lines = ['No attachments were found in the inspected email parts.']
                    if partial: lines.append('The attachment list is partial because inspection limits were reached.')
                    if fresh: lines.append('To save one: Download attachment 1 to D:\\Your Folder')
                    result = reply('listed', '\n'.join(lines), verified=True, count=len(fresh), partial=partial)
                else:
                    current = fresh[int(number[1]) - 1] if int(number[1]) <= len(fresh) else None
                    # Message ID/account are already pinned by the chat selection.
                    # Gmail documents the MIME partId as immutable. attachmentId
                    # is an opaque retrieval reference, not a file fingerprint:
                    # re-resolve it on this fresh response after identity checks.
                    changed = part_changes(item, current)
                    if changed:
                        print('[GmailAttachment] recheck=rejected changed_fields=' + ','.join(changed))
                        entry.update(files=[], selection=None)
                        return reply('attachment_changed', 'The attachment metadata changed (' + ', '.join(changed)
                            + '). List attachments again before downloading.')
                    if current['ref'] != item['ref']:
                        print('[GmailAttachment] recheck=accepted reference_refreshed=True')
                    raw = selected_bytes(api, selection['id'], current)
                    _check_cancelled(cancelled)
                    if self.reads.attachment_selection(owner) != selection:
                        raise ValueError('Email selection changed during downloading; nothing was saved')
                    publishing = True
                    digest, _ = _publish(destination, content=raw, cancelled=cancelled)
                    result = reply('saved', f"Saved {destination.name} ({len(raw)} bytes) to {destination}. The file was not opened.",
                        verified=True, path=str(destination), size_bytes=len(raw), sha256=digest)
                    entry['last_attachment'] = int(number[1])
            return result
        except GmailAuthError as error:
            result = reply(error.code, str(error)); return result
        except httpx.HTTPError:
            result = reply('download_unavailable', 'Gmail could not return the attachment. Nothing was saved; try again later.')
            return result
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            # Publication can finish just before cancellation/verification failure.
            # Never claim that nothing happened, or retry to a different filename.
            if publishing and destination is not None and destination.exists():
                result = reply('save_uncertain', 'The destination file may have been saved, but verification failed. Inspect it before retrying.')
            else:
                detail = str(error)[:250] if isinstance(error, (OSError, ValueError)) else 'Invalid attachment response from Gmail'
                result = reply('save_failed', f'The attachment could not be saved safely: {detail}. No file was overwritten.')
            return result
        finally:
            with self.lock:
                entry.update(busy=False, expires=self.now() + 600)
                if result and request_id:
                    entry['requests'][request_id] = copy.deepcopy(result)
                    while len(entry['requests']) > 10: entry['requests'].popitem(last=False)

    def fetch_content(self, *, owner, goal, cancelled=None):
        """Private bytes for the local parser only; never return this to tool evidence."""
        if self.action(owner, goal) not in {'read', 'summarize', 'question'} or not self.route_requested(owner, goal):
            return reply('choose_email', 'Which Gmail email? Search and select an email in this chat first.')
        selection = self.reads.attachment_selection(owner, goal)
        if not selection: return reply('choose_email', 'Which Gmail email? Search and select an email in this chat first.')
        with self.lock:
            entry = self.entries.get(owner)
            if entry and entry.get('busy'): return reply('busy', 'A Gmail attachment operation is still running in this chat.')
            if (not entry or entry['expires'] <= self.now() or entry['selection'] != selection or not entry['files']):
                return reply('choose_list', 'List Gmail attachments for the selected email first, then choose an attachment number.')
            number = re.search(r'\battachment\s*#?\s*(\d{1,2})\b', goal, re.I)
            chosen = int(number[1]) if number else entry.get('last_attachment') if re.search(r'\b(?:it|that|this|the attachment)\b', goal, re.I) else None
            if not chosen or not 1 <= chosen <= len(entry['files']):
                entry['last_attachment'] = None
                return reply('choose_attachment', 'Which attachment number? Say “Read attachment 1” or “Summarize attachment 1”.')
            index = chosen - 1
            item = copy.deepcopy(entry['files'][index])
            entry['busy'] = True
            entry['last_attachment'] = None
        stage = 'metadata'
        try:
            kind = content_kind(item)
            if item['size'] > MAX_BYTES: raise ValueError('This reader supports attachments up to 16 MiB')
            _check_cancelled(cancelled)
            stage = 'account'
            with self.opener() as api:
                if api.record['account']['sub'] != selection['sub']:
                    entry.update(files=[], selection=None)
                    return reply('account_changed', 'The Gmail account changed. Search and select the email again.')
                stage = 'metadata'
                fresh, _ = manifest(api, selection['id'])
                current = fresh[index] if index < len(fresh) else None
                changed = part_changes(item, current)
                if changed:
                    print('[GmailAttachment] recheck=rejected changed_fields=' + ','.join(changed))
                    entry.update(files=[], selection=None)
                    return reply('attachment_changed', 'The attachment metadata changed. List attachments again before reading.')
                stage = 'attachment_data'
                raw = selected_bytes(api, selection['id'], current)
            _check_cancelled(cancelled)
            if self.reads.attachment_selection(owner) != selection:
                return reply('choose_email', 'The email selection changed. Select and list its attachments again.')
            entry['last_attachment'] = index + 1
            return {'verified': True, '_bytes': raw, 'name': clean(item['name'], 180), 'kind': kind,
                '_selection': selection}
        except GmailAuthError as error:
            print(f'[GmailAttachment] stage={stage} status=error diagnostic={error.code}')
            return reply(error.code, str(error))
        except httpx.HTTPError as error: return transport_failure(error, stage)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            print(f'[GmailAttachment] stage={stage} status=error diagnostic=invalid_attachment_response')
            return reply('read_unavailable', 'This attachment could not be read safely. Use a PDF or plain text file up to 16 MiB and list attachments again if needed.')
        finally:
            with self.lock: entry.update(busy=False, expires=self.now() + 600)


gmail_downloads = GmailDownloads()
