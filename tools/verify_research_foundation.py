"""Live research probe using the configured Gemini, SearXNG and Chromium.

No GUI, desktop actions, voice playback, user-memory writes or vault archiving.
Checks evidence support, coverage and known TaskGroup behavior. The news probe
records source limitations; it cannot independently certify all reported events.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify(include_news=False, case='all'):
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
    from core.nodes.research_agent import run_research_agent
    from core.nodes.supervisor_node import run_supervisor
    from core.research_report import research_report, finding_text
    from core.research_evidence import grounded_findings, json_object, normalized
    from core.research_requirements import constraint_findings
    from core.reply_presentation import spoken_text
    from tools import browser_tools

    tasks = [
        ('normal', 'Using official Python documentation, explain briefly whether asyncio.TaskGroup '
         'waits for its tasks and what happens to other tasks when one raises an exception.'),
        ('deep', 'Deep research: compare asyncio.TaskGroup and asyncio.gather using official Python '
         'documentation. Explain how each handles an exception in a child task. Keep the answer brief.'),
    ]
    if include_news or case in {'news', 'acceptance'}:
        tasks.append(('news', 'Find two AI developments reported in the past 48 hours. Read the sources, '
                      'distinguish publication dates from event dates, and give one short sentence per development. '
                      'Don\'t invent missing dates.'))
    if case in {'comparison', 'acceptance', 'references'}:
        tasks.append(('comparison', 'Deep research: compare SearXNG and Crawl4AI using their official documentation. '
                      'Explain what each does, whether they can work together, and what can run locally for free. '
                      'Keep the answer concise.'))
    if case in {'release', 'acceptance', 'references'}:
        tasks.append(('release', 'Find Python’s latest stable release using the official Python website, '
                      'and tell me its version and release date.'))
    if case == 'acceptance':
        tasks = [(label, task) for label, task in tasks if label in {'news', 'comparison', 'release'}]
    elif case == 'references':
        tasks = [(label, task) for label, task in tasks if label in {'comparison', 'release'}]
    elif case != 'all':
        tasks = [(label, task) for label, task in tasks if label == case]
    records = []
    await browser_tools.init_browser()
    try:
        for label, task in tasks:
            initial = {'goal': task, 'session_id': 'disposable_research_foundation_probe'}
            coordinated = await run_supervisor(initial)
            if coordinated.get('next_agent') != 'research_agent':
                records.append({'label': label, 'task': task, 'checks': {'research_dispatched': False},
                                'error': str(coordinated.get('messages', 'No research dispatch'))})
                continue
            result = (await run_research_agent({**initial, **coordinated}))['completed_subtasks'][0]
            findings, rejected = grounded_findings(json_object(result['summary']), result['evidence'])
            rendered = research_report(result)
            checks = {
                'completed': result['status'] == 'succeeded',
                'evidence_review': result.get('research', {}).get('audit_completed') is True,
                'all_questions_covered': result.get('research', {}).get('missing_questions') == [],
                'passages_observed': bool(findings) and not rejected,
                'call_limit': len(result['evidence']) <= result['research']['max_calls'],
                'correct_mode': result['research']['mode'] == ('deep' if label in {'deep', 'comparison'} else 'normal'),
                'short_reply': len(spoken_text(rendered).split()) <= 100,
                'no_spoken_urls': 'https://' not in spoken_text(rendered),
                'no_silent_truncation': all(normalized(finding_text(f['text'])) in normalized(rendered) for f in findings),
                'no_internal_ids': 'passage_' not in rendered,
            }
            if label == 'normal':
                answer = ' '.join(f['text'] for f in findings).casefold()
                checks['known_wait_behavior'] = 'wait' in answer
                checks['known_failure_behavior'] = 'cancel' in answer
            if label in {'news', 'comparison', 'release'}:
                checks['single_research_task'] = len(coordinated.get('task_plan', [])) == 1
            if label == 'news':
                checks['exactly_two_qualified_items'] = len(findings) == 2
                qualified, date_errors = constraint_findings(findings, result['evidence'], result['research']['requirements'])
                checks['event_dates_honest'] = bool(findings) and not date_errors and len(qualified) == len(findings) and all(
                    f.get('reported_at') and (f.get('event_at') or f.get('event_timing') == 'unknown') for f in findings)
            records.append({'label': label, 'task': task, 'checks': checks,
                            'task_plan': coordinated.get('task_plan'), 'result': result, 'rendered_reply': rendered})
            print(json.dumps({'label': label, 'checks': checks,
                'seconds': result['research']['elapsed_seconds'], 'reply': rendered},
                ensure_ascii=True, indent=2), flush=True)
    finally:
        await browser_tools.close_browser()
    report = {'tested_at': datetime.now(timezone.utc).isoformat(), 'records': records,
              'checks_passed': all(all(r['checks'].values()) for r in records),
              'user_vault_writes': False, 'desktop_actions': False,
              'limitations': 'Small execution/coverage probe; same-model review is not independent fact checking. '
                             'Keyword checks are only a smoke test, not a semantic accuracy metric.'}
    destination = ROOT / '.benchmarks'
    destination.mkdir(exist_ok=True)
    name = 'research_foundation_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json'
    (destination / name).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Report: ' + str(destination / name), flush=True)
    return report['checks_passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--news', action='store_true')
    parser.add_argument('--case', choices=['all', 'normal', 'deep', 'news', 'comparison', 'release', 'acceptance', 'references'], default='all')
    parser.add_argument('--isolated-imports', action='store_true',
        help='Exclude optional local OCR/tokenizer imports in this web-only probe; does not alter installed packages.')
    args = parser.parse_args()
    if not args.live:
        parser.error('--live is required for configured-model and public-web requests')
    if args.isolated_imports:
        # Web research neither executes OCR nor uses the local GPT-2 tokenizer.
        # This is a probe-only workaround for the existing Windows DLL policy.
        sys.modules['easyocr'] = None
        sys.modules['transformers'] = None
    raise SystemExit(0 if asyncio.run(verify(args.news, args.case)) else 1)
