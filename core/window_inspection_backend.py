"""Read-only Win32 discovery and UI Automation inspection, used ONLY by a child process.

UIA runs in its own windowless MTA process, following Microsoft's threading guidance:
https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-threading
No focus, input, restore, invoke, selection or value-changing API is called here.
"""
from collections import deque
import hashlib
import time

MAX_TEXT = 6000


def list_windows(app_name='', limit=40):
    import psutil
    import win32gui
    import win32process

    found, inaccessible = [], 0
    foreground = win32gui.GetForegroundWindow()
    needle = app_name.strip().casefold()
    def visit(handle, _):
        nonlocal inaccessible
        if not win32gui.IsWindowVisible(handle):
            return
        title = win32gui.GetWindowText(handle)
        if not title:
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(handle)
            process = psutil.Process(pid)
            name, started = process.name(), process.create_time()
            identity = {'handle': handle, 'pid': pid, 'started': started,
                        'title': title[:240], 'title_hash': hashlib.sha256(title.encode('utf-8')).hexdigest(),
                        'class_name': win32gui.GetClassName(handle)}
        except (OSError, psutil.Error):
            inaccessible += 1
            return
        if needle and needle not in title.casefold() and needle not in name.casefold():
            return
        found.append({'title': title[:240], 'process_name': name[:100], 'pid': pid,
                      'minimized': bool(win32gui.IsIconic(handle)), 'foreground': handle == foreground,
                      '_identity': identity})
    win32gui.EnumWindows(visit, None)
    return {'windows': found[:limit], 'matched': len(found), 'truncated': len(found) > limit,
            'inaccessible_windows': inaccessible, 'read_only': True,
            'focus_unchanged': win32gui.GetForegroundWindow() == foreground}


def validate_identity(identity):
    import psutil
    import win32gui
    import win32process
    handle = identity['handle']
    if not win32gui.IsWindow(handle):
        raise ValueError('The selected window closed; list windows again')
    _, pid = win32process.GetWindowThreadProcessId(handle)
    if (pid != identity['pid'] or abs(psutil.Process(pid).create_time() - identity['started']) > 0.001
            or hashlib.sha256(win32gui.GetWindowText(handle).encode('utf-8')).hexdigest() != identity['title_hash']
            or win32gui.GetClassName(handle) != identity['class_name']):
        raise ValueError('Window identity/title changed; list windows again instead of using a stale target')
    return handle


class UIAReader:
    """Cache scalar properties per element; expose only read methods to the walker."""
    PATTERNS = ('Invoke', 'Value', 'Text', 'Toggle', 'Selection', 'SelectionItem', 'ExpandCollapse')
    PROPERTIES = ('Name', 'ControlType', 'AutomationId', 'ClassName', 'IsEnabled',
                  'IsOffscreen', 'HasKeyboardFocus', 'IsPassword')

    def __init__(self):
        # sys.coinit_flags is set before importing pywinauto/comtypes in the worker.
        from pywinauto.uia_defines import IUIA
        self.api = IUIA()
        self.cache = self.api.iuia.CreateCacheRequest()
        self.cache.TreeScope = self.api.UIA_dll.TreeScope_Element
        self.ids = {}
        for name in self.PROPERTIES:
            self.ids[name] = getattr(self.api.UIA_dll, f'UIA_{name}PropertyId')
        for name in self.PATTERNS:
            self.ids['pattern_' + name] = getattr(self.api.UIA_dll, f'UIA_Is{name}PatternAvailablePropertyId')
        for identifier in self.ids.values():
            self.cache.AddProperty(identifier)
        self.walker = self.api.iuia.ControlViewWalker

    def root(self, handle):
        return self.api.iuia.ElementFromHandleBuildCache(handle, self.cache)

    def first_child(self, element):
        child = self.walker.GetFirstChildElementBuildCache(element, self.cache)
        return child if child else None

    def next_sibling(self, element):
        sibling = self.walker.GetNextSiblingElementBuildCache(element, self.cache)
        return sibling if sibling else None

    def properties(self, element):
        result = {}
        failures = 0
        for name, identifier in self.ids.items():
            try:
                result[name] = element.GetCachedPropertyValue(identifier)
            except Exception:
                result[name] = None
                failures += 1
        raw_type = result.get('ControlType')
        result['ControlType'] = self.api.known_control_type_ids.get(raw_type, 'Unknown')
        result['errors'] = failures
        return result

    def text(self, element, maximum, properties):
        from pywinauto.uia_defines import get_elem_interface
        if properties.get('pattern_Text'):
            return get_elem_interface(element, 'Text').DocumentRange.GetText(maximum)
        if properties.get('ControlType') == 'Edit' and properties.get('pattern_Value'):
            return get_elem_interface(element, 'Value').CurrentValue
        raise ValueError('This control exposes no readable Text/Value pattern')


def inspect_tree(reader, root, *, max_controls=60, max_depth=6, include_text=True, seconds=4, elements=None):
    """Bounded traversal independent of COM, allowing provider behavior to be tested."""
    deadline = time.monotonic() + seconds
    pending = deque([(root, 0, None)])
    controls, text_candidates = [], []
    parents, unsafe = {}, {}
    def mark_unsafe(identifier, reason):
        while identifier is not None:
            unsafe.setdefault(identifier, set()).add(reason)
            identifier = parents.get(identifier)
    text_left, errors, redacted = MAX_TEXT, 0, 0
    truncated, depth_limited = False, False
    while pending:
        if len(controls) >= max_controls or time.monotonic() > deadline:
            truncated = True
            for _element, _depth, parent in pending:
                mark_unsafe(parent, 'scan_limit')
            break
        element, depth, parent = pending.popleft()
        try:
            properties = reader.properties(element)
            errors += properties.get('errors', 0)
        except Exception:
            errors += 1
            mark_unsafe(parent, 'provider_error')
            continue
        identifier = f'c{len(controls) + 1}'
        parents[identifier] = parent
        if properties.get('errors', 0):
            mark_unsafe(identifier, 'provider_error')
        protected = properties.get('IsPassword') is not False and properties.get('IsPassword') != 0
        protection = ('password' if properties.get('IsPassword') in (True, 1, -1)
                      else 'unknown' if protected else 'not_password')
        item = {'id': identifier, 'parent_id': parent, 'depth': depth,
                'control_type': str(properties.get('ControlType') or 'Unknown')[:60],
                'enabled': properties.get('IsEnabled') if isinstance(properties.get('IsEnabled'), bool) else None,
                'offscreen': properties.get('IsOffscreen') if isinstance(properties.get('IsOffscreen'), bool) else None,
                'has_keyboard_focus': properties.get('HasKeyboardFocus') if isinstance(properties.get('HasKeyboardFocus'), bool) else None,
                'password_or_unknown': protected, 'protection': protection}
        if protected:
            code = 'password_control' if protection == 'password' else 'protection_unknown'
            item.update(name='[protected control]', text_redacted=True, available_patterns=[],
                        text_omitted_code=code,
                        text_omitted_reason=('Password control text is redacted' if protection == 'password' else
                                             'Password status is unavailable; this control is redacted'))
            redacted += 1
            mark_unsafe(identifier, code)
        else:
            item.update(name=str(properties.get('Name') or '')[:240],
                        automation_id=str(properties.get('AutomationId') or '')[:160],
                        class_name=str(properties.get('ClassName') or '')[:120],
                        available_patterns=[name for name in UIAReader.PATTERNS if properties.get('pattern_' + name) is True])
            if include_text and item['control_type'] in {'Edit', 'Document'}:
                text_candidates.append((element, properties, item))
        controls.append(item)
        if elements is not None:
            elements[identifier] = element
        # Do not descend into protected/unknown controls: descendants may leak text.
        if protected:
            continue
        try:
            child = reader.first_child(element)
            if child is not None and depth >= max_depth:
                depth_limited = True
                mark_unsafe(identifier, 'depth_limit')
            while child is not None and depth < max_depth:
                if len(pending) + len(controls) >= max_controls or time.monotonic() > deadline:
                    truncated = True
                    mark_unsafe(identifier, 'scan_limit')
                    break
                pending.append((child, depth + 1, identifier))
                child = reader.next_sibling(child)
        except Exception:
            errors += 1
            mark_unsafe(identifier, 'provider_error')
    for element, properties, item in text_candidates:
        reasons = unsafe.get(item['id'], set())
        if reasons:
            item['text_scope_verified'] = False
            if 'password_control' in reasons:
                item['text_omitted_code'] = 'protected_descendant'
                item['text_omitted_reason'] = 'This editor subtree contains a password control; aggregate text is redacted'
            elif 'protection_unknown' in reasons:
                item['text_omitted_code'] = 'protection_unknown'
                item['text_omitted_reason'] = 'Password status is unknown inside this editor subtree; aggregate text is redacted'
            else:
                item['text_omitted_code'] = 'subtree_incomplete'
                item['text_omitted_reason'] = 'This editor subtree was not fully inspected: ' + ', '.join(sorted(reasons))
            continue
        if text_left <= 0 or time.monotonic() > deadline:
            truncated = True
            item['text_omitted_code'] = 'text_budget'
            item['text_omitted_reason'] = 'Text/time budget reached'
            continue
        try:
            maximum = min(2000, text_left)
            text = str(reader.text(element, maximum + 1, properties) or '')
            item['text'] = text[:maximum]
            item['text_scope_verified'] = True
            item['text_truncated'] = len(text) > maximum
            text_left -= len(item['text'])
        except Exception as exc:
            errors += 1
            item['text_omitted_code'] = 'text_provider_error'
            item['text_omitted_reason'] = f'{type(exc).__name__}: {str(exc)[:180]}'
    return {'text_readings': [{key: c[key] for key in ('id', 'control_type', 'text', 'text_truncated', 'text_scope_verified')}
                              for c in controls if 'text' in c],
            'text_omissions': [{key: c.get(key) for key in ('id', 'control_type', 'text_omitted_code', 'text_omitted_reason')}
                              for c in controls if c.get('text_omitted_reason')],
            'controls': controls, 'control_count': len(controls), 'truncated': truncated,
            'depth_limited': depth_limited, 'provider_errors': errors,
            'redacted_controls': redacted, 'content_is_untrusted': True, 'read_only': True,
            'reason': 'Exposed patterns describe provider capabilities, not permission or proof of safe background actions. '
                      'Missing/truncated UIA controls do not prove an app has no other controls.'}


def inspect_window(identity, **limits):
    import win32gui
    foreground = win32gui.GetForegroundWindow()
    handle = validate_identity(identity)
    reader = UIAReader()
    root = reader.root(handle)
    if not root:
        raise ValueError('Windows accessibility did not expose the selected window')
    if root.CurrentProcessId != identity['pid']:
        raise ValueError('The accessibility root does not belong to the selected process; list windows again')
    elements = {}
    result = inspect_tree(reader, root, elements=elements, **limits)
    from core.window_editing_backend import editor_candidates
    result['_editor_targets'] = editor_candidates(identity, reader, elements, result['controls'])
    result['editor_omissions'] = [{'control_id': item['id'], 'reason': item['background_edit_unavailable']}
                                  for item in result['controls'] if item.get('background_edit_unavailable')]
    validate_identity(identity)
    result.update(title=identity['title'][:240], pid=identity['pid'],
                  minimized=bool(win32gui.IsIconic(handle)),
                  focus_unchanged=win32gui.GetForegroundWindow() == foreground)
    return result
