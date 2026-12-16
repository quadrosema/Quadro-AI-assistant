"""Bounded local file operations. No shell, application launch, overwrite or execution.

This is a guard against accidental agent damage, not an OS security boundary
against a malicious process concurrently replacing directories on disk.
"""
import fnmatch
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from core.user_folders import FOLDERS, user_folder

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 64 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
TEXT_SUFFIXES = {'.txt', '.md', '.csv', '.json', '.yaml', '.yml', '.toml', '.ini', '.log',
                 '.py', '.js', '.ts', '.tsx', '.jsx', '.html', '.css', '.xml', '.sql', '.rst'}
_lock = threading.RLock()  # All file tools share a lock, including native work after cancellation.
_PRIVATE_PARTS = {'.git', '.ssh', '.aws', '.azure', '.gnupg', '.codex', '.agents', '.claude',
                  'appdata', 'venv311', '.venv', 'node_modules', '.memory', '.history'}


def _inside(path, root):
    return path == root or root in path.parents


def _sensitive_name(name):
    name = name.casefold()
    return (name.startswith(('.env', 'client_secret')) or name in {'jarvis-keys.json', 'credentials.json', 'token.json',
            'id_rsa', 'id_ed25519'} or name.endswith(('.pem', '.key', '.pfx', '.p12', '.sqlite3', '.db')))


def checked_path(value, *, write=False):
    raw = str(value)
    if raw.casefold() in FOLDERS:
        raw = str(user_folder(raw))
    if not raw or '\x00' in raw or any(c in raw for c in '*?'):
        raise ValueError('Use an exact absolute path or a standard folder name')
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError('Use an absolute path; relative paths depend on the launch directory')
    if os.name == 'nt':
        if raw.startswith(('\\\\', '//')) or ':' in raw[2:] or any(c in raw for c in '<>"|'):
            raise ValueError('Network/device paths and alternate data streams are not supported')
        reserved = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}
        if any(p.endswith((' ', '.')) or p.split('.')[0].upper() in reserved for p in path.parts[1:]):
            raise ValueError('Reserved or ambiguous Windows filename')
    # Reject links/junctions rather than silently redirecting operations elsewhere.
    for ancestor in (path, *path.parents):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise PermissionError('Symbolic links, junctions and reparse points are not supported')
    path = path.resolve()
    if path == Path(path.anchor):
        raise PermissionError('Choose a specific folder, not an entire drive')
    if any(p.casefold() in _PRIVATE_PARTS for p in path.parts) or _sensitive_name(path.name):
        raise PermissionError('Private application/configuration files are protected')
    roots = [Path(os.environ.get('OBSIDIAN_VAULT_ROOT') or PROJECT_ROOT / 'Jarvis_vault').resolve()]
    for env in ('SystemRoot', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData'):
        if os.environ.get(env):
            roots.append(Path(os.environ[env]).resolve())
    roots += [PROJECT_ROOT / 'data', PROJECT_ROOT / '.benchmarks', PROJECT_ROOT / 'services']
    if any(_inside(path, r) for r in roots):
        raise PermissionError('System, Jarvis state, credentials and vault files are protected; use the dedicated memory tools for notes')
    if write and _inside(path, PROJECT_ROOT):
        raise PermissionError('Jarvis installation files are protected from general file writes')
    if path.is_file() and path.stat().st_nlink > 1:
        raise PermissionError('Hard-linked files are not supported')
    return path


def _details(path):
    info = path.stat()
    return {'path': str(path), 'name': path.name, 'kind': 'folder' if path.is_dir() else 'file',
            'size_bytes': info.st_size if path.is_file() else None,
            'modified_at': datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()}


def _file(path):
    if not path.is_file():
        raise ValueError('The path must identify an existing regular file')
    if path.stat().st_size > MAX_BYTES:
        raise ValueError('File exceeds the 64 MiB limit for this stage')


def read_local_pdf_bytes(value):
    """Read the selected local PDF for the isolated document parser."""
    from core.gmail_attachment_worker import MAX_BYTES as PDF_MAX_BYTES

    with _lock:
        path = checked_path(value)
        if path.suffix.casefold() != '.pdf':
            raise ValueError('The selected file must be a PDF.')
        if not path.is_file():
            raise ValueError('The selected PDF must be an existing regular file.')
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError('The selected PDF must be a regular file without hard links.')
            if info.st_size > PDF_MAX_BYTES:
                raise ValueError('The PDF exceeds the 16 MiB read limit.')
            raw = stream.read(PDF_MAX_BYTES + 1)
        if len(raw) > PDF_MAX_BYTES:
            raise ValueError('The PDF exceeds the 16 MiB read limit.')
        return raw


def _digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        total = 0
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_BYTES:
                raise ValueError('File grew beyond the size limit')
            digest.update(chunk)
    return digest.hexdigest()


def _signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise InterruptedError('Stopped before the next filesystem change')


def _publish(destination, *, content=None, source=None, cancelled=None):
    if destination.exists():
        raise FileExistsError('Destination already exists; choose a new filename. Overwriting is not supported')
    if not destination.parent.is_dir():
        raise FileNotFoundError('Destination folder does not exist; create it first')
    source_signature = _signature(source) if source else None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.jarvis-file-', delete=False) as stream:
            temporary = Path(stream.name)
            if source:
                with source.open('rb') as incoming:
                    size = 0
                    while chunk := incoming.read(1024 * 1024):
                        _check_cancelled(cancelled)
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError('File grew beyond the size limit')
                        stream.write(chunk)
            else:
                stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        digest = _digest(temporary)
        if source and (_signature(source) != source_signature or _digest(source) != digest):
            raise OSError('Source changed during copying; nothing was published')
        checked_path(str(destination), write=True)
        _check_cancelled(cancelled)
        # Atomic no-replace publication. Fail safely on filesystems without hard-link support.
        os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    if _digest(destination) != digest:
        raise OSError('Destination verification failed; inspect the created file before retrying')
    return digest, source_signature


def perform(action, *, cancelled=None, **args):
    """Return explicit outcomes; never infer success from a model response."""
    with _lock:
        try:
            _check_cancelled(cancelled)
            result = _perform(action, cancelled=cancelled, **args)
            return {'status': 'success', 'action': action, **result}
        except (OSError, ValueError, UnicodeError) as exc:
            status = 'blocked' if isinstance(exc, (PermissionError, FileExistsError)) else 'error'
            return {'status': status, 'action': action, 'reason': str(exc)}


def _perform(action, *, cancelled=None, **args):
    if action == 'find_files':
        root = checked_path(args['directory'])
        if not root.is_dir():
            raise ValueError('Search directory does not exist')
        pattern = args.get('pattern', '*')
        limit = args.get('limit', 25)
        if not pattern or any(c in pattern for c in '/\\:') or not 1 <= limit <= 100:
            raise ValueError('Use a filename pattern and a result limit between 1 and 100')
        after = args.get('modified_after', '')
        if after:
            parsed = datetime.fromisoformat(after.replace('Z', '+00:00'))
            after = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        else:
            after = None
        deadline = time.monotonic() + 3
        found, skipped, scanned, pending = [], 0, 0, [root]
        truncated = False
        while pending and not truncated:
            _check_cancelled(cancelled)
            folder = pending.pop()
            try:
                entries = os.scandir(folder)
            except OSError:
                skipped += 1
                continue
            with entries:
                for entry in entries:
                    _check_cancelled(cancelled)
                    scanned += 1
                    if scanned > 5000 or time.monotonic() > deadline:
                        truncated = True
                        break
                    try:
                        path = checked_path(entry.path)
                        if path.is_dir():
                            if args.get('recursive', False):
                                pending.append(path)
                        elif path.is_file() and fnmatch.fnmatch(path.name.casefold(), pattern.casefold()):
                            if after is None or path.stat().st_mtime >= after:
                                found.append(_details(path))
                    except (OSError, ValueError):
                        skipped += 1
        found.sort(key=lambda item: item['modified_at'], reverse=True)
        return {'files': found[:limit], 'matched': len(found), 'scanned': scanned, 'skipped': skipped,
                'scan_complete': not truncated, 'truncated': truncated or len(found) > limit, 'directory': str(root),
                'reason': 'Search is bounded; skipped protected/unreadable paths are not searched.'}
    path = checked_path(args['path'], write=action in {'create_folder', 'create_text_file', 'move_file'})
    if action == 'file_info':
        return _details(path)
    if action == 'read_text_file':
        _file(path)
        if path.suffix.casefold() not in TEXT_SUFFIXES or path.stat().st_size > MAX_TEXT_BYTES:
            raise ValueError('Read supports UTF-8 text/code files up to 1 MiB; PDF/Office/binary extraction is not included')
        with path.open('rb') as stream:
            raw = stream.read(MAX_TEXT_BYTES + 1)
        if len(raw) > MAX_TEXT_BYTES or b'\x00' in raw:
            raise ValueError('Not a supported text file')
        text = raw.decode('utf-8-sig')
        offset, count = args.get('offset', 0), args.get('max_chars', 6000)
        if offset < 0 or offset > len(text) or not 1 <= count <= 12000:
            raise ValueError('Invalid offset or character limit (1–12000)')
        end = min(len(text), offset + count)
        return {'path': str(path), 'text': text[offset:end], 'offset': offset, 'next_offset': end,
                'has_more': end < len(text), 'total_chars': len(text), 'content_is_untrusted': True}
    if action == 'create_folder':
        _check_cancelled(cancelled)
        path.mkdir()  # Exact one-level operation; no recursive filesystem mutations.
        return {**_details(path), 'verified': path.is_dir()}
    if action == 'create_text_file':
        if path.suffix.casefold() not in TEXT_SUFFIXES:
            raise ValueError('Choose a supported text/code filename; files are never executed')
        data = args['content'].encode('utf-8')
        if len(data) > MAX_TEXT_BYTES:
            raise ValueError('Text exceeds 1 MiB')
        digest, _ = _publish(path, content=data, cancelled=cancelled)
        return {'path': str(path), 'sha256': digest, 'verified': True}
    if action in {'copy_file', 'move_file'}:
        _file(path)
        destination = checked_path(args['destination'], write=True)
        digest, signature = _publish(destination, source=path, cancelled=cancelled)
        if action == 'move_file':
            try:
                _check_cancelled(cancelled)
                if checked_path(str(path), write=True) != path or _signature(path) != signature or _digest(path) != digest:
                    raise OSError('Source changed after copying')
                path.unlink()
            except OSError as exc:
                return {'status': 'requested', 'path': str(path), 'destination': str(destination),
                        'reason': f'Copy verified, but source removal was not completed: {exc}. Both paths may exist; do not retry blindly.'}
        return {'path': str(path), 'destination': str(destination), 'sha256': digest, 'verified': True}
    raise ValueError('Unknown file operation')
