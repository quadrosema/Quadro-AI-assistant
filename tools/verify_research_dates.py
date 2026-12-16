"""Replay a captured date failure through the configured model and date checks.

Uses saved read passages and their original reference time, not today's news.
No browser, voice, desktop actions, new tools, memory writes or vault archive.
The ordinary live acceptance probe separately tests the full current workflow.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify(path):
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
    from config.settings import get_driver
    from config.prompts import RESEARCH_AGENT_PROMPT
    from langchain_core.messages import SystemMessage, HumanMessage
    from core.research_dates import date_repair_context
    from core.research_evidence import grounded_findings, identified_passages, json_object
    from core.research_requirements import constraint_findings, research_requirements
    from core.utils import get_text_content
    from core.nodes.research_agent import RESEARCH_TOOLS

    capture = json.loads(path.read_text(encoding='utf-8'))
    record = next(r for r in capture['records'] if r['label'] == 'news')
    result = record['result']
    metadata = result['research']
    requirements = research_requirements(record['task'])
    reference = datetime.fromisoformat(capture['tested_at'])
    original = metadata['review_diagnostics'][0]['proposed_findings']
    grounded, rejected = grounded_findings({'findings': original}, result['evidence'])
    before, _ = constraint_findings(grounded, result['evidence'], requirements, reference)
    repairs = date_repair_context(grounded, result['evidence'], requirements, reference)
    model = get_driver().bind_tools(RESEARCH_TOOLS, tool_choice='none')
    response = await asyncio.wait_for(model.ainvoke([
        SystemMessage(content=RESEARCH_AGENT_PROMPT +
            '\nThis is a HISTORICAL REPLAY. Use only the saved evidence and reference UTC time. '
            'Correct the date fields in the proposed findings. Do not search or invent missing event dates. '
            'Keep supported findings and explicitly disclose an unknown event date when the task allows it. '
            'Do not retain an unsupported date. Planned events must be described as plans.'),
        HumanMessage(content=json.dumps({'reference_utc': reference.isoformat(), 'task': record['task'],
            'requirements': requirements, 'proposed_findings': original, 'date_repairs': repairs,
            'read_passages': identified_passages(result['evidence'])}, ensure_ascii=False)),
    ]), timeout=30)
    value = json_object(get_text_content(response))
    proposed, provenance_issues = grounded_findings(value, result['evidence'])
    qualified, issues = constraint_findings(proposed, result['evidence'], requirements, reference)
    checks = {'captured_failure_reproduced': bool(grounded) and not before and bool(repairs),
              'model_used_no_tools': not bool(getattr(response, 'tool_calls', [])),
              'repaired_a_date_supported_finding': bool(qualified),
              'no_invalid_findings_retained': not provenance_issues and not issues and len(qualified) == len(proposed)}
    report = {'tested_at': datetime.now(timezone.utc).isoformat(), 'capture': str(path),
        'reference_time': reference.isoformat(), 'checks': checks,
        'before_count': len(before), 'after_count': len(qualified), 'date_repairs': repairs,
        'model_response': value, 'qualified_findings': qualified,
        'remaining_date_issues': issues, 'provenance_issues': provenance_issues,
        'limitations': 'Historical replay checks field repair/provenance, not independent truth or full news completion. '
                       'Current live acceptance separately exercises semantic review and discovery.'}
    folder = ROOT / '.benchmarks'
    folder.mkdir(exist_ok=True)
    target = folder / ('research_dates_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json')
    target.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({'checks': checks, 'before_count': len(before), 'after_count': len(qualified),
                      'findings': qualified, 'issues': issues}, ensure_ascii=True, indent=2), flush=True)
    print('Report: ' + str(target), flush=True)
    return all(checks.values())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture', type=Path, required=True)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--isolated-imports', action='store_true')
    args = parser.parse_args()
    if not args.live:
        parser.error('--live is required for configured-model requests')
    if args.isolated_imports:
        sys.modules['transformers'] = None
        sys.modules['easyocr'] = None
    raise SystemExit(0 if asyncio.run(verify(args.capture)) else 1)
