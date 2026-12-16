"""Opt-in live checks on a disposable vault; never touches real user knowledge."""
import argparse
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, 'reconfigure'):
        stream.reconfigure(encoding='utf-8')


async def verify():
    from tools import obsidian_tools as notes
    from core.shared_memory import SharedMemory
    from core.nodes.context_node import load_user_profile
    from core.nodes.memory_agent import run_memory_agent
    from core.nodes.supervisor_node import run_supervisor
    from langchain_core.messages import HumanMessage
    results = []
    original_root, original_vault = notes.JARVIS_ROOT, notes.VAULT_ROOT
    with tempfile.TemporaryDirectory(prefix='jarvis-shared-memory-') as directory:
        notes.VAULT_ROOT = Path(directory)
        notes.JARVIS_ROOT = Path(directory) / 'Jarvis'
        notes.JARVIS_ROOT.mkdir()
        memory = SharedMemory()
        try:
            async def change(name, goal, expected=None, absent=None):
                inputs = {'goal': goal, 'messages': [HumanMessage(content=goal)],
                    'conversation_context': '', 'user_profile': load_user_profile(),
                    'shared_memory': memory.context(), 'completed_subtasks': [], 'dispatch_count': 0}
                dispatch = await run_supervisor(inputs)
                if dispatch.get('next_agent') != 'memory_agent':
                    results.append({'name': name, 'passed': False, 'dispatch': str(dispatch)})
                    return
                output = await run_memory_agent({**inputs, **dispatch})
                subtask = output['completed_subtasks'][0]
                active = memory.facts()
                values = [row['value'] for row in active]
                passed = not subtask.get('error') and (expected is None or expected in values) and (absent is None or absent not in values)
                final = await run_supervisor({**inputs, **dispatch, **output, 'shared_memory': memory.context()})
                passed = passed and final.get('next_agent') == 'FINISH' and not final.get('turn_error')
                results.append({'name': name, 'passed': passed, 'result': subtask, 'facts': active,
                                'final_route': final.get('next_agent')})

            async def recall(name, goal, expected=None, forbidden=None, context=''):
                output = await run_supervisor({'goal': goal, 'messages': [HumanMessage(content=goal)],
                    'conversation_context': context, 'user_profile': load_user_profile(),
                    'shared_memory': SharedMemory().context(), 'completed_subtasks': [],
                    'retrieved_memories': ['User: My shared test plant is Copper Fern.\nJarvis: Saved.'],
                    'kag_context': 'Old legacy note: shared test plant Copper Fern.', 'dispatch_count': 0})
                answer = output.get('messages', [])[-1].content if output.get('messages') else ''
                passed = output.get('next_agent') == 'FINISH' and not output.get('turn_error')
                if expected:
                    passed = passed and expected.casefold() in answer.casefold()
                if forbidden:
                    passed = passed and all(value.casefold() not in answer.casefold() for value in forbidden)
                if expected is None:
                    passed = passed and any(word in answer.casefold() for word in ['forgot', 'no current', 'no saved', 'not saved', 'unknown', 'removed', 'not stored', 'no longer', 'not currently', "don't have", 'do not have'])
                results.append({'name': name, 'passed': passed, 'route': output.get('next_agent'), 'answer': answer})

            await change('live_save', 'Remember permanently across chats: my shared test plant is Copper Fern.', expected='Copper Fern')
            await change('live_update_same_key', 'Update the saved shared test plant to Silver Moss. Replace its old value; do not create a second fact.', expected='Silver Moss', absent='Copper Fern')
            if len(memory.facts()) != 1:
                results.append({'name': 'one_current_record', 'passed': False})
            await recall('fresh_chat_after_update', 'What is my currently saved shared test plant?', 'Silver Moss', ['Copper Fern'])
            await recall('restart_equivalent_conflict', 'What is my currently saved shared test plant?', 'Silver Moss', ['Copper Fern'],
                         'Earlier history: User said shared test plant Copper Fern. Jarvis said saved.')
            await change('live_forget', 'Forget the saved shared test plant from permanent shared memory.', absent='Silver Moss')
            await recall('forgotten_not_refilled_from_legacy', 'What is my currently saved shared test plant?', forbidden=['Silver Moss', 'Copper Fern'])
            # GUI restore requires an explicitly reviewed new value; ordinary agent writes cannot restore.
            forgotten = memory.facts(True)[0]
            blocked = notes.save_shared_fact.invoke(dict(key=forgotten['key'], label=forgotten['label'], value='Copper Fern', expected_revision=forgotten['revision']))
            results.append({'name': 'late_write_blocked', 'passed': blocked['status'] == 'error'})
            memory.restore_fact(forgotten['key'], 'Gold Reed')
            await recall('explicit_restore', 'What is my currently saved shared test plant?', 'Gold Reed', ['Copper Fern', 'Silver Moss'])
            # No current managed value: conflicting legacy profiles must not use the old deterministic shortcut.
            (notes.JARVIS_ROOT / 'USER.md').write_text('Focus: Old Orchard', encoding='utf-8')
            (notes.JARVIS_ROOT / 'Identity').mkdir()
            (notes.JARVIS_ROOT / 'Identity' / 'Profile.md').write_text('Focus: New Garden', encoding='utf-8')
            memory.save('Current focus', 'Cobalt Garden')
            await recall('managed_focus_overrides_both_legacy_profiles', 'What is my current focus?', 'Cobalt Garden', ['Old Orchard', 'New Garden'])
        finally:
            notes.JARVIS_ROOT, notes.VAULT_ROOT = original_root, original_vault
            notes._VAULT_CACHE.clear()
            notes._invalidate_profile_cache()
    report = {'all_passed': all(row['passed'] for row in results), 'checks': results,
              'scope': 'Real configured Gemini; disposable vault; memory subgraph and supervisor; no desktop/audio actions.'}
    path = ROOT / '.benchmarks' / ('shared-memory-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f') + '.json')
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    for row in results:
        print(('PASS' if row['passed'] else 'FAIL') + ': ' + row['name'])
    print('Report:', path)
    return report['all_passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--live', action='store_true', help='Call the configured provider on disposable data')
    args = parser.parse_args()
    if not args.live:
        parser.error('--live is required; this script calls the configured model')
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env')
    raise SystemExit(0 if asyncio.run(verify()) else 1)
