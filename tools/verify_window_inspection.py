"""Read-only diagnostic for one unambiguous Notepad window. No app text is printed."""
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.agent_contracts import Execution, current_execution
from tools import window_tools


async def main():
    token = current_execution.set(Execution(deadline=time.monotonic() + 45, max_calls=4,
                                            owner='window_inspection_diagnostic'))
    try:
        inspector = window_tools.inspector
        listed = await inspector.execute('list_windows', app_name='Notepad')
        windows = listed.get('windows', [])
        if listed.get('status') != 'success' or len(windows) != 1:
            print(json.dumps({'status': listed.get('status'), 'matching_windows': len(windows),
                              'reason': listed.get('reason', 'Inspection requires one unambiguous Notepad window')}, ensure_ascii=False))
            return
        for count, depth in [(3, 1), (20, 6), (10, 6), (60, 6)]:
            args = dict(window_id=windows[0]['window_id'], max_controls=count, max_depth=depth, include_text=True)
            if count == 3:
                result = json.loads(await window_tools.inspect_window.ainvoke(args))
            else:
                result = await inspector.execute('inspect_window', **args)
            report = {key: result.get(key) for key in ('status', 'control_count', 'truncated', 'depth_limited',
                       'provider_errors', 'redacted_controls', 'focus_unchanged', 'reason')}
            report['limits'] = [count, depth]
            report['via_model_tool'] = count == 3
            report['controls'] = [{key: control.get(key) for key in ('id', 'parent_id', 'depth', 'control_type',
                                   'password_or_unknown', 'available_patterns', 'text_omitted_reason')}
                                  | {'text_chars': len(control.get('text', '')),
                                     'has_test_phrase': 'JARVIS WINDOW INSPECTION TEST' in control.get('text', '')}
                                  for control in result.get('controls', [])
                                  if control.get('control_type') in {'Edit', 'Document'}
                                     or control.get('password_or_unknown') or control.get('text_omitted_reason')]
            print(json.dumps(report, ensure_ascii=False))
    finally:
        current_execution.reset(token)


if __name__ == '__main__':
    asyncio.run(main())
