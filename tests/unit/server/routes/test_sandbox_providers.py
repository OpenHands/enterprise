"""The super-admin view of the sandbox providers."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.sandbox.routing_sandbox_service import RoutingSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.user_auth import get_user_id
from server.routes import sandbox_providers

BASE = '/api/admin/sandbox-providers'


class FakeProvider:
    """Pages of sandbox statuses."""

    def __init__(self, *pages):
        self.pages = pages

    async def search_sandboxes(self, page_id=None, limit=100):
        index = int(page_id or 0)
        more = index + 1 < len(self.pages)
        return SimpleNamespace(
            items=[SimpleNamespace(status=status) for status in self.pages[index]],
            next_page_id=str(index + 1) if more else None,
        )


@pytest.fixture
def old():
    return FakeProvider(
        [SandboxStatus.RUNNING, SandboxStatus.PAUSED],
        # The conversation is still there, but its sandbox is not.
        [SandboxStatus.MISSING, SandboxStatus.PAUSED],
    )


@pytest.fixture
def role():
    role = MagicMock()
    role.name = 'admin'
    return role


@pytest.fixture
def client(old, role):
    active = SimpleNamespace(backend='opensandbox')
    process = SimpleNamespace(backend=None)
    config = SimpleNamespace(
        sandbox=active,
        sandbox_providers=[active, SimpleNamespace(backend='remote'), process],
    )
    service = MagicMock(spec=RoutingSandboxService)
    service.others = {'remote': old}

    @asynccontextmanager
    async def sandbox_service(state):
        yield service

    app = FastAPI()
    app.include_router(sandbox_providers.sandbox_provider_admin_router)
    app.dependency_overrides[get_user_id] = lambda: str(uuid.uuid4())
    with (
        patch.object(sandbox_providers, 'get_global_config', return_value=config),
        patch.object(sandbox_providers, 'spec_providers', return_value=['remote']),
        patch.object(sandbox_providers, 'get_sandbox_service', sandbox_service),
        patch(
            'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(side_effect=lambda *_: role),
        ),
    ):
        yield AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


async def test_lists_the_providers(client):
    assert (await client.get(BASE)).json() == {
        'providers': [
            {'name': 'opensandbox', 'is_active': True, 'has_specs': False},
            {'name': 'remote', 'is_active': False, 'has_specs': True},
        ]
    }


async def test_counts_the_sandboxes_a_provider_still_has(client):
    count = (await client.get(f'{BASE}/remote/count')).json()

    assert count == {'sandboxes': 3, 'running': 1, 'is_complete': True}


async def test_a_long_count_stops(client, old):
    old.pages = [[SandboxStatus.PAUSED]] * 50

    count = (await client.get(f'{BASE}/remote/count')).json()

    assert count == {
        'sandboxes': sandbox_providers._MAX_PAGES,
        'running': 0,
        'is_complete': False,
    }


async def test_only_counts_a_provider_that_gets_no_new_ones(client):
    assert (await client.get(f'{BASE}/opensandbox/count')).status_code == 404


@pytest.mark.parametrize('path', ['', '/remote/count'])
async def test_needs_a_super_admin(client, role, path):
    role.name = 'nobody'

    assert (await client.get(f'{BASE}{path}')).status_code == 403
