"""Bounded local snapshots for reviewed attachments. Never uploads or sends."""
import re

from core.local_attachments import MAX_ATTACHMENT_BYTES, inspect_attachment, attachment_snapshot

ATTACHMENT_SEND_DISABLED = 'Attachment sending is not enabled yet. The file stays on this PC; nothing was uploaded or sent.'
MAX_CAPTION_CHARS = 1000


def path_in_request(path, goal):
    normalized = path.casefold().replace('/', '\\')
    return bool(normalized and re.search(r'(?<![\w\\/.:-])' + re.escape(normalized)
        + r'(?![\w\\/.-])', goal.casefold().replace('/', '\\')))


def attachment_requested(goal):
    # A dictated text body that merely mentions a file is still a text draft.
    intent = re.split(r'\b(?:saying|with\s+(?:the\s+)?caption|caption\s*:)', goal, maxsplit=1, flags=re.I)[0]
    return bool(re.search(r'\bwhatsapp\b', intent, re.I)
        and re.search(r'\b(?:prepare|draft|attach|send)\b', intent, re.I)
        and (re.search(r'\b(?:file|photo|image|document|attachment)\b', intent, re.I)
             or re.search(r'[a-z]:[\\/]', intent, re.I)))


