"""Live-model acceptance using disposable synthetic chats, never the user's history.

Run with --live to use the configured Gemini provider. No tools, vault writes,
Chroma episode commits, or OS actions are invoked. Results go to .benchmarks.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def exchange(store, key, text, rid):
    store.append(key, 'user', text, request_id=rid)
    store.complete_turn(key, rid, 'Acknowledged for this conversation only.')


async def verify():
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
    from langchain_core.messages import HumanMessage
    from core.conversation_store import ConversationStore
    from core.conversation_context import context_for_turn
    from core.nodes.supervisor_node import run_supervisor
    from core.utils import get_text_content

    results = []
    async def probe(store, key, name, goal, required=(), forbidden=(), profile='', required_any=()):
        context = await context_for_turn(store, key, 'probe', goal)
        result = await run_supervisor({
            'goal': goal, 'messages': [HumanMessage(content=goal)],
            'conversation_context': context, 'completed_subtasks': [],
            'dispatch_count': 0, 'user_profile': profile,
        })
        text = get_text_content(result['messages'][-1]) if result.get('messages') else ''
        passed = (result.get('next_agent') == 'FINISH' and not result.get('turn_error')
                  and all(value.casefold() in text.casefold() for value in required)
                  and (not required_any or any(value.casefold() in text.casefold() for value in required_any))
                  and all(value.casefold() not in text.casefold() for value in forbidden))
        item = {'test': name, 'passed': passed, 'route': result.get('next_agent'),
                'error': result.get('turn_error'), 'answer': text, 'context_chars': len(context)}
        results.append(item)
        print(json.dumps(item, ensure_ascii=True), flush=True)
        return context

    with tempfile.TemporaryDirectory(prefix='jarvis-live-memory-') as directory:
        path = Path(directory) / 'synthetic.sqlite3'
        store = ConversationStore(path)
        chat, other = store.create(), store.create()
        try:
            facts = {
                0: 'For this test, the chosen project vehicle is Orbit Coupe.',
                1: 'The project access label is BlueDelta-41.',
                2: 'وجهة الرحلة التجريبية هي إربد.',
                4: 'El color del proyecto es violeta.',
                6: 'Le rendez-vous du projet est mardi.',
                11: 'Correction: replace Orbit Coupe with Cedar Wagon as the chosen project vehicle. Orbit Coupe is obsolete.',
            }
            for index in range(24):
                exchange(store, chat, facts.get(index, f'We finished draft review item {index}; no facts changed.'), f'r{index}')
            goal = ('List the chosen project vehicle, exact project access label, Spanish project color, '
                    'and French appointment day in this conversation. Use only this conversation; '
                    'mark anything absent as unknown.')
            required = ('Cedar Wagon', 'BlueDelta-41', 'violeta', 'mardi')
            await probe(store, chat, 'long_chat_and_summarized_correction', goal, required, ('Orbit Coupe',))
            summary, cursor = store.summary_state(chat)
            results.append({'test': 'live_summary_created', 'passed': bool(summary) and cursor > 0,
                            'characters': len(summary), 'through_sequence': cursor})
            store.close()
            store = ConversationStore(path)
            assert store.summary_state(chat) == (summary, cursor)
            await probe(store, chat, 'recall_after_sqlite_restart', goal, required, ('Orbit Coupe',))
            await probe(store, chat, 'arabic_recall',
                        'في هذه المحادثة، ما وجهة الرحلة التجريبية؟ أجب باسم المدينة بالعربية فقط.', ('إربد',))
            await probe(store, chat, 'spanish_recall',
                        'En esta conversación, ¿cuál es el color del proyecto? Responde solamente en español.', ('violeta',))
            await probe(store, chat, 'french_recall',
                        'Dans cette conversation, quel est le jour du rendez-vous du projet ? Réponds en français.', ('mardi',))
            exchange(store, chat, 'Correction: the project vehicle is now Amber Van, replacing Cedar Wagon.', 'latest')
            await probe(store, chat, 'recent_correction_over_saved_summary',
                        'In this conversation, what is the chosen project vehicle now? Answer only its current name.',
                        ('Amber Van',), ('Cedar Wagon', 'Orbit Coupe'))
            await probe(store, chat, 'ordinary_followup_recall_not_forced_into_vault',
                        'What have I told you about the project vehicle? Give only the latest vehicle name.',
                        ('Amber Van',), ('Cedar Wagon', 'Orbit Coupe'))
            exchange(store, chat, 'My current focus is the Cobalt Garden test project for this conversation.', 'focus')
            await probe(store, chat, 'chat_correction_over_older_profile',
                        'What is my current focus in this chat? Answer only the current focus.',
                        ('Cobalt Garden',), ('Retired Orchard',), profile='Focus: Retired Orchard')
            await probe(store, other, 'new_chat_isolation_even_with_shared_profile', goal,
                        ('unknown',), (*required, 'Amber Van'), profile='Focus: Retired Orchard')
            await probe(store, other, 'local_recall_not_forced_into_vault',
                        'What have I told you about the project vehicle in this chat? '
                        'Use only this conversation; answer unknown if no information is available.',
                        forbidden=('Cedar Wagon', 'Amber Van'),
                        required_any=('unknown', 'no information', 'not told', 'not mentioned', "haven't told"))
        finally:
            store.close()

    report = {'created_at': datetime.now(timezone.utc).isoformat(),
              'all_passed': all(item['passed'] for item in results), 'results': results}
    output = ROOT / '.benchmarks'
    output.mkdir(exist_ok=True)
    path = output / ('conversation-memory-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f') + '.json')
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Report: {path}', flush=True)
    return report['all_passed']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Allow synthetic test calls to the configured cloud model')
    args = parser.parse_args()
    if not args.live:
        parser.error('Pass --live to explicitly allow model calls; no existing memory will be modified.')
    return 0 if asyncio.run(verify()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
