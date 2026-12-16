"""Private stdin/JSON worker. Parent owns identities, one-use edits and lifetime."""
import json
from pathlib import Path
import sys

# Dedicated process is windowless MTA. Do not import the parent's GUI/STA modules.
sys.coinit_flags = 0
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run(request):
    from core.window_inspection_backend import list_windows, inspect_window
    action = request.get('action')
    if action == 'replace_editor_text':
        from core.window_editing_backend import replace_checked_editor
        return replace_checked_editor(request['identity'], request['target'], request['text'])
    if action == 'list_windows':
        limit = request.get('limit', 40)
        app_name = request.get('app_name', '')
        if type(limit) is not int or not 1 <= limit <= 100 or not isinstance(app_name, str) or len(app_name) > 200:
            raise ValueError('Invalid window filter or limit')
        return {'status': 'success', 'action': action, **list_windows(app_name, limit)}
    if action == 'inspect_window':
        count, depth = request.get('max_controls', 60), request.get('max_depth', 6)
        include_text = request.get('include_text', True)
        if (type(count) is not int or not 1 <= count <= 120 or type(depth) is not int or not 1 <= depth <= 8
                or type(include_text) is not bool):
            raise ValueError('Invalid inspection limits')
        identity = request.get('identity')
        if not isinstance(identity, dict) or set(identity) != {'handle', 'pid', 'started', 'title', 'title_hash', 'class_name'}:
            raise ValueError('Missing observed window identity')
        return {'status': 'success', 'action': action,
                **inspect_window(identity, max_controls=count, max_depth=depth, include_text=include_text)}
    raise ValueError('Unsupported window operation')


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        data = sys.stdin.buffer.read(32769)
        if len(data) > 32768:
            raise ValueError('Inspection request exceeds its size limit')
        request = json.loads(data.decode('utf-8'))
        result = run(request)
    except Exception as exc:
        editing = isinstance(locals().get('request'), dict) and request.get('action') == 'replace_editor_text'
        result = {'status': 'error', 'action': 'replace_editor_text' if editing else 'window_inspection',
                  'reason': f'{type(exc).__name__}: {str(exc)[:500]}', 'read_only': not editing,
                  **({'outcome_unknown': True, 'retry_safe': False} if editing else {})}
    print(json.dumps(result, ensure_ascii=False), flush=True)
