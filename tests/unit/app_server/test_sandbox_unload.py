import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from openhands.app_server.sandbox.unload import (
    UNLOAD_TIMEOUT_SECONDS,
    unload_sandbox_conversations,
)

RUNTIME = {'url': 'https://sandbox.example.com/', 'session_api_key': 'live-key'}


def client(*responses):
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.post.side_effect = list(responses)
    return mock


def reply(status: int, body: dict | None = None) -> httpx.Response:
    request = httpx.Request(
        'POST', 'https://sandbox.example.com/api/conversations/unload'
    )
    return httpx.Response(status, json=body or {}, request=request)


@pytest.mark.asyncio
async def test_asks_the_agent_server_with_the_live_key():
    http = client(reply(200, {'unloaded': 2, 'trajectories_pending': 0}))
    await unload_sandbox_conversations('sbx', RUNTIME, http)
    http.post.assert_awaited_once_with(
        'https://sandbox.example.com/api/conversations/unload',
        json={'timeout_seconds': UNLOAD_TIMEOUT_SECONDS},
        headers={'X-Session-API-Key': 'live-key'},
        timeout=UNLOAD_TIMEOUT_SECONDS + 5,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [404, 405])
async def test_older_agent_servers_are_skipped_quietly(status, caplog):
    with caplog.at_level(logging.WARNING):
        await unload_sandbox_conversations('sbx', RUNTIME, client(reply(status)))
    assert not caplog.records


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'outcome', [httpx.ConnectTimeout('slow'), reply(500), reply(200, None)]
)
async def test_failures_never_raise(outcome):
    await unload_sandbox_conversations('sbx', RUNTIME, client(outcome))


@pytest.mark.asyncio
async def test_a_runtime_without_an_address_is_skipped():
    http = client()
    await unload_sandbox_conversations('sbx', {'runtime_id': 'rt'}, http)
    http.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_undelivered_journals_are_logged(caplog):
    http = client(reply(200, {'unloaded': 1, 'trajectories_pending': 2}))
    with caplog.at_level(logging.WARNING):
        await unload_sandbox_conversations('sbx', RUNTIME, http)
    assert 'still holds 2 undelivered trajectory journals' in caplog.text
