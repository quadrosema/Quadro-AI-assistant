"""One local Gmail attachment draft. No model, Gmail API, upload or send access."""
import asyncio
import re

from core.agent_contracts import within_budget
from core.local_attachments import attachment_snapshot



def action(goal):
    if not isinstance(goal, str): return None
    # Ignore service names inside paths or dictated email content.
    head = re.split(r'[a-zA-Z]:[\\/]|\b(?:saying|that says|with text)\b|:', goal, maxsplit=1, flags=re.I)[0]
    if re.search(r'\b(?:whatsapp|telegram|slack|discord)\b', head, re.I): return None
    prefix = r'^\s*(?:please\s+)?'
    qualifiers = r'(?:(?:the|my|this|current|gmail|email|draft)\s+)*'
    if re.match(prefix + r'(?:remove|detach|clear)\s+' + qualifiers + r'(?:attachment|attached file)\b', head, re.I): return 'remove'
    if re.match(prefix + r'(?:show|check|verify)\s+' + qualifiers + r'attachment\b', head, re.I): return 'check'
    if re.match(prefix + r'attach\b|'+ prefix + r'add\s+(?:(?:a|the|this)\s+)?(?:file|attachment)\b', head, re.I): return 'add'
    if re.match(prefix + r'(?:replace|change|set)\s+' + qualifiers + r'(?:attachment|attached file)\b', head, re.I): return 'replace'
    return None


def path_from(goal):
    starts = list(re.finditer(r'(?<!\w)[a-zA-Z]:[\\/]|\\\\|(?<!:)//', goal))
    if len(starts) != 1: raise ValueError('one_local_path')
    start = starts[0].start()
    quote = goal[start - 1] if start and goal[start - 1] in '\"\'' else None
    if quote:
        end = goal.find(quote, start)
        if end < 0 or goal[end + 1:].strip().strip('.!?'): raise ValueError('one_local_path')
        value = goal[start:end]
    else: value = goal[start:].strip()
    if not value or len(value) > 1024: raise ValueError('local_path')
    return value


def path_followup(goal):
    return bool(isinstance(goal, str) and not re.match(r'^\s*(?:read|open|play|show|find|search|send|delete|copy|move|rename)\b', goal, re.I)
        and (re.match(r'\s*[\"\']?(?:[a-zA-Z]:[\\/]|\\\\|//)', goal)
        or re.fullmatch(r'[\"\']?[^\r\n<>:|?*]+\.[a-zA-Z0-9]{1,12}[\"\']?', goal.strip())))


def details_text(draft):
    info = draft.get('attachment')
    if not info: return ''
    return ('\n\nAttachment — not uploaded or sent.\n'
        f'File: {info["name"]}\nPath: {info["path"]}\n'
        f'Type (from filename): {info["mime_type"]}\nSize: {info["size_bytes"]} bytes\n'
        'Review the email and attachment, then say “Send it” in a separate message.')


def result_problem(text, code):
    from core.gmail_drafts import outcome
    return outcome(text, code=code, error=True)


async def check(draft):
    if not draft or not draft.get('attachment'): return None
    try:
        current = await within_budget(asyncio.to_thread(attachment_snapshot, draft['attachment']['path']), 12, reserve=2)
        if current != draft['attachment']: raise ValueError('changed')
    except asyncio.CancelledError: raise
    except Exception:
        return result_problem('The Gmail attachment changed, disappeared, or could not be checked. Replace or reattach it before reviewing again. Nothing was uploaded or sent.', 'gmail_attachment_changed')
    return None


async def apply(entry, goal, mode):
    from core.gmail_drafts import outcome, preview, revised
    draft = entry.get('draft')
    if not draft:
        return outcome('Prepare a Gmail email or reply draft in this chat first, then attach a file using its full local path.', code='no_draft')
    prior = draft.get('send_result') or {}
    if prior.get('submitted') or prior.get('outcome_unknown'):
        return outcome('This email was already attempted. Check Gmail Sent and prepare a new draft before changing attachments.', code='attempted_draft')
    draft.update(reviewed_request='', reviewed_signature='')
    if entry.get('pending'):
        return outcome('Finish the email draft and its pending questions before attaching a file.', code='gmail_attachment_draft_incomplete')
    if mode == 'remove':
        clean = dict(draft); clean.pop('attachment', None)
        entry['draft'] = revised(clean)
        entry['attachment_pending'] = None
        return preview(entry['draft'])
    if mode == 'check':
        problem = await check(draft)
        if problem: return problem
        if not draft.get('attachment'):
            return outcome('There is no attachment on this Gmail draft.', code='gmail_no_attachment')
        return preview(draft)
    if draft.get('attachment') and mode == 'add':
        entry['attachment_pending'] = {'mode': 'replace'}
        return outcome('This draft already has one attachment. Use “Replace the attachment with: FULL_PATH” or remove it first. Nothing was uploaded or sent.', code='gmail_attachment_replace_required')
    entry['attachment_pending'] = {'mode': mode}
    try: path = path_from(goal)
    except ValueError:
        return outcome('Give one exact absolute local file path, for example “Attach file to my Gmail draft: D:\\Folder\\file.txt”.', code='gmail_attachment_path_required')
    try:
        details = await within_budget(asyncio.to_thread(attachment_snapshot, path), 12, reserve=2)
    except asyncio.CancelledError: raise
    except Exception:
        return result_problem('The file could not be prepared. Choose an existing non-empty regular local file up to 16 MiB, outside protected credential/system folders. The previous draft was kept; nothing was uploaded or sent.', 'gmail_attachment_invalid')
    entry['draft'] = revised(draft, attachment=details)
    entry['attachment_pending'] = None
    return preview(entry['draft'])
