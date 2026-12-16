"""Probe the real Chromium reader; --live enables public-page requests.

No Gemini calls, desktop actions, or user-vault writes. Intercepted browser
fixtures verify stable continuation and blocked-page handling deterministically.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify():
    from tools import browser_tools as tools

    outputs, checks = [], {}

    async def read(label, **args):
        started = time.monotonic()
        result = json.loads(await asyncio.wait_for(tools.get_page_text.ainvoke(args), 16))
        outputs.append({'label': label, 'seconds': round(time.monotonic() - started, 3),
                        **{k: v for k, v in result.items() if k != 'reason'},
                        'excerpt': result.get('reason', '')[:1000]})
        print(f"{label}: {result['status']} in {outputs[-1]['seconds']}s", flush=True)
        return result

    await tools.init_browser()
    try:
        # Real browser and real extractor, with network intercepted at context.
        browser = tools._browser
        context = await browser.new_context()
        loads = []
        paragraphs = ''.join(f'<p>Section {n} explains a reliable page reader. '
                             'It removes navigation and preserves the actual article '
                             'so later evidence stays accessible without another download.</p>'
                             for n in range(65))
        html = ('<html><head><meta charset="utf-8"><title>Reader regression fixture</title></head><body>'
                '<nav>MENU NOISE DO NOT INCLUDE</nav><article><h1>Reader guide</h1>'
                + paragraphs + '<h2>Later proof</h2><p>LATER EVIDENCE SENTINEL. '
                'مرحبا. Hola. This evidence must remain accessible.</p></article>'
                '<footer>FOOTER NOISE DO NOT INCLUDE</footer></body></html>')

        async def route_fixture(route):
            loads.append(route.request.url)
            if route.request.url.endswith('/blocked'):
                await route.fulfill(status=403, content_type='text/html', body='<p>Denied</p>')
            else:
                await route.fulfill(status=200, content_type='text/html', body=html)

        await context.route('https://reader-fixture.test/**', route_fixture)
        tools._browser = context
        try:
            first = await read('Fixture first excerpt', url='https://reader-fixture.test/article')
            second = await read('Fixture continuation', url=first['url'], page_id=first['page_id'], offset=first['next_offset'])
            later = await read('Fixture phrase jump', url=first['url'], page_id=first['page_id'], query='LATER EVIDENCE SENTINEL')
            denied = await read('Fixture blocked page', url='https://reader-fixture.test/blocked')
            checks['continuation_without_refetch'] = loads.count(first['url']) == 1 and second['offset'] == first['end_offset']
            checks['navigation_removed'] = 'MENU NOISE' not in first['reason'] and 'FOOTER NOISE' not in later['reason']
            checks['later_text_accessible'] = later['offset'] > 4000 and 'LATER EVIDENCE SENTINEL' in later['reason'] and 'مرحبا' in later['reason']
            checks['http_block_not_success'] = denied['status'] == 'error' and 'HTTP 403' in denied['reason']
        finally:
            tools._browser = browser
            await context.close()

        docs = await read('Python documentation', url='https://docs.python.org/3/library/asyncio-task.html')
        if docs['status'] == 'success':
            continuation = await read('Python continuation', url=docs['url'], page_id=docs['page_id'], offset=docs['next_offset'])
            section = await read('Python later section', url=docs['url'], page_id=docs['page_id'], query='Terminating a Task Group')
            checks['live_docs_continuation'] = continuation['status'] == 'success' and continuation['offset'] == docs['end_offset']
            checks['live_docs_target_section'] = section['status'] == 'success' and section['offset'] > 4000 and 'terminating a task group' in section['reason'].casefold()
            checks['live_docs_main_text'] = not docs['reason'].startswith('index\nmodules') and 'Coroutines' in docs['reason']
        else:
            checks['live_docs_main_text'] = False
        paper = await read('arXiv abstract', url='https://arxiv.org/abs/2506.06962v3')
        checks['live_paper_content'] = paper['status'] == 'success' and 'Autoregressive Retrieval' in paper['reason']
        # Observational: a public site's access policy can change between runs.
        await read('Forbes access observation', url='https://www.forbes.com/sites/briansolis/2026/10/05/is-ai-our-1870-moment-abundant-intelligence-demands-reinvention/')
    finally:
        await tools.close_browser()

    report = {'tested_at': datetime.now(timezone.utc).isoformat(), 'checks_passed': all(checks.values()),
              'checks': checks, 'reads': outputs, 'model_calls': 0,
              'note': 'Tests reader behavior and known page content; does not prove agent research quality or every-site access.'}
    destination = ROOT / '.benchmarks' / 'page_reader_probe.json'
    destination.parent.mkdir(exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'checks_passed': report['checks_passed'], 'checks': checks,
                      'report': str(destination)}, ensure_ascii=True, indent=2))
    return report['checks_passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    if not parser.parse_args().live:
        parser.error('Use --live to enable public-page requests')
    raise SystemExit(0 if asyncio.run(verify()) else 1)
