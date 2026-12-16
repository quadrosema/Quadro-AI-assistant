"""Explicit, bounded handoffs between checked services. No sending capability.

The first supported workflow summarizes one selected Gmail PDF/text attachment
and prepares a local WhatsApp draft addressed by the human. Document/model text
is payload only; it is never interpreted as another tool request.
"""
import asyncio
from collections import OrderedDict
import copy
import re
import threading
import time

from core.agent_contracts import within_budget
from core.gmail_reading import request_text
from core.gmail_attachment_reader import gmail_attachment_reader
from core.whatsapp_drafts import whatsapp_drafts, draft_reply, valid_text
from core.whatsapp_lookup import valid_name


def requested(goal):
    goal = request_text(goal)
    return bool(isinstance(goal, str) and re.match(r'^(?:please\s+)?(?:read|summari[sz]e)\b', goal, re.I)
        and all(re.search(pattern, goal, re.I) for pattern in
            (r'\bgmail\b', r'\battachment\b', r'\bsummari[sz]e\b', r'\bdraft\b', r'\bwhatsapp\b')))


def parse(goal):
    text = request_text(goal)
    match = re.fullmatch(r'(?:please\s+)?(?:summari[sz]e\s+Gmail\s+attachment\s*#?\s*(\d{1,2})'
        r'|read\s+Gmail\s+attachment\s*#?\s*(\d{1,2})\s*,?\s*(?:and\s+)?summari[sz]e\s+it\s*,?)'
        r'\s*(?:,\s*)?and\s+(?:(?:prepare|create|make)\s+)?draft\s+(?:a\s+)?WhatsApp\s+message\s+to\s+(.+?)'
        r'\s+(?:using|with)\s+(?:the|that|its)\s+summary[.!]?'
        r'(?:\s+do\s+not\s+send(?:\s+it)?[.!]?)?\s*', text, re.I)
    if not match: return None
    number, recipient = int(match[1] or match[2]), match[3].strip()
    if recipient[:1] in {'"', '“'} and recipient[-1:] in {'"', '”'}: recipient = recipient[1:-1].strip()
    if not 1 <= number <= 20 or not valid_name(recipient): return None
    # A recipient is a name only, not additional workflow instructions.
    if re.search(r'\b(?:and|then)\s+(?:send|delete|open|upload|attach|read|draft)\b|[\r\n]', recipient, re.I): return None
    return number, recipient


def result(code, display, *, verified=False, requested=False):
    return {'operation': 'gmail_workflow', 'status': 'success' if verified else 'requested' if requested else 'error',
        'verified': verified, 'draft_only': True, 'local_only': True, 'sending_enabled': False,
        'background': True, 'code': code, 'display': display}


class ServiceWorkflows:
    def __init__(self, reader=gmail_attachment_reader, drafts=whatsapp_drafts, *, now=time.monotonic):
        self.reader, self.drafts, self.now = reader, drafts, now
        self.entries, self.lock = OrderedDict(), threading.Lock()

    def mark_reviewed(self, owner, request_id, display):
        """Only a checked runtime-rendered preview can review this exact version."""
        with self.lock:
            entry = self.entries.get(owner)
            if (not entry or entry.get('busy') or entry['expires'] <= self.now()
                    or entry['request_id'] != request_id
                    or entry.get('result', {}).get('code') != 'summary_draft_ready'
                    or entry['result'].get('display') != display or not entry.get('draft_version')):
                return
            preview_id, revision = entry['draft_version']
        self.drafts.mark_reviewed(owner, revision, request_id, preview_id)

    async def run(self, *, owner, goal, request_id):
        if not owner or not request_id or not requested(goal) or len(goal) > 4000:
            return result('not_requested', 'Ask directly to summarize a Gmail attachment and prepare a WhatsApp draft.')
        self.drafts.pause_followup(owner, invalidate_review=True)
        command = parse(goal)
        if command is None:
            return result('workflow_wording', 'Use: Summarize Gmail attachment 1 and draft a WhatsApp message to NAME using the summary. Do not send it.', requested=True)
        with self.lock:
            for key in list(self.entries):
                if not self.entries[key].get('busy') and self.entries[key]['expires'] <= self.now(): self.entries.pop(key)
            old = self.entries.get(owner)
            if old and old.get('busy'): return result('busy', 'An attachment-summary draft is still being prepared in this chat.')
            if old and old['request_id'] == request_id: return copy.deepcopy(old['result'])
            if owner not in self.entries and len(self.entries) >= 64:
                removable = next((key for key, entry in self.entries.items() if not entry.get('busy')), None)
                if removable is None: return result('busy', 'Summary drafting is busy. Try again shortly.')
                self.entries.pop(removable)
            entry = {'busy': True, 'request_id': request_id, 'expires': self.now() + 600}
            self.entries[owner] = entry
        public, cancelled = None, threading.Event()
        try:
            number, recipient = command
            reads = self.reader.downloads.reads
            selected = reads.attachment_selection(owner)
            if not selected:
                public = result('choose_email', 'Which Gmail email? Search and select it in this chat, list its attachments, then repeat the summary-draft request.', requested=True)
                return public
            version = self.drafts.version(owner)
            # Only the human's numbered source is translated into this fixed
            # internal read instruction. Recipient text never reaches the model.
            source = await self.reader.run(owner=owner, goal=f'Summarize Gmail attachment {number}', include_handoff=True)
            summary = source.pop('_summary', None)
            if (not source.get('verified') or source.get('code') != 'attachment_answered'
                    or not valid_text(summary) or len(summary) > 1100
                    or summary == 'I could not find that information in the extracted attachment text.'):
                public = result(source.get('code', 'summary_unavailable'),
                    source.get('display', 'A supported attachment summary could not be generated.')
                    + '\nNo WhatsApp draft was created or replaced; nothing was sent.', requested=bool(source.get('clarification_required')))
                return public
            text = ('Partial attachment summary:\n' if source.get('partial') else '') + summary
            check = lambda: reads.attachment_selection(owner) == selected
            prepared = await within_budget(asyncio.to_thread(self.drafts.prepare_named, owner=owner,
                recipient=recipient, text=text, request_id=request_id, expected_version=version,
                cancelled=cancelled, still_current=check), 13, reserve=2)
            if prepared.get('stage') in {'ready', 'recipient'} and prepared.get('status') in {'success', 'requested'}:
                # WhatsApp becomes the active referent. Gmail's old numbered list
                # must not capture a subsequent "show my draft" or name choice.
                reads.forget(owner)
                self.reader.downloads.observe(owner, 'WhatsApp draft')
            public = result('summary_draft_ready' if prepared.get('verified') else prepared.get('code', 'choose_recipient'),
                draft_reply(prepared), verified=bool(prepared.get('verified')),
                requested=bool(prepared.get('clarification_required')))
            if prepared.get('verified') and prepared.get('stage') == 'ready':
                entry['draft_version'] = (prepared['draft']['preview_id'], prepared['draft']['revision'])
            return public
        except asyncio.CancelledError: raise
        except Exception:
            public = result('workflow_unavailable', 'The attachment-summary draft could not be completed. Check your local WhatsApp draft before retrying; nothing was sent.')
            return public
        finally:
            cancelled.set()
            with self.lock:
                if public is None: self.entries.pop(owner, None)
                else: entry.update(busy=False, result=copy.deepcopy(public), expires=self.now() + 600)


service_workflows = ServiceWorkflows()
