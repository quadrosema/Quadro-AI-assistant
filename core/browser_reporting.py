"""Repair quoted browser excerpts only when grounded in actual observed page text."""
import json
import re

_JSON_QUOTE = re.compile(r'"(?:[^"\\]|\\.)*"')


def readable_browser_quotes(text, results):
    if text.lstrip().startswith(('{', '[')):
        return text  # Structured output is data; decoding would change its syntax.
    pages = []
    for result in results:
        for entry in result.get('evidence', []):
            if entry.get('status') != 'success' or not entry.get('tool', '').startswith('browser_'):
                continue
            try:
                payload = json.loads(entry.get('result', ''))
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict) and isinstance(payload.get('text'), str):
                pages.append(payload['text'])
    if not pages:
        return text

    def replace(match):
        quoted = match.group()
        if r'\n' not in quoted:
            return quoted
        try:
            decoded = json.loads(quoted)
        except ValueError:
            return quoted
        # Never globally unescape prose, paths, code or a user's literal backslashes.
        # Decode only a quote that is an exact substring of an observed browser page.
        if '\n' in decoded and any(decoded in page for page in pages):
            return '"' + decoded + '"'
        return quoted

    # Preserve fenced/inline code, including deliberate JSON-encoding examples.
    parts = re.split(r'(```[\s\S]*?```|`[^`\n]*`)', text)
    return ''.join(part if index % 2 else _JSON_QUOTE.sub(replace, part)
                   for index, part in enumerate(parts))
