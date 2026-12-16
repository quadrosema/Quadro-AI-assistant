import asyncio
import json
import httpx
import pytest
from core import http_fetch
from tools import browser_tools


@pytest.mark.parametrize('cancel', [False, True])
def test_stalled_body_keeps_loop_responsive_and_closes_connection(monkeypatch, cancel):
    async def scenario():
        ready, disconnected = asyncio.Event(), asyncio.Event()
        handlers = set()
        async def serve(reader, writer):
            handlers.add(asyncio.current_task())
            try:
                await reader.readuntil(b'\r\n\r\n')
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{')
                await writer.drain()
                ready.set()
                await reader.read()
                disconnected.set()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.discard(asyncio.current_task())
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        real_client = httpx.AsyncClient
        monkeypatch.setattr(http_fetch.httpx, 'AsyncClient', lambda **kw: real_client(**{**kw, 'trust_env': False}))
        monkeypatch.setattr(http_fetch, 'REQUEST_DEADLINE', .6)
        task = asyncio.create_task(http_fetch.fetch_json(f'http://127.0.0.1:{port}', 'test'))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            ticks = 0
            for _ in range(5):
                await asyncio.sleep(.01)
                ticks += 1
            assert ticks == 5 and not task.done()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await task
            await asyncio.wait_for(disconnected.wait(), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            server.close()
            await server.wait_closed()
            for handler in list(handlers):
                handler.cancel()
            await asyncio.gather(*list(handlers), return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize('status,body,limit,error', [
    (200, b'{"ok":true}', 100, None),
    (503, b'error', 100, httpx.HTTPStatusError),
    (200, b'not json', 100, ValueError),
    (200, b'{"large":"abcdef"}', 5, ValueError),
])
def test_response_handling_and_cleanup(monkeypatch, status, body, limit, error):
    response = httpx.Response(status, content=body)
    transport = httpx.MockTransport(lambda req: response)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(http_fetch.httpx, 'AsyncClient', lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setattr(http_fetch, 'MAX_JSON_BYTES', limit)
    if error:
        with pytest.raises(error):
            asyncio.run(http_fetch.fetch_json('https://example.test', 'test'))
    else:
        assert asyncio.run(http_fetch.fetch_json('https://example.test', 'test')) == {'ok': True}
    assert response.is_closed


def test_weather_timeout_falls_back_to_searxng_without_wikipedia(monkeypatch):
    calls = []
    async def fail(url, user_agent):
        calls.append(url)
        raise asyncio.TimeoutError('test deadline')
    monkeypatch.setattr(browser_tools, 'fetch_json', fail)
    async def search(query, category, language, max_age_days):
        calls.append('searxng')
        return {'status': 'error', 'reason': 'Search unavailable'}
    monkeypatch.setattr(browser_tools, 'search_web', search)
    result = json.loads(asyncio.run(browser_tools.web_search.ainvoke({'query': 'weather in Amman'})))
    assert result['status'] == 'error'
    assert len(calls) == 2
    assert 'wttr.in' in calls[0] and calls[1] == 'searxng'
