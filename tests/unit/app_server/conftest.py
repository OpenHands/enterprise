from unittest.mock import AsyncMock, patch

import pytest

from server.services.proxy_allowlist import PURPOSE_MCP, invalidate_allowlist_cache
from storage.proxy_allowlist_store import ProxyAllowlistStore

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
    with patch('storage.proxy_allowlist_store.a_session_maker', async_session_maker):
        for host in APPROVED_MCP_HOSTS:
            await ProxyAllowlistStore.create(
                {
                    'purpose': PURPOSE_MCP,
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


@pytest.fixture
def public_skills_allowed(monkeypatch):
    policy = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'openhands.app_server.app_conversation.app_conversation_service_base.instance_public_skills_enabled',
        policy,
    )
    return policy
