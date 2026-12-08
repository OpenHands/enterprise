from unittest.mock import patch

import pytest

from server.services.mcp_server_allowlist import invalidate_allowlist_cache
from storage.mcp_server_allowlist_store import McpServerAllowlistStore

APPROVED_MCP_HOSTS = (
    '*.example.com',
    'mcp.atlassian.example',
    'mcp.sonar.example',
    'mcp.corp.internal',
)


@pytest.fixture
async def approved_mcp_hosts(async_session_maker, monkeypatch):
    """The MCP hosts the MCP route tests connect to, on the allowlist.

    The routes refuse a server that is not on the list, so a test that is about
    something else lists its host first. The test database starts empty.
    """
    monkeypatch.delenv('MCP_TEST_ALLOW_LOCAL_TARGETS', raising=False)
    invalidate_allowlist_cache()
    with patch(
        'storage.mcp_server_allowlist_store.a_session_maker', async_session_maker
    ):
        for host in APPROVED_MCP_HOSTS:
            await McpServerAllowlistStore.create(
                {
                    'scheme': 'https',
                    'host_pattern': host,
                    'port': 443,
                    'path_prefix': '/',
                    'description': None,
                    'enabled': True,
                },
                created_by='test',
            )
        yield
    invalidate_allowlist_cache()
