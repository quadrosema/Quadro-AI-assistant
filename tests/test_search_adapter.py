import asyncio
from datetime import datetime, timezone
import json

import httpx
import pytest

from core import search_adapter as search, http_fetch
from core.agent_contracts import record_evidence
from core.research_report import research_report, research_evidence_report

NOW = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def reset_search_health():
    search.recovery.reset()
    yield
    search.recovery.reset()


def hit(url='https://example.test/story', date=None, **changes):
    return {'url': url, 'title': '<b>Useful result</b>', 'content': 'A &amp; B مرحبا',
            'publishedDate': date, 'engines': ['duckduckgo'], **changes}


@pytest.mark.parametrize('category,query,expected', [
    ('auto', 'latest AI news', {'categories': 'news'}),
    ('auto', 'Python TaskGroup', {'categories': 'general'}),
    ('general', 'news API docs', {'categories': 'general'}),
    ('papers', '"retrieval augmented generation"', {'q': '!arx "retrieval augmented generation"'}),
    ('repositories', 'searxng in:name', {'q': '!gh searxng in:name'}),
])
def test_categories_preserve_precise_queries_and_never_exclude_news_engine(category, query, expected):
    mode, params = search.search_parameters(query, category, 'ar', 2)
    assert all(params[k] == v for k, v in expected.items())
    assert params['format'] == 'json' and params['language'] == 'ar'
    assert 'time_range' not in params
    if category in search.SPECIALISTS:
        assert 'categories' not in params


@pytest.mark.parametrize('args', [('',), ('x'*501,), ('test', 'wrong'),
    ('test', 'general', '!gh'), ('test', 'news', 'en', -1)])
def test_invalid_arguments_never_start_search(args):
    with pytest.raises(ValueError):
        search.search_parameters(*args)


def test_domain_restriction_deduplication_unsafe_urls_and_untrusted_markup():
    payload = {'results': [hit('https://docs.python.org/3/library/asyncio-task.html'),
                          hit('https://docs.python.org/3/library/asyncio-task.html#section'),
                          hit('https://docs.python.org/3/library/asyncio-task.html'),
                          hit('https://docs.python.org.evil.test/3/'), hit('file:///secret'),
                          hit('https://user:pass@docs.python.org/3/'), hit('https://docs.python.org/2/')]}
    result = search.normalize_search(payload, 'site:docs.python.org/3/ TaskGroup', 'general', now=NOW)
    assert result['status'] == 'success' and result['count'] == 2
    assert result['excluded'] == {'invalid_url': 2, 'domain': 2, 'date': 0}
    assert result['results'][0]['title'] == 'Useful result'
    assert result['results'][0]['snippet'] == 'A & B مرحبا'


def test_recent_filter_rejects_old_future_unknown_and_malformed_dates():
    dates = ['2026-10-05T10:00:00Z', '2026-10-04T10:00:00+02:00',
             '2026-09-01T00:00:00Z', '2026-10-06T00:00:00Z', None, 'yesterday']
    payload = {'results': [hit(f'https://example.test/{n}', date) for n, date in enumerate(dates)],
               'unresponsive_engines': [['yahoo', 'CAPTCHA']]}
    result = search.normalize_search(payload, 'AI news', 'news', 2, now=NOW)
    assert result['count'] == 2 and result['degraded_coverage']
    assert result['excluded']['date'] == 4
    assert result['results'][1]['published_date'] == '2026-10-04T08:00:00+00:00'
    assert 'not independently verified' in result['date_kind']


def test_date_filter_failure_does_not_claim_no_events_exist():
    result = search.normalize_search({'results': [hit()]}, 'AI news', 'news', 2, now=NOW)
    assert result['status'] == 'error' and 'freshness' in result['reason']


def test_specialist_scope_does_not_admit_general_results():
    result = search.normalize_search({'results': [hit(), hit('https://arxiv.org/abs/2506.06962')]},
                                     'retrieval', 'papers', now=NOW)
    assert result['count'] == 1 and result['excluded']['domain'] == 1


def test_news_retains_but_deprioritizes_user_posts_without_claiming_other_sources_are_verified():
    data = {'results': [hit('https://note.com/author/post'), hit('https://example.test/news'),
                        hit('https://example.test/press-release/story')]}
    result = search.normalize_search(data, 'AI', 'news', now=NOW)
    assert [r['source_kind'] for r in result['results']] == ['web_page', 'press_release', 'user_post']
    assert 'credibility is unknown' in result['reason']
    targeted = search.normalize_search(data, 'site:note.com AI', 'news', now=NOW)
    assert targeted['count'] == 1 and targeted['results'][0]['source_kind'] == 'user_post'


def test_complete_multilingual_json_survives_evidence_cap_and_report_pipeline():
    result = search.normalize_search({'results': [hit(f'https://example.test/{n}',
                '2026-10-05T00:00:00Z', content='مرحبا "hello" \\ world '*300) for n in range(10)],
                'unresponsive_engines': [['yahoo', 'CAPTCHA']]}, 'AI news', 'news', now=NOW)
    value = json.dumps(result, ensure_ascii=False)
    assert len(value) <= 5900 and result['count'] <= 5
    evidence = record_evidence('web_search', 'search', {}, value)
    assert json.loads(evidence.result)['results'] and evidence.source_urls
    report = research_report({'summary': 'Search previews only.', 'evidence': [evidence.model_dump()]})
    assert evidence.source_urls[0] in report and 'Unverified search previews' in report
    assert 'coverage was reduced' in report and 'dates are not confirmed' in report
    full = research_evidence_report({'summary': 'Search previews only.', 'evidence': [evidence.model_dump()]})
    assert 'Search date:' in full  # Metadata remains in the evidence view, not spoken paperwork.


@pytest.mark.asyncio
async def test_real_http_client_passes_encoded_query_and_bypasses_environment_proxy(monkeypatch):
    requests, options = [], []
    def serve(req):
        requests.append(req)
        if req.url.path == '/config':
            return httpx.Response(200, json={'engines': [
                {'name': 'yahoo', 'enabled': True, 'categories': ['general']}]})
        return httpx.Response(200, json={'results': [hit()]})
    real_client = httpx.AsyncClient
    def client(**kw):
        options.append(kw)
        return real_client(transport=httpx.MockTransport(serve), **kw)
    monkeypatch.setattr(http_fetch.httpx, 'AsyncClient', client)
    monkeypatch.setenv('JARVIS_SEARCH_URL', 'http://127.0.0.1:8888/')
    result = await search.search_web('site:example.test "A & B"', 'general', 'es')
    assert result['status'] == 'success' and len(requests) == 2
    assert requests[1].url.params['q'] == 'site:example.test "A & B"'
    assert requests[1].url.params['language'] == 'es'
    assert requests[1].url.params['engines'] == 'yahoo'
    assert options[0]['trust_env'] is False and options[0]['follow_redirects'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('error,phrase', [(httpx.ConnectError('refused'), 'Docker Desktop'),
    (asyncio.TimeoutError(), 'No retry'), (ValueError('bad JSON'), 'bad JSON')])
async def test_service_failure_is_actionable_without_fallback_or_retries(monkeypatch, error, phrase):
    calls = []
    async def fail(*args, **kwargs):
        calls.append(args)
        raise error
    monkeypatch.setattr(search, 'fetch_json', fail)
    result = await search.search_web('TaskGroup')
    assert result['status'] == 'error' and phrase in result['reason'] and len(calls) == 1


@pytest.mark.parametrize('data', [[], {}, {'results': 'not a list'}])
def test_malformed_service_response_rejected(data):
    with pytest.raises(ValueError):
        search.normalize_search(data, 'test', 'general', now=NOW)
