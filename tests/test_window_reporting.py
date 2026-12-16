import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.agent_contracts import record_evidence
from core.window_reporting import compact_inspection_evidence, summarize_editor_inspection


def payload(text='JARVIS WINDOW INSPECTION TEST', **extra):
    return {'status': 'success', 'action': 'inspect_window', 'read_only': True, 'control_count': 20,
            'truncated': True, 'depth_limited': False, 'provider_errors': 0, 'redacted_controls': 0,
            'text_readings': [{'id': 'c2', 'control_type': 'Document', 'text': text,
                               'text_scope_verified': True, 'text_truncated': False}],
            'controls': [{'id': str(i), 'name': name, 'control_type': 'Button', 'protection': 'not_password'}
                         for i, name in enumerate(['Minimize', 'Maximize', 'Close'])], **extra}


def record(data):
    evidence = record_evidence('inspect_window', 'read', {}, json.dumps(data))
    return {'status': 'succeeded', 'agent': 'os_agent', 'summary': 'The editor is protected.',
            'evidence': [evidence.model_dump()], 'remaining_work': []}


def test_large_inspection_evidence_remains_complete_json_with_text_and_diagnostics():
    data = payload(text='x' * 6000)
    data['controls'] *= 100
    value = compact_inspection_evidence(data)
    assert len(value) <= 5800
    saved = json.loads(value)
    assert saved['text_readings'][0]['text'] and saved['truncated']
    assert saved['text_readings'][0]['text_truncated']
    assert json.loads(record(data)['evidence'][0]['result'])['redacted_controls'] == 0


def test_grounded_editor_text_overrides_invented_protection_claim():
    result = record(payload())
    summarize_editor_inspection(result, 'Read its editor text and tell me 3 controls')
    assert result['status'] == 'succeeded' and result['inspection_checked']
    assert 'JARVIS WINDOW INSPECTION TEST' in result['summary']
    assert 'protected' not in result['summary'].lower()
    assert all(name in result['summary'] for name in ('Minimize', 'Maximize', 'Close'))
    assert 'partially inspected' in result['summary']


@pytest.mark.parametrize('code,reason', [
    ('subtree_incomplete', 'This editor subtree was not fully inspected: scan_limit'),
    ('protection_unknown', 'Password status is unknown inside this editor subtree'),
    ('protected_descendant', 'This editor subtree contains a password control'),
    ('text_provider_error', 'COMError: provider unavailable')])
def test_missing_text_keeps_exact_omission_reason_and_marks_partial(code, reason):
    result = record(payload(text_readings=[], text_omissions=[{'text_omitted_code': code, 'text_omitted_reason': reason}]))
    summarize_editor_inspection(result, 'Read the editor text')
    assert result['status'] == 'partial' and result['remaining_work']
    assert reason in result['summary']


def test_verified_empty_editor_is_not_reported_as_unreadable():
    result = record(payload(text=''))
    summarize_editor_inspection(result, 'Read the editor text')
    assert result['status'] == 'succeeded' and '(empty)' in result['summary']


def test_listing_alone_cannot_satisfy_editor_read_request():
    result = {'status': 'succeeded', 'evidence': [{'tool': 'list_windows', 'status': 'success', 'result': '{}'}]}
    summarize_editor_inspection(result, 'Read the editor text')
    assert result['status'] == 'partial' and 'no editor text was inspected' in result['summary']


@pytest.mark.asyncio
async def test_supervisor_does_not_ask_model_to_rewrite_grounded_inspection(monkeypatch):
    from core.nodes import supervisor_node
    result = record(payload())
    result['task_id'] = 't1'
    summarize_editor_inspection(result, 'Read editor text and tell me three controls')
    driver = MagicMock(ainvoke=AsyncMock(side_effect=AssertionError('No second model synthesis')))
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    output = await supervisor_node.run_supervisor({'goal': 'Read editor text and tell me three controls',
        'dispatch_count': 1, 'task_plan': [{'id': 't1', 'agent': 'os_agent', 'task': 'Inspect Notepad', 'depends_on': []}],
        'completed_subtasks': [result]})
    assert output['messages'][0].content == result['summary']
    driver.ainvoke.assert_not_awaited()


def test_read_only_inspection_plans_merge_but_desktop_mutations_do_not():
    from core.task_plan import consolidate_window_inspection_plan
    def task(i, text):
        return {'id': i, 'agent': 'os_agent', 'task': text, 'depends_on': []}
    steps = [task('t1', 'Read the Notepad editor text'), task('t2', 'List three exposed controls')]
    goal = 'Inspect Notepad, read its editor text and list three controls without changing anything'
    assert consolidate_window_inspection_plan(steps, goal) == [{**steps[0], 'task': goal}]
    mixed = [steps[0], task('t2', 'Close the Notepad window')]
    assert consolidate_window_inspection_plan(mixed, 'Read Notepad editor text then close its window') == mixed
