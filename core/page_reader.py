"""Local main-text extraction and bounded, invocation-scoped page snapshots."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import time
from uuid import uuid4
from urllib.parse import urlsplit, urldefrag

from core.research_dates import parse_date

MAX_HTML_CHARS = 2_000_000
MAX_TEXT_CHARS = 200_000
CHUNK_CHARS = 4_000


@dataclass(frozen=True)
class PageText:
    requested_url: str
    url: str
    title: str
    text: str
    fetched_at: str
    content_clipped: bool = False
    publication_date: str | None = None
    publication_date_source: str | None = None


def publication_metadata(tree, page_url):
    """Explicit publication fields only; never dateModified, URL dates or fetch time."""
    keys = {'article:published_time', 'pubdate', 'datepublished', 'dc.date.issued', 'dcterms.issued'}
    for meta in tree.xpath('//meta'):
        names = {meta.get(k, '').casefold() for k in ('property', 'name', 'itemprop')}
        value = meta.get('content')
        if names & keys and parse_date(value):
            return value, 'meta:' + sorted(names & keys)[0]

    def identity(url):
        try:
            parsed = urlsplit(urldefrag(url)[0])
            return (parsed.netloc.casefold(), parsed.path.rstrip('/'), parsed.query)
        except (TypeError, ValueError):
            return None

    matching, unscoped = set(), set()
    article_types = {'Article', 'NewsArticle', 'BlogPosting', 'Report', 'ScholarlyArticle', 'TechArticle'}
    def visit(node, depth=0):
        if depth > 8:
            return
        if isinstance(node, list):
            for item in node[:100]:
                visit(item, depth+1)
        elif isinstance(node, dict):
            types = node.get('@type', [])
            types = [types] if isinstance(types, str) else types if isinstance(types, list) else []
            if any(isinstance(t, str) and t.rsplit('/', 1)[-1] in article_types for t in types):
                value = node.get('datePublished')
                entity = node.get('mainEntityOfPage')
                entity = entity.get('@id') if isinstance(entity, dict) else entity
                urls = [u for u in (node.get('url'), entity) if isinstance(u, str)]
                if parse_date(value):
                    if urls and any(identity(u) == identity(page_url) for u in urls):
                        matching.add(value)
                    elif not urls:
                        unscoped.add(value)
            # Only document roots, graph nodes and main entities. Never dates
            # in recommendation lists, publisher profiles or related articles.
            for key in ('@graph', 'mainEntity'):
                if key in node:
                    visit(node[key], depth+1)
    for raw in tree.xpath('//script[@type="application/ld+json"]/text()')[:16]:
        if len(raw) > 100_000:
            continue
        try:
            visit(json.loads(raw))
        except (ValueError, RecursionError):
            continue
    values = matching or unscoped
    if len(values) == 1:
        return next(iter(values)), 'jsonld:datePublished'
    if values:
        # Multiple article blocks can disagree about clock time while agreeing
        # on the publisher's calendar day. Preserve only that common precision;
        # disagreement about the day/zone remains unresolved.
        dates = [parse_date(value) for value in values]
        if len({date.date() for date in dates}) == 1 and len({date.utcoffset() for date in dates}) == 1:
            return dates[0].date().isoformat(), 'jsonld:datePublished_day_only'
    return None, None


def extract_page(html, requested_url, final_url):
    """Extract already-rendered HTML locally; never fetch or guess article dates."""
    if len(html) > MAX_HTML_CHARS:
        raise ValueError('Page HTML exceeds the local extraction size limit')
    from trafilatura import extract
    from lxml.html import fromstring

    text = extract(html, url=final_url, output_format='markdown', fast=True,
                   include_comments=False, include_tables=True,
                   prune_xpath=['//nav', '//aside', '//footer', '//script', '//style',
                                '//template', '//*[@hidden or @aria-hidden="true"]',
                                '//*[contains(translate(@style," ",""),"display:none") '
                                'or contains(translate(@style," ",""),"visibility:hidden")]'])
    if not text or not text.strip():
        raise ValueError('No main page text could be extracted; contents are unavailable')
    tree = fromstring(html)
    title = ' '.join(tree.xpath('string(//title)').split())[:200]
    publication, publication_source = publication_metadata(tree, final_url)
    text = text.strip()
    return PageText(requested_url, final_url, title, text[:MAX_TEXT_CHARS],
                    datetime.now(timezone.utc).isoformat(), len(text) > MAX_TEXT_CHARS,
                    publication, publication_source)


class PageStore:
    """No disk persistence. Readers must explicitly identify their snapshot."""
    def __init__(self, max_pages=16, ttl=300):
        self.max_pages = max_pages
        self.ttl = ttl
        self._pages = OrderedDict()

    def _expire(self):
        now = time.monotonic()
        for key, (created, _, _) in list(self._pages.items()):
            if now - created >= self.ttl:
                del self._pages[key]

    def put(self, page, owner=None):
        self._expire()
        page_id = uuid4().hex
        self._pages[page_id] = (time.monotonic(), owner, page)
        while len(self._pages) > self.max_pages:
            self._pages.popitem(last=False)
        return page_id

    def get(self, page_id, url, owner=None):
        self._expire()
        entry = self._pages.get(page_id)
        if entry is None or entry[1] is not owner:
            raise ValueError('Page snapshot expired or belongs to another request; read the URL again without page_id')
        page = entry[2]
        if url not in {page.requested_url, page.url}:
            raise ValueError('page_id belongs to a different URL')
        return page

    def clear(self):
        self._pages.clear()


def page_chunk(page, page_id, offset=0, query=''):
    """Character offsets refer to one stable extracted-text snapshot."""
    if offset < 0 or offset >= len(page.text):
        raise ValueError('Offset is outside the extracted page text')
    if len(query) > 240:
        raise ValueError('Use a phrase of at most 240 characters')
    include_sections = offset == 0
    match_offset = None
    if query:
        # Match visible punctuation even when the Markdown extractor escapes it.
        # Still a literal phrase: no stemming, keyword expansion, or fuzzy search.
        pattern = ''.join((r'\\?' if char in '_*[]()#-.!' else '') + re.escape(char) for char in query)
        match = re.search(pattern, page.text[offset:], flags=re.IGNORECASE)
        if not match:
            raise ValueError('Requested phrase was not found in the remaining extracted page text')
        match_offset = offset + match.start()
        offset = max(offset, match_offset - 200)
    end = min(offset + CHUNK_CHARS, len(page.text))
    payload = {
        'status': 'success', 'action': 'get_page_text', 'url': page.url,
        'requested_url': page.requested_url, 'title': page.title,
        'page_id': page_id, 'fetched_at': page.fetched_at,
        'extraction': 'trafilatura_main_text', 'content_clipped': page.content_clipped,
        'publication_date': page.publication_date,
        'publication_date_source': page.publication_date_source,
        'date_kind': 'publisher_metadata_unverified' if page.publication_date else None,
        'total_chars': len(page.text), 'offset': offset, 'match_offset': match_offset,
    }
    if include_sections:
        # Navigation hints only, not evidence that these unread sections were read.
        sections = []
        for match in re.finditer(r'^#{1,6}\s+([^\n]+)', page.text, flags=re.MULTILINE):
            sections.append({'heading': match.group(1)[:120], 'offset': match.start()})
            if len(sections) == 24:
                break
        payload['sections'] = sections
    # Keep the complete JSON below the evidence ledger's 6,000-character cap,
    # including escaped code and multilingual content. Never clip JSON blindly.
    while True:
        payload.update(end_offset=end, has_more=end < len(page.text),
                       next_offset=end if end < len(page.text) else None,
                       reason=page.text[offset:end])
        serialized = json.dumps(payload, ensure_ascii=False)
        if len(serialized) <= 5900:
            return serialized
        end -= max(1, (len(serialized) - 5900) // 2)
        if end <= offset:
            raise ValueError('Page metadata is too large to return a readable excerpt')
