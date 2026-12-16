"""Real extraction and stable pagination regressions; no external requests."""
from dataclasses import replace
import json
import time

import pytest

from core.page_reader import PageText, PageStore, extract_page, page_chunk


@pytest.mark.parametrize('wrapper', ['array', 'graph', 'plain'])
def test_jsonld_article_publication_is_extracted_without_using_modification_or_other_entities(wrapper):
    article = {'@type': 'NewsArticle', 'url': 'https://example.test/article',
               'datePublished': '2026-10-24T10:20:00-04:00', 'dateModified': '2026-10-30T12:00:00Z'}
    related = {'@type': 'NewsArticle', 'url': 'https://example.test/other', 'datePublished': '2026-10-29'}
    data = [related, article] if wrapper == 'array' else {'@graph': [related, article]} if wrapper == 'graph' else article
    html = '<html><head><script type="application/ld+json">' + json.dumps(data) + '</script></head><body><article><p>' + 'A useful article paragraph. ' * 20 + '</p></article></body></html>'
    page = extract_page(html, 'https://example.test/article', 'https://example.test/article')
    assert page.publication_date == article['datePublished']
    assert page.publication_date_source == 'jsonld:datePublished'
    assert json.loads(page_chunk(page, 'id'))['publication_date_source'] == 'jsonld:datePublished'


@pytest.mark.parametrize('node', [
    {'@type': 'NewsArticle', 'dateModified': '2026-10-24'},
    {'@type': 'NewsArticle', 'dateCreated': '2026-10-24'},
    {'@type': 'Organization', 'datePublished': '2026-10-24'},
    {'@type': 'NewsArticle', 'url': 'https://unrelated.test/other', 'datePublished': '2026-10-24'},
    {'@type': 'NewsArticle', 'datePublished': 'not a date'},
    {'@type': 'NewsArticle', 'hasPart': {'@type': 'NewsArticle', 'datePublished': '2026-10-24'}},
    {'@graph': [{'@type': 'NewsArticle', 'datePublished': '2026-10-24'},
                {'@type': 'NewsArticle', 'datePublished': '2026-10-23'}]},
])
def test_nonpublication_or_conflicting_jsonld_dates_never_establish_publication(node):
    from lxml.html import fromstring
    from core.page_reader import publication_metadata
    tree = fromstring('<html><script type="application/ld+json">' + json.dumps(node) + '</script></html>')
    assert publication_metadata(tree, 'https://example.test/article') == (None, None)


def test_redirect_alias_diagnostic_names_the_actual_citation_url_without_accepting_alias():
    from core.research_evidence import grounded_findings
    url = 'https://example.test/release/1.2.3/'
    evidence = [{'tool': 'get_page_text', 'status': 'success', 'result': json.dumps({
        'url': url, 'requested_url': 'https://example.test/latest/', 'reason': 'Release 1.2.3 is available.',
        'evidence_id': 'passage_1'})}]
    candidate = {'text': 'Release 1.2.3 is available.', 'url': 'https://example.test/latest/', 'evidence_id': 'passage_1'}
    kept, rejected = grounded_findings({'findings': [candidate]}, evidence)
    assert not kept and f'belongs to URL {url}' in rejected[0]
    assert grounded_findings({'findings': [{**candidate, 'url': url}]}, evidence)[0]


def test_conflicting_publication_clocks_keep_only_agreed_day_not_invented_timestamp():
    from lxml.html import fromstring
    from core.page_reader import publication_metadata
    nodes = [{'@type': 'NewsArticle', 'datePublished': date} for date in
             ['2026-10-24T06:30:00Z', '2026-10-24T12:14:16Z']]
    tree = fromstring('<html><script type="application/ld+json">' + json.dumps(nodes) + '</script></html>')
    assert publication_metadata(tree, 'https://example.test/article') == ('2026-10-24', 'jsonld:datePublished_day_only')


def sample(text):
    return PageText('https://example.test/article', 'https://example.test/article',
                    'Example article', text, '2026-10-05T12:00:00Z')


def test_extraction_keeps_article_multilingual_code_and_removes_navigation():
    page = extract_page('''<html><head><title>Engineering guide</title>
        <meta property="article:published_time" content="2026-10-04T11:00:00Z"></head>
        <body><nav>LOGIN SHOPPING MENU PRIVACY</nav><article><h1>Engineering guide</h1>
        <p>This guide describes a reliable asynchronous reader. Preserve useful
        article text while excluding unrelated navigation and advertisements.</p>
        <p>مرحبا بالعالم. العربية لغة جميلة. Hola, este texto sigue disponible.</p>
        <pre>async def fetch():\n    return "result"</pre>
        <div hidden>HIDDEN SECRET SHOULD NOT APPEAR</div>
        <p>The reader stores a stable snapshot so a continuation returns the next
        section without changing the source or losing the remaining content.</p></article>
        <footer>ADVERTISEMENT COOKIE SETTINGS</footer></body></html>''',
        'https://example.test/article', 'https://example.test/article')
    assert 'العربية' in page.text and 'Hola' in page.text
    assert 'async def fetch' in page.text and 'return "result"' in page.text
    assert 'LOGIN SHOPPING' not in page.text and 'ADVERTISEMENT COOKIE' not in page.text
    assert 'HIDDEN SECRET' not in page.text
    assert page.publication_date == '2026-10-04T11:00:00Z'


def test_date_is_not_inferred_from_url_or_article_mentions():
    page = extract_page('<article><h1>Event</h1><p>This story discusses an event '
                        'on 1 October 2026. That event date is not necessarily '
                        'the publication date of this undated article.</p></article>',
                        'https://example.test/2026/10/01/event', 'https://example.test/2026/10/01/event')
    assert page.publication_date is None


def test_all_chunks_reconstruct_long_page_without_omissions_or_overlap():
    text = ('A paragraph with Arabic مرحبا and code "\\n".\n' * 450) + 'FINAL SECTION'
    page = sample(text)
    chunks, offset = [], 0
    while True:
        encoded = page_chunk(page, 'snapshot', offset)
        assert len(encoded) < 6000
        chunk = json.loads(encoded)
        assert chunk['offset'] == offset
        chunks.append(chunk['reason'])
        if not chunk['has_more']:
            assert chunk['next_offset'] is None
            break
        assert chunk['next_offset'] > offset
        offset = chunk['next_offset']
    assert ''.join(chunks) == text
    assert len(chunks) > 1


def test_phrase_jump_finds_later_section_without_casefold_offset_shift():
    text = ('Earlier section. ' * 500) + 'Straße before UNIQUE Section.\nUseful later evidence.'
    result = json.loads(page_chunk(sample(text), 'id', query='unique section'))
    assert result['offset'] > 4000
    assert result['match_offset'] == text.index('UNIQUE Section')
    assert 'Useful later evidence' in result['reason']
    with pytest.raises(ValueError, match='not found'):
        page_chunk(sample(text), 'id', query='nonexistent phrase')


def test_heading_index_can_jump_to_unread_section_without_claiming_its_content():
    text = '# Start\n' + ('Background paragraph. ' * 350) + '\n## العربية and later evidence\nImportant later finding.'
    page = sample(text)
    first = json.loads(page_chunk(page, 'snapshot'))
    target = first['sections'][1]
    assert 'Important later finding' not in first['reason']
    assert target['offset'] > first['end_offset']
    later = json.loads(page_chunk(page, 'snapshot', target['offset']))
    assert later['reason'].startswith('## العربية') and 'Important later finding' in later['reason']
    assert 'sections' not in later and len(page_chunk(page, 'snapshot')) <= 5900


def test_literal_phrase_jump_matches_visible_markdown_escaped_names():
    text = 'Intro. ' * 700 + 'If *return\\_exceptions* is False, other tasks continue.'
    result = json.loads(page_chunk(sample(text), 'snapshot', query='return_exceptions'))
    assert result['match_offset'] == text.index('return\\_exceptions')
    assert result['offset'] > 4000 and 'other tasks continue' in result['reason']
    with pytest.raises(ValueError, match='not found'):
        page_chunk(sample(text), 'snapshot', query='return exceptions')


def test_snapshots_reject_wrong_request_wrong_url_and_evicted_or_expired_ids(monkeypatch):
    clock = [time.monotonic()]
    monkeypatch.setattr('core.page_reader.time.monotonic', lambda: clock[0])
    owner, other = object(), object()
    store = PageStore(max_pages=1, ttl=5)
    first = store.put(sample('Original version'), owner)
    assert store.get(first, 'https://example.test/article', owner).text == 'Original version'
    with pytest.raises(ValueError, match='another request'):
        store.get(first, 'https://example.test/article', other)
    with pytest.raises(ValueError, match='different URL'):
        store.get(first, 'https://example.test/unrelated', owner)
    second = store.put(sample('New version'), owner)
    with pytest.raises(ValueError, match='expired'):
        store.get(first, 'https://example.test/article', owner)
    clock[0] += 6
    with pytest.raises(ValueError, match='expired'):
        store.get(second, 'https://example.test/article', owner)


def test_invalid_offsets_and_oversized_escaped_payload_remain_bounded():
    page = sample('"\\\n' * 10000)
    result = page_chunk(page, 'id')
    assert len(result) <= 5900 and json.loads(result)['next_offset'] < 4000
    for offset in (-1, len(page.text)):
        with pytest.raises(ValueError, match='outside'):
            page_chunk(page, 'id', offset)
    clipped = replace(sample('Readable text'), content_clipped=True)
    assert json.loads(page_chunk(clipped, 'id'))['content_clipped'] is True


@pytest.mark.asyncio
async def test_missing_phrase_can_recover_same_snapshot_without_refetch(monkeypatch):
    from unittest.mock import MagicMock, AsyncMock
    from types import SimpleNamespace
    from tools import browser_tools
    page = MagicMock()
    page.set_viewport_size = AsyncMock()
    page.goto = AsyncMock(return_value=SimpleNamespace(status=200))
    page.inner_text = AsyncMock(return_value='A useful reference about TaskGroup behavior.')
    page.content = AsyncMock(return_value='<article><h1>TaskGroup reference</h1>'
        '<p>This document explains TaskGroup behavior and why stable snapshots '
        'let readers find another passage without downloading a page again.</p></article>')
    page.url = 'https://example.test/article'
    page.close = AsyncMock()
    browser = MagicMock(); browser.new_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser_tools, '_browser', browser)
    monkeypatch.setattr(browser_tools, '_page_store', PageStore())
    missing = json.loads(await browser_tools.get_page_text.ainvoke(
        {'url': page.url, 'query': 'TaskGroup exception'}))
    assert missing['status'] == 'error' and missing['page_id'] and 'reason' in missing
    recovered = json.loads(await browser_tools.get_page_text.ainvoke(
        {'url': page.url, 'page_id': missing['page_id'], 'query': 'TaskGroup'}))
    assert recovered['status'] == 'success' and 'TaskGroup behavior' in recovered['reason']
    browser.new_page.assert_awaited_once()
    page.close.assert_awaited_once()
