import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from core.browser_reporting import readable_browser_quotes


PAGE = 'Practice received\n\nName: Alex\n\nLanguage: ar\n\nConfirmed: True'


def result(page=PAGE, status='success'):
    return {'agent': 'os_agent', 'status': 'succeeded', 'summary': 'The practice form was received.',
            'evidence': [{'tool': 'browser_click', 'status': status,
                          'result': json.dumps({'text': page})}]}


def test_json_escaped_receipt_is_restored_from_observed_page():
    source = f'Sir, the page confirms: {json.dumps(PAGE)}.'
    assert readable_browser_quotes(source, [result()]) == f'Sir, the page confirms: "{PAGE}".'
    assert readable_browser_quotes(source, [result(PAGE + '\n\nReset page')]) == f'Sir, the page confirms: "{PAGE}".'


@pytest.mark.parametrize('text', [r'The path is "C:\new\test.txt".',
                                r'Write the literal string "first\nsecond".',
                                'Ordinary prose, مرحبا, español.',
                                r'Unquoted first\nsecond',
                                r'Quoted "invented\nreceipt"'])
def test_prose_paths_code_and_unobserved_quotes_are_unchanged(text):
    assert readable_browser_quotes(text, [result()]) == text


def test_literal_backslashes_in_the_actual_page_are_not_reinterpreted():
    text = r'The page says "first\nsecond".'
    assert readable_browser_quotes(text, [result(r'first\nsecond')]) == text


def test_structured_output_and_explicit_code_quotes_keep_their_escapes():
    for text in [json.dumps({'receipt': PAGE}), '```json\n' + json.dumps({'receipt': PAGE}) + '\n```',
                 'The encoded string is `' + json.dumps(PAGE) + '`.']:
        assert readable_browser_quotes(text, [result()]) == text


def test_missing_failed_or_truncated_evidence_does_not_authorize_unescaping():
    text = json.dumps(PAGE)
    assert readable_browser_quotes(text, []) == text
    assert readable_browser_quotes(text, [result(status='error')]) == text
    broken = result()
    broken['evidence'][0]['result'] = '{"text": "unfinished'
    assert readable_browser_quotes(text, [broken]) == text


@pytest.mark.asyncio
async def test_supervisor_final_reply_repairs_only_grounded_browser_quote(monkeypatch):
    from core.nodes import supervisor_node
    driver = MagicMock()
    driver.bind.return_value = driver
    driver.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({
        'next': 'FINISH', 'synthesis': 'Sir, the page confirms: ' + json.dumps(PAGE)})))
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: driver)
    output = await supervisor_node.run_supervisor({'goal': 'What did the practice page confirm?',
        'dispatch_count': 1, 'completed_subtasks': [result()]})
    assert output['messages'][0].content == 'Sir, the page confirms: "' + PAGE + '"'
