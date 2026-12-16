"""Free SearXNG discovery, separate from models and page reading.

One bounded operation, at most two search requests, no retry workers or paid fallbacks.
Dates are search-provider metadata, never independently verified article dates.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import os
import re
import time
from copy import deepcopy
from urllib.parse import urlsplit

import httpx
from core.agent_contracts import within_budget, current_execution
from core.http_fetch import fetch_json
from core.search_recovery import recovery

DEFAULT_SEARCH_URL = 'http://127.0.0.1:8888'
SPECIALISTS = {'papers': ('!arx', 'arxiv.org'), 'repositories': ('!gh', 'github.com')}
USER_PUBLICATION_DOMAINS = ('note.com', 'medium.com', 'substack.com', 'reddit.com', 'x.com')


def source_kind(url):
    parsed = _web_url(url)
    if parsed is None:
        return 'unknown'
    host = parsed.hostname.casefold()
    if any(host == domain or host.endswith('.' + domain) for domain in USER_PUBLICATION_DOMAINS):
        return 'user_post'
    if re.search(r'/press[-_]release|/prnewswire|/businesswire', parsed.path, re.I):
        return 'press_release'
    return 'web_page'  # Unknown credibility, not a certification.


def clean_text(value, limit):
    if not isinstance(value, str):
        return ''
    return ' '.join(unescape(re.sub(r'<[^>]*>', ' ', value)).split())[:limit]


def search_parameters(query, category='auto', language='en', max_age_days=0):
    query = query.strip()
    if not query or len(query) > 500:
        raise ValueError('Search query must contain 1 to 500 characters')
    if re.search(r'(?<!\S)!!?[A-Za-z][\w-]*(?=\s|$)', query):
        raise ValueError('Use the category argument instead of SearXNG engine bangs; engine selection respects provider cooldowns.')
    if category == 'auto':
        category = 'news' if re.search(r'\b(news|headlines)\b', query, re.I) else 'general'
    if category not in {'general', 'news', *SPECIALISTS}:
        raise ValueError('category must be auto, general, news, papers, or repositories')
    if not re.fullmatch(r'[a-z]{2,3}(?:-[A-Za-z]{2,4})?|all', language):
        raise ValueError('Use a language code such as en, ar, es, fr, or all')
    if not 0 <= max_age_days <= 3650:
        raise ValueError('max_age_days must be between 0 and 3650; 0 disables date filtering')
    params = {'q': query, 'format': 'json', 'language': language}
    if category in SPECIALISTS:
        bang, _ = SPECIALISTS[category]
        params['q'] = bang + ' ' + query
    else:
        params['categories'] = category
    # DuckDuckGo News lacks time_range support. Filter its returned dates below;
    # sending time_range=day silently excludes our working news engine.
    return category, params


def _web_url(value):
    if not isinstance(value, str) or len(value) > 1500 or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
            return None
        return parsed
    except ValueError:
        return None


def _published(value):
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)
    except ValueError:
        return None


def normalize_search(data, query, category, max_age_days=0, *, now=None, undated_leads=False):
    if not isinstance(data, dict) or not isinstance(data.get('results'), list):
        raise ValueError('SearXNG returned an invalid results envelope')
    now = now or datetime.now(timezone.utc)
    # Enforce a single positive site restriction even if an upstream ignores it.
    # Complex boolean queries stay with the search engine; don't invent semantics.
    sites = re.findall(r'(?<!\S)site:([\w.-]+)(/[^\s]*)?', query, flags=re.I)
    site = sites[0] if len(sites) == 1 else None
    failures = data.get('unresponsive_engines', [])
    failures = failures if isinstance(failures, list) else []
    failures = [[clean_text(str(part), 100) for part in item[:2]]
                for item in failures[:8] if isinstance(item, (list, tuple))]
    entries, seen = [], set()
    excluded = {'invalid_url': 0, 'domain': 0, 'date': 0}
    candidates = data['results']
    if category == 'news' and not site:
        # Preserve engine ranking within each group. Don't discard user posts:
        # obscure-source research may need them, but they aren't confirmed news.
        candidates = sorted(candidates, key=lambda item: source_kind(item.get('url')) == 'user_post'
                            if isinstance(item, dict) else False)
    for item in candidates:
        if not isinstance(item, dict):
            continue
        url = item.get('url')
        parsed = _web_url(url)
        if parsed is None:
            excluded['invalid_url'] += 1
            continue
        host = parsed.hostname.casefold()
        domain = SPECIALISTS.get(category, ('', ''))[1]
        if domain and host != domain and not host.endswith('.' + domain):
            excluded['domain'] += 1
            continue
        if site:
            domain, path = site
            domain = domain.casefold()
            if (host != domain and not host.endswith('.' + domain)) or (path and not parsed.path.startswith(path)):
                excluded['domain'] += 1
                continue
        date = _published(item.get('publishedDate'))
        if max_age_days and ((date is None and not undated_leads) or
                            (date is not None and (date < now-timedelta(days=max_age_days) or date > now+timedelta(hours=2)))):
            excluded['date'] += 1
            continue
        key = url.rstrip('/')
        if key in seen:
            continue
        seen.add(key)
        engines = item.get('engines', [])
        entries.append({'title': clean_text(item.get('title'), 180), 'url': url,
                        'snippet': clean_text(item.get('content'), 450),
                        'published_date': date.isoformat() if date else None,
                        'source_kind': source_kind(url),
                        'engines': [clean_text(e, 50) for e in engines[:4]] if isinstance(engines, list) else []})
        if undated_leads and date is None:
            entries[-1]['date_status'] = 'unknown; read the source to establish publication and event dates'
        if len(entries) == 5:
            break
    envelope = {'status': 'success' if entries else 'error', 'action': 'web_search',
                'provider': 'searxng', 'query': query, 'category': category,
                'fetched_at': now.isoformat(), 'date_kind': 'search metadata; not independently verified',
                'max_age_days': max_age_days, 'degraded_coverage': bool(failures),
                'failed_engines': failures, 'excluded': excluded,
                'results': entries, 'count': len(entries),
                'reason': ('Search previews only; read sources to verify claims and dates. '
                           'user_post and press_release claims require corroboration; web_page credibility is unknown.') if entries else
                ('No results with usable dates in the requested period; freshness could not be established.'
                 if max_age_days and excluded['date'] else 'No usable search results returned.')}
    return bounded_envelope(envelope)


def bounded_envelope(envelope):
    """Recovery metadata must not push an otherwise valid ledger JSON over its cap."""
    while len(json.dumps(envelope, ensure_ascii=False)) > 5900 and envelope.get('results'):
        envelope['results'].pop()
        envelope['count'] = len(envelope['results'])
    if envelope.get('status') == 'success' and not envelope.get('results'):
        envelope.update(status='error', reason='No usable results fit the evidence size limit.')
    return envelope


async def _recovering_search(endpoint, query, category, params, max_age_days):
    started = time.monotonic()
    async def request(path, values=None, limit=8):
        left = max(0, min(limit, 8 - (time.monotonic() - started)))
        return await within_budget(fetch_json(endpoint + path, 'Jarvis/3.0', params=values,
                                  trust_env=False, follow_redirects=False), left, reserve=6)
    catalog = recovery.catalog(endpoint)
    if catalog is None:
        catalog = recovery.remember_catalog(endpoint, await request('/config', limit=2))
    specialist = {'papers': 'arxiv', 'repositories': 'github'}.get(category)
    selected, avoided, retry = recovery.select(endpoint, catalog, category, specialist)
    attempts, failures = [], []

    async def search_once(mode, names, lead=False):
        values = {**params, 'engines': ','.join(names)}
        if not specialist:
            values['categories'] = mode
        attempts.append({'category': mode, 'engines': names})
        data = await request('/search', values)
        # General engines commonly omit dates even for an exact headline.
        # Keep such hits as leads for a source read, never as dated evidence.
        result = normalize_search(data, query, category, max_age_days,
                                  undated_leads=lead or mode == 'general')
        recovery.observe(endpoint, names, result['failed_engines'])
        failures.extend(row for row in result['failed_engines'] if row not in failures)
        return result

    result = await search_once(category, selected) if selected else {
        'status': 'error', 'action': 'web_search', 'provider': 'searxng', 'results': [], 'count': 0,
        'reason': ('Configured search engines are temporarily cooling down; do not repeat this request. '
                   'Read known sources or change the research approach.') if avoided else
                  'No configured engine is available for this search category.'}
    # A failed news route can use the configured general engines for discovery.
    # Unknown dates are explicitly leads, not claims of freshness. Source-page
    # date/event requirements remain enforced by the research evidence checker.
    if category == 'news' and result['status'] != 'success' and time.monotonic() - started < 6:
        general, skipped, retry_general = recovery.select(endpoint, catalog, 'general')
        avoided = list(dict.fromkeys([*avoided, *skipped]))
        retry = retry or retry_general
        if general:
            try:
                result = await search_once('general', general, lead=True)
                result['reason'] += ' General-search discovery fallback: any unknown dates require a source-page read; do not present these leads as recent events.'
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the first observed failure instead of losing it to a
                # failed optional fallback. No further request is started.
                result['reason'] += ' The single general-search fallback also failed.'
    result['failed_engines'] = failures[:8]
    result['degraded_coverage'] = bool(failures or avoided or (attempts and attempts[-1]['category'] != category))
    result['recovery'] = {'attempts': attempts, 'avoided_engines': avoided[:8], 'retry_after_seconds': retry}
    if avoided:
        result['reason'] += ' Temporarily avoided failing engines: ' + ', '.join(avoided[:8]) + '.'
    return bounded_envelope(result)


async def search_web(query, category='auto', language='en', max_age_days=0):
    execution = current_execution.get()
    key = None
    owns_inflight = False
    try:
        category, params = search_parameters(query, category, language, max_age_days)
        endpoint = os.environ.get('JARVIS_SEARCH_URL', DEFAULT_SEARCH_URL).rstrip('/')
        if not _web_url(endpoint) or urlsplit(endpoint).query or urlsplit(endpoint).fragment:
            raise ValueError('JARVIS_SEARCH_URL must be an HTTP(S) base URL without credentials, query, or fragment')
        key = (endpoint, query.strip(), category, language, max_age_days)
        if execution and key in execution.search_cache:
            result = deepcopy(execution.search_cache[key])
            result['reused_search'] = True
            result['reason'] += ' Already attempted this exact search in this invocation; read its leads or use a different query.'
            return bounded_envelope(result)
        if execution and key in execution.search_inflight:
            return {'status': 'error', 'action': 'web_search', 'provider': 'searxng',
                    'reason': 'This exact search is already in progress; do not start a duplicate request.'}
        unavailable = recovery.service_status(endpoint)
        if unavailable:
            return {'status': 'error', 'action': 'web_search', 'provider': 'searxng',
                    'reason': unavailable + ' Local service is in a short cooldown; no new request was sent.'}
        if execution:
            execution.search_inflight.add(key)
            owns_inflight = True
        result = await within_budget(_recovering_search(endpoint, query.strip(), category, params, max_age_days), 8, reserve=6)
        if execution:
            execution.search_cache[key] = deepcopy(result)
        return result
    except httpx.ConnectError:
        reason = 'Local search is unavailable. Open Docker Desktop, wait for Engine running, then run services/searxng/start.ps1.'
    except (asyncio.TimeoutError, httpx.TimeoutException):
        reason = 'SearXNG search timed out within the research deadline. No retry was started.'
    except httpx.HTTPStatusError as exc:
        reason = f'SearXNG returned HTTP {exc.response.status_code}; check the service and JSON format configuration.'
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
    finally:
        if execution and key and owns_inflight:
            execution.search_inflight.discard(key)
    result = {'status': 'error', 'action': 'web_search', 'provider': 'searxng', 'reason': reason}
    if key:
        # A worker exhausting its own allowance says nothing about service
        # health for another worker. Only back off timeouts with budget left.
        service_timeout = 'timed out' in reason and (not execution or execution.deadline - time.monotonic() > 6)
        if 'Local search is unavailable' in reason or service_timeout:
            recovery.service_failure(endpoint, reason)
        if execution:
            execution.search_cache[key] = deepcopy(result)
    return result
