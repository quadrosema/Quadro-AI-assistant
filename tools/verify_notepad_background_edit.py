"""Guarded acceptance probe for the disposable BACKGROUND EDIT OK document only.

Default is read-only. --apply-test briefly changes this exact marker, verifies
background behavior, and restores it through a fresh guarded editor reference.
An uncertain result is never automatically retried or rolled back.
"""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.agent_contracts import Execution, current_execution
from core.window_inspection import WindowInspector

ORIGINAL = 'BACKGROUND EDIT OK'
PROBE = 'BACKGROUND EDIT CHECK'


async def main(apply_test=False):
    token = current_execution.set(Execution(deadline=time.monotonic() + 60, max_calls=6,
        owner='notepad_background_acceptance', input_source='gui',
        user_goal='Replace Notepad editor text for the disposable background editing acceptance test.'))
    inspector = WindowInspector()
    async def observe(expected):
        listing = await inspector.execute('list_windows', app_name='Notepad')
        windows = listing.get('windows', [])
        if listing.get('status') != 'success' or len(windows) != 1:
            raise ValueError('The acceptance probe requires exactly one Notepad window')
        result = await inspector.execute('inspect_window', window_id=windows[0]['window_id'])
        readings = result.get('text_readings', [])
        if (result.get('status') != 'success' or len(readings) != 1
                or readings[0].get('text') != expected or readings[0].get('text_truncated')
                or not readings[0].get('text_scope_verified')):
            raise ValueError('The active editor is not the exact disposable test marker; no write is authorized')
        editors = [editor for editor in result.get('editors', []) if editor['control_id'] == readings[0]['id']]
        if len(editors) != 1 or editors[0].get('method') != 'native_settext':
            raise ValueError('No unique supported native editor reference is available')
        return editors[0]['editor_id']
    def report(stage, result):
        print(json.dumps({'stage': stage, **{key: result.get(key) for key in (
            'status', 'attempted', 'verified', 'text_verified', 'focus_unchanged',
            'foreground_is_target', 'outcome_unknown', 'method', 'reason')}}, ensure_ascii=False), flush=True)
    try:
        editor_id = await observe(ORIGINAL)
        if not apply_test:
            print(json.dumps({'status': 'ready', 'exact_test_marker': True, 'method': 'native_settext', 'read_only': True}))
            return True
        result = await inspector.execute('replace_editor_text', editor_id=editor_id, text=PROBE)
        report('probe', result)
        if result.get('status') != 'success' or not result.get('verified') or not result.get('focus_unchanged'):
            return False
        editor_id = await observe(PROBE)
        result = await inspector.execute('replace_editor_text', editor_id=editor_id, text=ORIGINAL)
        report('restore_test_marker', result)
        return result.get('status') == 'success' and result.get('verified') and result.get('focus_unchanged')
    except Exception as exc:
        print(json.dumps({'status': 'stopped', 'reason': str(exc)}, ensure_ascii=False), flush=True)
        return False
    finally:
        current_execution.reset(token)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply-test', action='store_true')
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(main(args.apply_test)) else 1)
