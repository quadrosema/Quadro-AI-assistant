"""Reference links and speech text without Qt, audio, or model dependencies."""
import re
from urllib.parse import urlsplit

_MARKDOWN_LINK = re.compile(r'\[([^\]\n]*)\]\((https?://[^\s]+?)\)(?=\s|[.,;!?]|$)')
_URL = re.compile(r'https?://[^\s<>"`]+')


def web_reference(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
                and not parsed.username and not parsed.password
                and not any(c.isspace() for c in url))
    except ValueError:
        return False


def reference_parts(text):
    """Visible text plus ordered source URLs; raw stored/copy text stays intact."""
    urls = []
    def add(url):
        if web_reference(url) and url not in urls:
            urls.append(url)
    def markdown(match):
        label, url = match.groups()
        add(url)
        return '' if label.casefold().strip() in {'here', 'source', 'sources'} else label
    visible = _MARKDOWN_LINK.sub(markdown, text)
    def bare(match):
        original = match.group()
        url = original.rstrip('.,;!?')
        while url.endswith(')') and url.count(')') > url.count('('):
            url = url[:-1]
        add(url)
        return original[len(url):]
    visible = _URL.sub(bare, visible)
    visible = re.sub(r'(?im)^\s*(?:sources?|pages read|references)\s*:\s*$', '', visible)
    visible = re.sub(r'(?i)\bsource\s*:\s*(?=$|\n)', '', visible)
    visible = re.sub(r'[ \t]+([.,;!?])', r'\1', visible)
    visible = re.sub(r'[ \t]+\n', '\n', visible)
    visible = re.sub(r'\n{3,}', '\n\n', visible)
    return visible.strip(), urls


def spoken_text(text):
    """Speak the answer and uncertainty, never URLs or appended evidence lists.

    Does not impose a global word cap: explicit detailed answers still work.
    """
    text = re.sub(r'<scratchpad>.*?</scratchpad>', '', text, flags=re.DOTALL)
    # Compatibility with old stored report format. Preserve independent actions
    # following the references instead of dropping everything after the heading.
    lines, references = [], False
    for line in text.splitlines():
        if re.match(r'^\s*(?:(?:Sources?|References)\s*:|Search previews\b.*:\s*$|(?:Pages read|Search sources|Pages opened)\b.*:\s*$)', line, re.I):
            references = True
            continue
        if references:
            if re.match(r'^\s*(?:I (?:have )?opened|Notepad (?:is|opened)|(?:The )?application (?:is|opened))\b', line, re.I):
                references = False
            else:
                continue
        lines.append(line)
    text, _ = reference_parts('\n'.join(lines))
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\[([^\]]*)\]', r'\1', text)
    text = text.replace('**', '').replace('`', '')
    text = re.sub(r'(?m)^\s*[*#•]\s*', '', text)
    return re.sub(r'\s+', ' ', text).strip()
