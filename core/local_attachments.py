"""Shared bounded local attachment snapshots. No model, uploads or sends."""
import hashlib
import mimetypes
import os
import stat

from core.file_operations import checked_path

MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024


def inspect_attachment(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError('Use one exact absolute local file path, up to 1024 characters.')
    path = checked_path(value)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Choose an existing regular file, not a folder.')
    if not 0 < info.st_size <= MAX_ATTACHMENT_BYTES:
        raise ValueError('Choose a non-empty file of at most 16 MiB for this stage.')
    if any(ord(c) < 32 for c in str(path)):
        raise ValueError('The filename contains unsupported control characters.')
    mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    return {'path': str(path), 'name': path.name, 'size_bytes': info.st_size,
        'mime_type': mime, 'kind': 'photo' if mime in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'} else 'document',
        'modified_ns': info.st_mtime_ns}


def attachment_snapshot(value, *, with_bytes=False):
    """Hash/read one stable bounded file; returned bytes never enter model context."""
    details = inspect_attachment(value)
    path = checked_path(details['path'])
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        data = stream.read(MAX_ATTACHMENT_BYTES + 1)
        after = os.fstat(stream.fileno())
    signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if (signature(before) != signature(after) or signature(after) != signature(path.stat())
            or details != inspect_attachment(value) or len(data) != details['size_bytes']
            or len(data) > MAX_ATTACHMENT_BYTES):
        raise ValueError('The file changed while it was being checked. Prepare it again.')
    if details['kind'] == 'photo':
        photo_header = {'image/png': data.startswith(b'\x89PNG\r\n\x1a\n'),
            'image/jpeg': data.startswith(b'\xff\xd8\xff'),
            'image/gif': data.startswith((b'GIF87a', b'GIF89a')),
            'image/webp': data.startswith(b'RIFF') and data[8:12] == b'WEBP'}
        if not photo_header[details['mime_type']]:
            raise ValueError('The photo header does not match its filename type. Choose a valid photo.')
    details['sha256'] = hashlib.sha256(data).hexdigest()
    return (details, data) if with_bytes else details
