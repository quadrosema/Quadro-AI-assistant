"""Live Gemini/web smoke check; no desktop actions or user-vault writes.

Requires --live. The OS task receives a clearly simulated result. Archive
verification uses a temporary vault. This does not prove a real app opened.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify():
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
    from langchain_core.messages import HumanMessage
    from core.nodes.supervisor_node import run_supervisor
    from core.nodes.research_agent import run_research_agent
    from core.research_archive import archive_research
    from core.research_report import research_report
    from tools import browser_tools, obsidian_tools as notes

    goal = 'Find the latest AI news and open Notepad.'
    state = {'goal': goal, 'session_id': 'disposable_research_probe',
             'messages': [HumanMessage(content=goal)], 'completed_subtasks': [], 'dispatch_count': 0}
    started = time.monotonic()
    await browser_tools.init_browser()
    try:
        for _ in range(5):
            output = await run_supervisor(state)
            state.update({k: v for k, v in output.items() if k != 'messages'})
            route = output.get('next_agent')
            if route == 'FINISH':
                reply = output.get('messages', [])[0].content if output.get('messages') else ''
                break
            if route == 'research_agent':
                research = await run_research_agent(state)
                state['completed_subtasks'].extend(research['completed_subtasks'])
            elif route == 'os_agent' and 'notepad' in state.get('supervisor_task', '').lower():
                state['completed_subtasks'].append({'agent': 'os_agent',
                    'task_id': state['supervisor_task_id'], 'status': 'succeeded',
                    'summary': 'TEST ONLY: simulated Notepad result; no application was launched.'})
            else:
                raise RuntimeError(f'Unexpected probe route: {route}')
        else:
            raise RuntimeError('Probe dispatch limit')
    finally:
        await browser_tools.close_browser()
    results = state['completed_subtasks']
    read_urls = [url for r in results for e in r.get('evidence', [])
                 if e.get('tool') == 'get_page_text' and e.get('status') == 'success'
                 for url in e.get('source_urls', [])]
    urls = read_urls or [url for r in results for e in r.get('evidence', [])
                        for url in e.get('source_urls', [])][:3]
    research_ok = any(r.get('agent') == 'research_agent' and r.get('status') == 'succeeded' for r in results)
    captured = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix='jarvis-research-probe-') as directory:
        original_root = notes.JARVIS_ROOT
        notes.JARVIS_ROOT = Path(directory) / 'Jarvis'
        try:
            archive = await archive_research(state, 'live-probe', captured)
            if archive['status'] == 'success':
                content = (notes.JARVIS_ROOT / archive['path']).read_text(encoding='utf-8')
                assert all(url in content for url in urls)
        finally:
            notes.JARVIS_ROOT = original_root
    researcher = next((r for r in results if r['agent'] == 'research_agent'), None)
    checks = {'report_preserved': bool(researcher) and research_report(researcher) in reply,
              'source_links_preserved': all(url in reply for url in urls),
              'independent_app_task_continued': 'simulated Notepad result' in reply,
              'archive_policy_correct': archive['status'] == ('success' if research_ok else 'skipped'),
              'partial_status_visible': research_ok or 'Request incomplete' in reply,
              'no_raw_tool_envelopes': '"status": "error"' not in reply and 'web_search: {' not in reply,
              'routing_succeeded': not state.get('turn_error')}
    passed = all(checks.values())
    report = {'checks_passed': passed, 'checks': checks, 'research_completed': research_ok,
              'note': 'Checks cover execution and persistence, not independent factual verification of headlines.',
              'elapsed_seconds': round(time.monotonic() - started, 2),
              'reply': reply, 'task_statuses': [{k: r.get(k) for k in ('agent', 'task_id', 'status')} for r in results],
              'tool_trace': [{k: e.get(k) for k in ('tool', 'status', 'source_urls')}
                             for r in results for e in r.get('evidence', [])],
              'archive': archive, 'desktop_actions': 'simulated only',
              'user_vault_writes': False}
    destination = ROOT / '.benchmarks' / 'research_completion.json'
    destination.parent.mkdir(exist_ok=True)
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    destination.write_text(serialized, encoding='utf-8')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    destination.with_name(f'research_completion_{stamp}.json').write_text(serialized, encoding='utf-8')
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return passed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    options = parser.parse_args()
    if not options.live:
        parser.error('Use --live to enable the configured model and public web requests')
    raise SystemExit(0 if asyncio.run(verify()) else 1)
