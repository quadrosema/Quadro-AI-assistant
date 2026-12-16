"""One guarded Notepad text replacement; no focus, keyboard or clipboard APIs."""
import hashlib

from core.window_inspection_backend import UIAReader, inspect_tree, validate_identity

MAX_EDITOR_TEXT = 2000
NATIVE_EDIT_CLASSES = {'edit', 'richeditd2dpt', 'richedit50w', 'richedit20w'}


def text_hash(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def supported_host(identity):
    import psutil
    # Stage one intentionally allows the known Notepad host only. Other app
    # adapters can be added here after their side effects have been tested.
    return psutil.Process(identity['pid']).name().casefold() == 'notepad.exe'


def writer_for(reader, element, identity, item):
    """Use the verified native editor; Notepad's UIA setter can activate it."""
    from pywinauto.uia_defines import get_elem_interface
    if not item.get('enabled') or item.get('offscreen') is not False or item.get('protection') != 'not_password':
        raise ValueError('The editor is disabled, offscreen or its password status is not safe')
    if element.CurrentIsPassword != False or element.CurrentIsEnabled != True:
        raise ValueError('Current editor protection/enabled state could not be verified')
    if element.CurrentProcessId != identity['pid']:
        raise ValueError('The editor belongs to a different process')
    if item['control_type'] == 'Edit':
        import win32con
        import win32gui
        handle = element.CurrentNativeWindowHandle
        if (not handle or win32gui.GetClassName(handle).casefold() not in NATIVE_EDIT_CLASSES
                or not win32gui.GetWindowLong(handle, win32con.GWL_STYLE) & win32con.ES_MULTILINE):
            raise ValueError('Only document editors and native multiline editors are supported, not arbitrary text fields')
    if 'Value' in item.get('available_patterns', []):
        value = get_elem_interface(element, 'Value')
        if value.CurrentIsReadOnly:
            raise ValueError('The editor reports that its value is read-only')
        # Value availability/read-only state is useful metadata, but Notepad's
        # SetValue provider brought the real app forward in acceptance testing.
        # Never call it or use it as a fallback for this background operation.
    import win32con
    import win32gui
    import win32process
    handle = element.CurrentNativeWindowHandle
    if (not handle or win32gui.GetClassName(handle).casefold() not in NATIVE_EDIT_CLASSES
            or win32gui.GetAncestor(handle, 2) != identity['handle']
            or win32process.GetWindowThreadProcessId(handle)[1] != identity['pid']):
        raise ValueError('No supported native text method is exposed; Notepad UIA SetValue is disabled because it can activate the app')
    if win32gui.GetWindowLong(handle, win32con.GWL_STYLE) & win32con.ES_READONLY:
        raise ValueError('The native editor is read-only')
    def set_text(text):
        # WM_SETTEXT is system-marshalled across processes; do not use WM_CHAR,
        # input simulation, focus/selection methods or arbitrary window messages.
        win32gui.SendMessageTimeout(handle, win32con.WM_SETTEXT, 0, text,
                                    win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK, 1000)
    return 'native_settext', set_text


def editor_candidates(identity, reader, elements, controls):
    if not supported_host(identity):
        for item in controls:
            if item.get('control_type') in {'Edit', 'Document'}:
                item['background_edit_unavailable'] = 'Background text replacement currently supports Notepad only'
        return []
    candidates = []
    for item in controls:
        if item.get('control_type') not in {'Edit', 'Document'}:
            continue
        if 'text' not in item or not item.get('text_scope_verified') or item.get('text_truncated'):
            item['background_edit_unavailable'] = 'A complete, unprotected text read of at most 2000 characters is required before replacement'
            continue
        try:
            element = elements[item['id']]
            runtime_id = list(element.GetRuntimeId())
            if not runtime_id:
                raise ValueError('No stable editor identity is exposed')
            method, _writer = writer_for(reader, element, identity, item)
            candidates.append({'control_id': item['id'], 'runtime_id': runtime_id,
                'class_name': item.get('class_name'), 'automation_id': item.get('automation_id'),
                'expected_sha256': text_hash(item['text']), 'method': method})
        except Exception as exc:
            item['background_edit_unavailable'] = str(exc)[:160]
    return candidates


def replace_checked_editor(identity, target, text, *, reader=None):
    """Consume an observed snapshot, check it again, mutate once and read back.

    This is optimistic conflict detection, not an atomic compare-and-swap with
    the app. Never automatically retry an uncertain mutation.
    """
    import win32gui
    foreground = win32gui.GetForegroundWindow()
    attempted = False
    method, text_verified, actual, handle = None, None, None, None
    try:
        if not isinstance(text, str) or len(text) > MAX_EDITOR_TEXT or '\x00' in text:
            raise ValueError('Replacement text must be NUL-free and at most 2000 characters')
        handle = validate_identity(identity)
        if not supported_host(identity):
            raise ValueError('Background editor replacement currently supports Notepad only')
        if foreground == handle:
            raise ValueError('The target is foreground; leave Notepad behind another app for this background operation')
        reader = reader or UIAReader()
        root = reader.root(handle)
        if not root or root.CurrentProcessId != identity['pid']:
            raise ValueError('The accessibility root no longer matches the observed window')
        elements = {}
        scan = inspect_tree(reader, root, max_controls=120, max_depth=8, elements=elements)
        matches = []
        for item in scan['controls']:
            if item.get('control_type') not in {'Edit', 'Document'} or item.get('protection') != 'not_password':
                continue
            if list(elements[item['id']].GetRuntimeId()) == target['runtime_id']:
                matches.append(item)
        if len(matches) != 1:
            raise ValueError('The observed editor disappeared or is ambiguous; inspect again')
        item = matches[0]
        if (not item.get('text_scope_verified') or item.get('text_truncated') or 'text' not in item
                or item.get('class_name') != target['class_name']
                or item.get('automation_id') != target['automation_id']):
            raise ValueError('The editor cannot be fully verified against the observed snapshot')
        if text_hash(item['text']) != target['expected_sha256']:
            raise ValueError('Editor text changed since inspection; nothing was replaced. Inspect again')
        element = elements[item['id']]
        method, writer = writer_for(reader, element, identity, item)
        if method != target['method']:
            raise ValueError('The editor text method changed; inspect again')
        validate_identity(identity)
        if win32gui.GetForegroundWindow() != foreground:
            raise ValueError('Foreground changed during preparation; nothing was replaced')
        # Re-read immediately before applying the change; never overwrite a
        # document that changed while the accessibility tree was being scanned.
        properties = reader.properties(element)
        if text_hash(reader.text(element, MAX_EDITOR_TEXT + 1, properties)) != target['expected_sha256']:
            raise ValueError('Editor text changed during preparation; nothing was replaced')
        validate_identity(identity)
        if win32gui.GetForegroundWindow() != foreground:
            raise ValueError('Foreground changed before writing; nothing was replaced')
        # Refresh current protection/readonly state immediately before mutation.
        current_method, writer = writer_for(reader, element, identity, item)
        if current_method != method:
            raise ValueError('The editor text method changed before writing')
        if item['text'] != text:
            attempted = True
            writer(text)
        actual = reader.text(element, MAX_EDITOR_TEXT + 1, properties)
        # The native editor may normalize line endings. Nothing else is stripped.
        text_verified = actual.replace('\r\n', '\n') == text.replace('\r\n', '\n')
        focus_unchanged = win32gui.GetForegroundWindow() == foreground
        validate_identity({**identity, 'title_hash': hashlib.sha256(win32gui.GetWindowText(handle).encode('utf-8')).hexdigest()})
        if not text_verified:
            raise ValueError('Editor text did not match the requested replacement on read-back')
        if not focus_unchanged:
            raise ValueError('Editor text was verified, but the foreground changed; the background-mode requirement failed')
        return {'status': 'success', 'action': 'replace_editor_text', 'read_only': False,
                'attempted': attempted, 'verified': True, 'text_verified': True, 'verified_text': actual,
                'focus_unchanged': True, 'method': method}
    except Exception as exc:
        after = win32gui.GetForegroundWindow()
        unknown = attempted and text_verified is not True
        return {'status': 'error' if attempted or text_verified else 'blocked', 'action': 'replace_editor_text',
                'read_only': False, 'attempted': attempted, 'outcome_unknown': unknown,
                'verified': False, 'text_verified': text_verified, 'method': method,
                'retry_safe': False, 'focus_unchanged': after == foreground,
                'foreground_is_target': after == handle if handle else None,
                **({'verified_text': actual} if text_verified else {}),
                'reason': str(exc)[:350] + (' The change may already have happened. Inspect again; do not automatically retry.' if unknown else '')}
