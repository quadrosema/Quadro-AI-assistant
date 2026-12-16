"""Bounded, cancellation-friendly JSON fetching for search and weather."""
import asyncio
import json
import httpx

REQUEST_DEADLINE = 8.0
MAX_JSON_BYTES = 1024 * 1024


async def fetch_json(url, user_agent, *, params=None, trust_env=True, follow_redirects=True):
    async def request():
        timeout = httpx.Timeout(connect=3.0, read=4.0, write=4.0, pool=3.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=follow_redirects,
                                     trust_env=trust_env) as client:
            async with client.stream('GET', url, params=params, headers={'User-Agent': user_agent}) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_JSON_BYTES:
                        raise ValueError('JSON response exceeded the size limit')
                    body.extend(chunk)
                return json.loads(body)
    # Read timeouts alone do not stop a server trickling bytes indefinitely.
    return await asyncio.wait_for(request(), timeout=REQUEST_DEADLINE)
