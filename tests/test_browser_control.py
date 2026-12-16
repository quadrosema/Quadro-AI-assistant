import asyncio
import hashlib
import json
from pathlib import Path
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage
from playwright.async_api import async_playwright
from core.agent_contracts import Execution, current_execution
from core.browser_workspace import BrowserWorkspace, http_url
from core.control_policy import policy
from tools.browser_control_demo import make_server, DOWNLOAD_BYTES


@pytest.fixture
def local_site():
    server = make_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest_asyncio.fixture
async def browser_space(tmp_path, monkeypatch):
    from core import browser_workspace
    from tools import browser_control
    root = tmp_path / 'transfers'
    root.mkdir()
    monkeypatch.setattr(browser_workspace, 'TRANSFER_ROOT', root)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, downloads_path=str(root))
        space = BrowserWorkspace()
        space.browser = browser
        monkeypatch.setattr(browser_control, 'workspace', space)
        token = current_execution.set(Execution(deadline=time.monotonic() + 120, max_calls=30,
                                                 owner='chat_test', user_goal='Local test'))
        policy.set_enabled(True)
        try:
            yield space
        finally:
            current_execution.reset(token)
            await space.close()
            await browser.close()


def ref(result, label):
    matches = [c['reference'] for c in result['controls'] if c['label'] == label]
    assert len(matches) == 1, result
    return matches[0]


@pytest.mark.asyncio
async def test_real_hidden_browser_form_sequence_and_stale_controls(browser_space, local_site):
    space = browser_space
    page = await space.execute('browser_open', url=local_site)
    assert page['status'] == 'success' and page['content_is_untrusted']
    original = ref(page, 'Submit practice')
    page = await space.execute('browser_fill', reference=ref(page, 'Your name'), value='Alex')
    assert page['status'] == 'success'
    stale = await space.execute('browser_click', reference=original)
    assert stale['status'] == 'error' and 'Stale' in stale['reason']
    page = await space.execute('browser_inspect')
    page = await space.execute('browser_select', reference=ref(page, 'Language'), value='ar')
    page = await space.execute('browser_check', reference=ref(page, 'Confirm practice'), checked=True)
    page = await space.execute('browser_click', reference=ref(page, 'Submit practice'))
    assert page['status'] == 'success' and 'Practice received' in page['text']
    assert 'Name: Alex' in page['text'] and 'Language: ar' in page['text'] and 'Confirmed: True' in page['text']


@pytest.mark.asyncio
async def test_chat_isolation_no_shared_cookies_and_cannot_reuse_refs(browser_space, local_site):
    page = await browser_space.execute('browser_open', url=local_site)
    reference = ref(page, 'Your name')
    await browser_space.sessions['chat_test'].page.evaluate("document.cookie='secret=one'")
    current_execution.get().owner = 'chat_other'
    missing = await browser_space.execute('browser_inspect')
    assert missing['status'] == 'error' and 'No browser page' in missing['reason']
    await browser_space.execute('browser_open', url=local_site)
    other = browser_space.sessions['chat_other'].page
    assert await other.evaluate('document.cookie') == ''
    result = await browser_space.execute('browser_fill', reference=reference, value='bad')
    assert result['status'] == 'error'


@pytest.mark.asyncio
async def test_real_download_verifies_bytes_and_refuses_overwrite(browser_space, local_site, tmp_path):
    page = await browser_space.execute('browser_open', url=local_site)
    target = tmp_path / 'download.txt'
    result = await browser_space.execute('browser_download', reference=ref(page, 'Download test file'), destination=str(target))
    assert result['status'] == 'success', result
    assert result['verified'] and target.read_bytes() == DOWNLOAD_BYTES
    assert result['sha256'] == hashlib.sha256(DOWNLOAD_BYTES).hexdigest()
    page = await browser_space.execute('browser_inspect')
    result = await browser_space.execute('browser_download', reference=ref(page, 'Download test file'), destination=str(target))
    assert result['status'] == 'blocked' and target.read_bytes() == DOWNLOAD_BYTES


@pytest.mark.asyncio
async def test_upload_requires_current_user_path_and_server_confirms_receipt(browser_space, local_site, tmp_path):
    source = tmp_path / 'upload.txt'
    source.write_bytes(b'UPLOAD TEST')
    page = await browser_space.execute('browser_open', url=local_site)
    result = await browser_space.execute('browser_upload', reference=ref(page, 'Practice file'), path=str(source))
    assert result['status'] == 'blocked' and 'current request' in result['reason']
    current_execution.get().user_goal = f'Upload {source} to the practice page and submit it'
    page = await browser_space.execute('browser_inspect')
    page = await browser_space.execute('browser_upload', reference=ref(page, 'Practice file'), path=str(source))
    assert page['status'] == 'success', page
    result = await browser_space.execute('browser_click', reference=ref(page, 'Upload practice'))
    assert 'Upload received' in result['text'] and 'Bytes: 11' in result['text']
    assert hashlib.sha256(b'UPLOAD TEST').hexdigest() in result['text']


@pytest.mark.parametrize('url', ['file:///C:/Windows/win.ini', 'javascript:alert(1)', 'mailto:x@example.com',
                                 'steam://run/123', 'https://user:password@example.com', 'data:text/html,bad'])
def test_unsafe_schemes_and_embedded_credentials_are_blocked(url):
    with pytest.raises(PermissionError):
        http_url(url)


@pytest.mark.asyncio
async def test_passwords_external_protocols_and_private_uploads_blocked(browser_space, local_site, tmp_path):
    await browser_space.execute('browser_open', url=local_site)
    session = browser_space.sessions['chat_test']
    await session.page.set_content('<label>Password<input type="password" value="secret"></label>'
                                   '<a href="mailto:recipient@example.com">External</a>'
                                   '<label>File<input type="file"></label>')
    page = await browser_space.execute('browser_inspect')
    assert 'secret' not in json.dumps(page)
    result = await browser_space.execute('browser_fill', reference=ref(page, 'Password'), value='new-secret')
    assert result['status'] == 'blocked'
    page = await browser_space.execute('browser_inspect')
    result = await browser_space.execute('browser_click', reference=ref(page, 'External'))
    assert result['status'] == 'blocked'
    source = tmp_path / '.env'
    source.write_text('secret', encoding='utf-8')
    current_execution.get().user_goal = f'Upload {source}'
    page = await browser_space.execute('browser_inspect')
    result = await browser_space.execute('browser_upload', reference=ref(page, 'File'), path=str(source))
    assert result['status'] == 'blocked'


@pytest.mark.asyncio
async def test_missing_owner_cannot_access_any_page(browser_space, local_site):
    await browser_space.execute('browser_open', url=local_site)
    current_execution.get().owner = ''
    assert (await browser_space.execute('browser_inspect'))['status'] == 'blocked'


@pytest.mark.asyncio
async def test_cancelled_interaction_closes_page_and_discards_old_handles(browser_space, local_site, monkeypatch):
    await browser_space.execute('browser_open', url=local_site)
    entered = asyncio.Event()
    async def waiting(_session):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(browser_space, '_snapshot', waiting)
    task = asyncio.create_task(browser_space.execute('browser_inspect'))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not browser_space.has_session('chat_test')


@pytest.mark.asyncio
async def test_closed_and_idle_sessions_cannot_be_reused(browser_space, local_site):
    await browser_space.execute('browser_open', url=local_site)
    browser_space.sessions['chat_test'].touched = time.monotonic() - 2000
    assert (await browser_space.execute('browser_inspect'))['status'] == 'error'
    await browser_space.execute('browser_open', url=local_site)
    assert (await browser_space.execute('browser_close'))['status'] == 'success'
    assert not browser_space.has_session('chat_test')


@pytest.mark.asyncio
async def test_changed_control_semantics_and_detached_elements_require_new_inspection(browser_space, local_site):
    page = await browser_space.execute('browser_open', url=local_site)
    button = ref(page, 'Submit practice')
    await browser_space.sessions['chat_test'].page.locator('button').first.evaluate("el => el.textContent='Delete everything'")
    result = await browser_space.execute('browser_click', reference=button)
    assert result['status'] == 'error' and 'Stale' in result['reason']


@pytest.mark.asyncio
async def test_session_count_is_bounded_and_oldest_chat_is_evicted(browser_space, local_site):
    for index in range(5):
        current_execution.get().owner = f'chat_{index}'
        assert (await browser_space.execute('browser_open', url=local_site))['status'] == 'success'
    assert len(browser_space.sessions) == 4 and not browser_space.has_session('chat_0')


@pytest.mark.asyncio
async def test_popups_are_closed_without_replacing_current_target(browser_space, local_site):
    await browser_space.execute('browser_open', url=local_site)
    session = browser_space.sessions['chat_test']
    async with session.page.expect_popup() as event:
        await session.page.evaluate("window.open('/?popup=1')")
    popup = await event.value
    if not popup.is_closed():
        await popup.wait_for_event('close', timeout=3000)
    assert session.context.pages == [session.page]


@pytest.mark.asyncio
async def test_download_cannot_write_into_managed_vault(browser_space, local_site, tmp_path, monkeypatch):
    vault = tmp_path / 'vault'
    vault.mkdir()
    monkeypatch.setenv('OBSIDIAN_VAULT_ROOT', str(vault))
    page = await browser_space.execute('browser_open', url=local_site)
    result = await browser_space.execute('browser_download', reference=ref(page, 'Download test file'),
                                         destination=str(vault / 'bad.txt'))
    assert result['status'] == 'blocked' and not list(vault.iterdir())


@pytest.mark.asyncio
async def test_actual_os_subgraph_operates_browser_without_desktop_tools(browser_space, local_site, monkeypatch):
    from core.nodes import os_agent
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=[
        AIMessage(content='', tool_calls=[{'id': 'open', 'name': 'browser_open', 'args': {'url': local_site}}]),
        *[AIMessage(content='', tool_calls=[{'id': f'inspect{i}', 'name': 'browser_inspect', 'args': {}}]) for i in range(4)],
        AIMessage(content='The practice page is open in the background.')])
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    result = await os_agent.run_os_agent({'goal': f'Open {local_site} in the background browser', 'session_id': 'os_chat'})
    outcome = result['completed_subtasks'][0]
    assert outcome['status'] == 'succeeded', outcome
    assert [e['tool'] for e in outcome['evidence']] == ['browser_open'] + ['browser_inspect'] * 4
    assert browser_space.has_session('os_chat')


@pytest.mark.asyncio
async def test_fragmented_live_style_plan_downloads_through_coordinator_and_os(browser_space, local_site, tmp_path, monkeypatch):
    from core.nodes import supervisor_node, os_agent
    from core.state import JarvisState
    from langgraph.graph import StateGraph, END
    from langchain_core.messages import ToolMessage
    target = tmp_path / 'browser-download.txt'
    goal = f'In your background browser open {local_site}. Download the test file and save it as {target}.'
    plan = [{'id': 't1', 'agent': 'os_agent', 'task': f'Open {local_site} in the background browser', 'depends_on': []},
            {'id': 't2', 'agent': 'os_agent', 'task': f'Download the test file to {target}', 'depends_on': ['t1']}]
    coordinator = MagicMock()
    coordinator.bind.return_value = coordinator
    coordinator.ainvoke = AsyncMock(side_effect=[
        AIMessage(content=json.dumps({'next': 'os_agent', 'task_id': 't1', 'task': plan[0]['task'], 'plan': plan})),
        AIMessage(content=json.dumps({'next': 'FINISH', 'synthesis': 'The file was downloaded and verified.'}))])
    calls = []
    async def interact(messages):
        calls.append(messages)
        assert goal in messages[1].content
        if len(calls) == 1:
            return AIMessage(content='', tool_calls=[{'id': 'open', 'name': 'browser_open', 'args': {'url': local_site}}])
        if len(calls) == 2:
            assert isinstance(messages[-1], ToolMessage)
            snapshot = json.loads(messages[-1].content)
            return AIMessage(content='', tool_calls=[{'id': 'download', 'name': 'browser_download',
                'args': {'reference': ref(snapshot, 'Download test file'), 'destination': str(target)}}])
        return AIMessage(content='The file was downloaded and verified.')
    driver = MagicMock()
    driver.bind_tools.return_value = driver
    driver.ainvoke = AsyncMock(side_effect=interact)
    monkeypatch.setattr(supervisor_node, 'get_driver', lambda: coordinator)
    monkeypatch.setattr(os_agent, 'get_driver', lambda: driver)
    graph = StateGraph(JarvisState)
    graph.add_node('supervisor', supervisor_node.run_supervisor)
    graph.add_node('os_agent', os_agent.run_os_agent)
    graph.set_entry_point('supervisor')
    graph.add_conditional_edges('supervisor', lambda state: state['next_agent'], {'os_agent': 'os_agent', 'FINISH': END})
    graph.add_edge('os_agent', 'supervisor')
    result = await graph.compile().ainvoke({'goal': goal, 'session_id': 'download_chat', 'completed_subtasks': []})
    assert len(result['task_plan']) == len(result['completed_subtasks']) == 1
    record = result['completed_subtasks'][0]
    assert record['status'] == 'succeeded', record
    assert [e['tool'] for e in record['evidence']] == ['browser_open', 'browser_download']
    assert target.read_bytes() == DOWNLOAD_BYTES
