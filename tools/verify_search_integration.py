"""Verify Jarvis's real SearXNG tool and reader; --model also uses Gemini.

No GUI, desktop actions, memory writes, or vault archiving. Checks are small
execution/relevance probes, not independent verification of every source claim.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify(use_model=False):
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
    from tools import browser_tools as tools
    from core.agent_contracts import record_evidence
    from core.research_report import research_report

    records, checks = [], {}
    async def search(label, **args):
        started = time.monotonic()
        result = json.loads(await tools.web_search.ainvoke(args))
        records.append({'label': label, 'seconds': round(time.monotonic()-started, 3), 'result': result})
        print(f"{label}: {result['status']}; {result.get('count', 0)} results in {records[-1]['seconds']}s", flush=True)
        return result

    general = await search('Official Python documentation', query='site:docs.python.org asyncio TaskGroup', category='general')
    checks['general_domain'] = general['status'] == 'success' and all(
        'docs.python.org' == urlsplit(r['url']).hostname
        for r in general.get('results', []))
    news = await search('Recent AI news', query='artificial intelligence', category='news', max_age_days=2)
    checks['recent_news'] = news['status'] == 'success' and all(r['published_date'] for r in news.get('results', []))
    papers = await search('arXiv papers', query='"retrieval augmented generation"', category='papers')
    checks['paper_scope'] = papers['status'] == 'success' and all(urlsplit(r['url']).hostname == 'arxiv.org' for r in papers.get('results', []))
    await tools.init_browser()
    try:
        if general.get('results'):
            page = json.loads(await tools.get_page_text.ainvoke({'url': general['results'][0]['url'], 'query': 'TaskGroup'}))
            records.append({'label': 'Discovered page read', 'result': {k: v for k, v in page.items() if k != 'reason'},
                            'excerpt': page.get('reason', '')[:1000]})
            checks['discovered_page_read'] = page['status'] == 'success' and 'TaskGroup' in page.get('reason', '')
            evidence = record_evidence('get_page_text', 'read', {'url': general['results'][0]['url']}, json.dumps(page, ensure_ascii=False))
            checks['read_source_retained'] = general['results'][0]['url'] in research_report(
                {'summary': 'Probe excerpt.', 'evidence': [evidence.model_dump()]})
        if use_model:
            from core.nodes.research_agent import run_research_agent
            tasks = [
                ('Gemini technical research', 'Using official Python documentation, explain what asyncio TaskGroup does in two sentences and cite the source URL.'),
                ('Gemini recent news', 'Find up to two AI news developments published within the past 48 hours. Explain each briefly, cite actual article URLs and observed publication dates. Be explicit about anything unverified.'),
            ]
            for label, task in tasks:
                started = time.monotonic()
                output = await run_research_agent({'supervisor_task': task, 'supervisor_task_id': label,
                                                  'session_id': 'disposable_search_probe'})
                result = output['completed_subtasks'][0]
                trace = result.get('evidence', [])
                used_new_search = any(e['tool'] == 'web_search' and e['status'] == 'success' and
                    json.loads(e['result']).get('provider') == 'searxng' for e in trace)
                read = any(e['tool'] == 'get_page_text' and e['status'] == 'success' for e in trace)
                checks[label + ': completed'] = result['status'] == 'succeeded'
                checks[label + ': new search used'] = used_new_search
                checks[label + ': page read'] = read
                report = research_report(result)
                checks[label + ': sources retained'] = any(url in report for e in trace for url in e.get('source_urls', []))
                records.append({'label': label, 'seconds': round(time.monotonic()-started, 3),
                                'result': result, 'rendered_report': report})
                print(f"{label}: {result['status']} in {records[-1]['seconds']}s\n{report}", flush=True)
    finally:
        await tools.close_browser()
    report = {'tested_at': datetime.now(timezone.utc).isoformat(), 'checks_passed': all(checks.values()),
              'checks': checks, 'model_enabled': use_model, 'user_vault_writes': False,
              'desktop_actions': False, 'records': records,
              'note': 'Limited live execution and relevance checks; not broad reliability or independent fact checking.'}
    destination = ROOT / '.benchmarks' / 'search_integration.json'
    destination.parent.mkdir(exist_ok=True)
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    destination.write_text(serialized, encoding='utf-8')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    destination.with_name(f'search_integration_{stamp}.json').write_text(serialized, encoding='utf-8')
    print(json.dumps({'checks_passed': report['checks_passed'], 'checks': checks}, indent=2), flush=True)
    return report['checks_passed']


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--model', action='store_true')
    options = parser.parse_args()
    if not options.live:
        parser.error('Use --live to enable local SearXNG and public-page requests')
    raise SystemExit(0 if asyncio.run(verify(options.model)) else 1)
