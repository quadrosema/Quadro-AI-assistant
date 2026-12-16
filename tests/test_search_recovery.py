"""Provider health and request ownership, with real async cancellation paths."""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core import search_adapter as search
from core.agent_contracts import Execution, current_execution, record_evidence
from core.search_recovery import SearchRecovery

CATALOG = {'engines': [
    {'name': 'duckduckgo', 'enabled': True, 'categories': ['general']},
    {'name': 'yahoo', 'enabled': True, 'categories': ['general']},
    {'name': 'duckduckgo news', 'enabled': True, 'categories': ['news']},
    {'name': 'wikipedia', 'enabled': False, 'categories': ['general']},
    {'name': 'arxiv', 'enabled': False, 'categories': ['science']},
]}
HIT = {'url': 'https://example.test/article', 'title': 'Observed headline', 'content': 'A discovery lead'}


@pytest.fixture
def health(monkeypatch):
    clock = [1000.0]
    value = SearchRecovery(lambda: clock[0])
    monkeypatch.setattr(search, 'recovery', value)
    monkeypatch.setenv('JARVIS_SEARCH_URL', 'http://127.0.0.1:8888')
    return value, clock


@pytest.mark.asyncio
async def test_captcha_cooldown_uses_other_configured_engine_then_expires(monkeypatch, health):
    state, clock = health
    requests = []
    async def fetch(url, *args, params=None, **kwargs):
        requests.append((url, params))
        if url.endswith('/config'):
            return CATALOG
        return {'results': [HIT], 'unresponsive_engines':
                [['duckduckgo', 'CAPTCHA']] if len(requests) == 2 else []}
    monkeypatch.setattr(search, 'fetch_json', fetch)
    first = await search.search_web('first query')
    second = await search.search_web('different query')
    assert first['status'] == second['status'] == 'success'
    assert requests[-1][1]['engines'] == 'yahoo'
    assert second['recovery']['avoided_engines'] == ['duckduckgo']
    assert state.select('http://127.0.0.1:8888', state.catalog('http://127.0.0.1:8888'), 'news')[0] == ['duckduckgo news']
    clock[0] += 301
    await search.search_web('third query')
    assert requests[-1][1]['engines'] == 'duckduckgo,yahoo'


@pytest.mark.asyncio
async def test_exact_search_reuse_is_owned_by_invocation_not_future_chats(monkeypatch, health):
    fetch = AsyncMock(side_effect=[CATALOG, {'results': [HIT]}, {'results': [HIT]}])
    monkeypatch.setattr(search, 'fetch_json', fetch)
    owner = current_execution.set(Execution(time.monotonic() + 60, 8))
    try:
        first = await search.search_web('same query')
        first['results'][0]['title'] = 'Caller mutation'
        reused = await search.search_web('same query')
        assert reused['reused_search'] and reused['results'][0]['title'] == HIT['title']
        assert fetch.await_count == 2
    finally:
        current_execution.reset(owner)
    fresh = await search.search_web('same query')
    assert not fresh.get('reused_search') and fetch.await_count == 3


@pytest.mark.asyncio
async def test_all_engines_cooling_down_do_not_start_another_request(monkeypatch, health):
    fetch = AsyncMock(side_effect=[CATALOG, {'results': [], 'unresponsive_engines':
        [['duckduckgo', 'CAPTCHA'], ['yahoo', '429 Too many requests']]}])
    monkeypatch.setattr(search, 'fetch_json', fetch)
    await search.search_web('first')
    result = await search.search_web('second')
    assert result['status'] == 'error' and 'cooling down' in result['reason']
    assert result['recovery']['retry_after_seconds'] > 0 and fetch.await_count == 2


@pytest.mark.asyncio
async def test_news_general_fallback_preserves_query_scope_and_labels_undated_leads(monkeypatch, health):
    values = []
    async def fetch(url, *args, params=None, **kwargs):
        if url.endswith('/config'):
            return CATALOG
        values.append(params)
        if params['categories'] == 'news':
            return {'results': [], 'unresponsive_engines': [['duckduckgo news', 'CAPTCHA']]}
        return {'results': [HIT, {**HIT, 'url': 'https://evil.test/article'},
                            {**HIT, 'url': 'https://example.test/old', 'publishedDate': '2000-01-01'}]}
    monkeypatch.setattr(search, 'fetch_json', fetch)
    result = await search.search_web('site:example.test specific headline', 'news', 'ar', 2)
    assert len(values) == 2 and values[1]['categories'] == 'general'
    assert all(v['q'] == 'site:example.test specific headline' and v['language'] == 'ar' for v in values)
    assert result['count'] == 1 and result['max_age_days'] == 2
    assert result['results'][0]['published_date'] is None
    assert 'unknown' in result['results'][0]['date_status']
    assert result['degraded_coverage'] and 'source-page read' in result['reason']
    assert len(json.dumps(result, ensure_ascii=False)) <= 5900


@pytest.mark.asyncio
async def test_targeted_general_search_keeps_undated_leads_without_claiming_freshness(monkeypatch, health):
    fetch = AsyncMock(side_effect=[CATALOG, {'results': [HIT]}])
    monkeypatch.setattr(search, 'fetch_json', fetch)
    result = await search.search_web('specific reported headline', 'general', 'en', 2)
    assert result['status'] == 'success' and result['max_age_days'] == 2
    assert result['results'][0]['published_date'] is None
    assert 'unknown' in result['results'][0]['date_status']
    assert 'read sources' in result['reason']


@pytest.mark.asyncio
async def test_service_down_has_short_backoff_not_repeated_connections(monkeypatch, health):
    fetch = AsyncMock(side_effect=httpx.ConnectError('refused'))
    monkeypatch.setattr(search, 'fetch_json', fetch)
    first = await search.search_web('first')
    second = await search.search_web('second')
    assert 'Docker Desktop' in first['reason'] and 'short cooldown' in second['reason']
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_duplicate_inflight_request_cannot_clear_original_ownership(monkeypatch, health):
    started, release = asyncio.Event(), asyncio.Event()
    async def fetch(url, *args, **kwargs):
        if url.endswith('/config'):
            return CATALOG
        started.set()
        await release.wait()
        return {'results': [HIT]}
    monkeypatch.setattr(search, 'fetch_json', fetch)
    execution = Execution(time.monotonic() + 60, 8)
    token = current_execution.set(execution)
    task = asyncio.create_task(search.search_web('same'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(2):
            result = await search.search_web('same')
            assert 'already in progress' in result['reason'] and execution.search_inflight
        release.set()
        assert (await task)['status'] == 'success'
        assert not execution.search_inflight
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        current_execution.reset(token)


@pytest.mark.asyncio
async def test_cancellation_does_not_cache_a_false_failure_or_poison_health(monkeypatch, health):
    started, stopped = asyncio.Event(), asyncio.Event()
    async def fetch(url, *args, **kwargs):
        if url.endswith('/config'):
            return CATALOG
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    monkeypatch.setattr(search, 'fetch_json', fetch)
    execution = Execution(time.monotonic() + 60, 8)
    token = current_execution.set(execution)
    task = asyncio.create_task(search.search_web('same'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set() and not execution.search_cache and not execution.search_inflight
        assert health[0].service_status('http://127.0.0.1:8888') is None
    finally:
        current_execution.reset(token)


def test_health_is_endpoint_scoped_and_cannot_enable_disabled_general_engines(health):
    state, _ = health
    catalog = state.remember_catalog('local', CATALOG)
    state.observe('local', ['duckduckgo'], [['yahoo', 'CAPTCHA'], ['duckduckgo', 'CAPTCHA']])
    assert state.select('local', catalog, 'general')[0] == ['yahoo']
    assert state.select('another', catalog, 'general')[0] == ['duckduckgo', 'yahoo']
    assert state.select('local', catalog, 'papers', 'arxiv')[0] == ['arxiv']
    assert 'wikipedia' not in state.select('local', catalog, 'general')[0]


@pytest.mark.asyncio
async def test_worker_deadline_does_not_poison_service_health_for_other_workers(monkeypatch, health):
    fetch = AsyncMock(return_value=CATALOG)
    monkeypatch.setattr(search, 'fetch_json', fetch)
    execution = Execution(time.monotonic(), 8)
    token = current_execution.set(execution)
    try:
        result = await search.search_web('no time left')
        assert result['status'] == 'error'
        assert fetch.await_count == 0
        assert health[0].service_status('http://127.0.0.1:8888') is None
        assert not execution.search_inflight
    finally:
        current_execution.reset(token)


def test_recovery_metadata_keeps_multilingual_json_complete_within_ledger_cap():
    result = search.normalize_search({'results': [
        {**HIT, 'url': f'https://example.test/{i}', 'title': 'مرحبا' * 60, 'content': 'مرحبا' * 150}
        for i in range(5)]}, 'query', 'general')
    result['recovery'] = {'attempts': [{'category': 'general', 'engines': ['x' * 70] * 8}],
                          'avoided_engines': ['y' * 70] * 8, 'retry_after_seconds': 300}
    result['reason'] += ' Temporarily avoided failing engines: ' + ', '.join(['z' * 70] * 8)
    bounded = search.bounded_envelope(result)
    assert len(json.dumps(bounded, ensure_ascii=False)) <= 5900
    assert bounded['count'] == len(bounded['results']) and bounded['results']
    ledger = record_evidence('web_search', 'cap', {}, bounded)
    assert json.loads(ledger.result)['results']


@pytest.mark.asyncio
async def test_blocked_url_reuse_is_exact_and_limited_to_current_invocation(monkeypatch):
    from tools import browser_tools as browser
    page = MagicMock()
    page.set_viewport_size = AsyncMock()
    page.goto = AsyncMock(return_value=MagicMock(status=403))
    page.close = AsyncMock()
    instance = MagicMock()
    instance.new_page = AsyncMock(return_value=page)
    monkeypatch.setattr(browser, '_browser', instance)
    token = current_execution.set(Execution(time.monotonic() + 60, 8))
    try:
        args = {'url': HIT['url']}
        value = await browser.get_page_text.ainvoke(args)
        record_evidence('get_page_text', 'first', args, value)
        again = json.loads(await browser.get_page_text.ainvoke({'url': HIT['url'] + '#section'}))
        assert again['reused_failure'] and instance.new_page.await_count == 1
        await browser.get_page_text.ainvoke({'url': 'https://example.test/other'})
        assert instance.new_page.await_count == 2
    finally:
        current_execution.reset(token)
    await browser.get_page_text.ainvoke({'url': HIT['url']})
    assert instance.new_page.await_count == 3
