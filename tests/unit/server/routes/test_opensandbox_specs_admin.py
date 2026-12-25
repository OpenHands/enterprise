"""The sandbox spec admin API for OpenSandbox, and with both providers set up."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opensandbox.exceptions import SandboxApiException
from sqlalchemy import select, update

from openhands.app_server.sandbox.opensandbox_api import OpenSandboxApi
from openhands.app_server.sandbox.opensandbox_spec_store import (
    StoredOpenSandboxSpec,
    StoredOpenSandboxTemplate,
)
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.user_auth import get_user_id
from server.routes import warm_runtimes
from server.services import opensandbox_spec_admin_service
from server.services.warm_runtime_admin_service import WarmRuntimeAdminService
from storage import sandbox_spec_access_store
from tests.unit.app_server.test_opensandbox_templates import (
    FakeOpenSandbox,
    _templates,
)
from tests.unit.fake_runtime_api import API_KEY, create_fake_runtime_api

BASE = '/api/admin/warm-runtimes'
OPENSANDBOX = {'provider': 'opensandbox'}
REMOTE = {'provider': 'remote'}
FIELDS = {
    'working_dir': '/workspace/project',
    'environment': {'A': 'b'},
    'resources': {'limits': {'cpu': '4', 'memory': '8Gi', 'ephemeral_storage': '32Gi'}},
}


@pytest.fixture
def server():
    fake = FakeOpenSandbox()

    @asynccontextmanager
    async def manager(self):
        yield fake

    with patch.object(OpenSandboxApi, 'manager', manager):
        yield fake


@pytest.fixture
def audit():
    with patch.object(warm_runtimes, 'record_audit_event', AsyncMock()) as record:
        yield record


@pytest.fixture
def client(server, audit, async_session_maker, monkeypatch):
    """OpenSandbox gets the new sandboxes, and runtime-api keeps its own."""
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.setenv('SANDBOX_API_KEY', API_KEY)
    config = SimpleNamespace(
        sandbox_providers=[
            SimpleNamespace(backend='opensandbox'),
            SimpleNamespace(backend='remote'),
        ]
    )
    remote = WarmRuntimeAdminService(
        transport=httpx.ASGITransport(app=create_fake_runtime_api())
    )
    superadmin = MagicMock()
    superadmin.name = 'admin'
    templates = _templates()
    app = FastAPI()
    app.include_router(warm_runtimes.warm_runtime_admin_router)
    app.dependency_overrides[get_user_id] = lambda: str(uuid.uuid4())
    with (
        patch.object(warm_runtimes, 'warm_runtime_admin_service', remote),
        patch.object(warm_runtimes, 'a_session_maker', async_session_maker),
        patch.object(warm_runtimes, 'get_global_config', return_value=config),
        patch.object(
            warm_runtimes, 'get_opensandbox_templates', return_value=templates
        ),
        patch.object(
            opensandbox_spec_admin_service,
            'get_opensandbox_templates',
            return_value=templates,
        ),
        patch(
            'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=superadmin),
        ),
    ):
        yield AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


async def _set_state(session_maker, template_id, state, error=None):
    async with session_maker() as session:
        await session.execute(
            update(StoredOpenSandboxTemplate)
            .where(StoredOpenSandboxTemplate.id == template_id)
            .values(state=state, error=error)
        )
        await session.commit()


async def _config(client, name):
    configs = (await client.get(BASE)).json()['configs']
    return next(config for config in configs if config['name'] == name)


async def test_the_active_provider_answers_by_default(client):
    listed = (await client.get(BASE)).json()

    assert listed['provider'] == 'opensandbox'
    assert listed['default_image'] == get_agent_server_image()
    [default] = listed['configs']
    assert (default['name'], default['image']) == ('default', None)
    assert default['source'] == 'built_in'
    remote = (await client.get(BASE, params=REMOTE)).json()
    assert (remote['provider'], remote['configs']) == ('remote', [])


async def test_a_new_spec_is_built(client, server, async_session_maker, audit):
    created = await client.post(BASE, json={'name': 'large', **FIELDS})

    assert created.status_code == 201
    build = created.json()['build']
    assert (build['id'], build['state']) == ('tpl-1', 'building')
    assert build['sandboxes_use'] is None
    assert server.requests['tpl-1'].resource_limits == {
        'cpu': '4',
        'memory': '8Gi',
        'disk': '32Gi',
    }
    event = audit.await_args.kwargs
    assert event['target_name'] == 'large (OpenSandbox)'

    await _set_state(async_session_maker, 'tpl-1', 'ready')
    config = await _config(client, 'large')
    assert config['environment'] == {'A': 'b'}
    assert config['build']['sandboxes_use'] == 'this'


async def test_an_edit_keeps_the_previous_template_in_use(client, async_session_maker):
    await client.post(BASE, json={'name': 'large', **FIELDS})
    await _set_state(async_session_maker, 'tpl-1', 'ready')

    updated = await client.put(
        f'{BASE}/large', json={**FIELDS, 'image': 'registry.example.com/mine:2'}
    )

    build = updated.json()['build']
    assert (build['id'], build['state']) == ('tpl-2', 'building')
    assert build['sandboxes_use'] == 'previous'


async def test_the_test_of_a_spec_is_its_build(client, server, async_session_maker):
    await client.post(BASE, json={'name': 'large', **FIELDS})
    path = f'{BASE}/large/test'

    assert (await client.post(path)).json() == {'id': 'tpl-1'}
    assert (await client.get(f'{path}/tpl-1')).json()['status'] == 'starting'
    await _set_state(async_session_maker, 'tpl-1', 'failed', 'manifest unknown')
    failed = (await client.get(f'{path}/tpl-1')).json()
    assert (failed['status'], failed['detail']) == ('failed', 'manifest unknown')

    # Asking again reports the same build, unless a new one is wanted.
    assert (await client.post(path)).json() == {'id': 'tpl-1'}
    rebuilt = await client.post(path, params={'rebuild': True})
    assert rebuilt.json() == {'id': 'tpl-2'}
    # Leaving the page does not stop the build.
    assert (await client.delete(f'{path}/tpl-2')).status_code == 204
    assert 'tpl-2' in server.ids
    assert (await client.get(f'{BASE}/default/test/tpl-2')).status_code == 404


@pytest.mark.parametrize(
    ('change', 'detail'),
    [
        ({'count': 2}, 'do not support: count'),
        ({'command': ['bash']}, 'do not support: command'),
        ({'egress_group': 'restricted'}, 'does not support egress groups'),
        ({'resources': {'requests': {'cpu': '1'}}}, 'resources.requests'),
        ({'resources': {'limits': {'memory': '8 GB'}}}, 'Invalid memory'),
        ({'resources': {'limits': {'cpu': '500m'}}}, 'Invalid cpu'),
    ],
)
async def test_refuses_what_opensandbox_would_ignore(
    client, server, async_session_maker, change, detail
):
    response = await client.post(BASE, json={'name': 'large', **FIELDS, **change})

    assert response.status_code in (409, 422)
    assert detail in response.json()['detail']
    assert server.ids == []


@pytest.mark.parametrize(('answer', 'status'), [(400, 422), (503, 502)])
async def test_a_spec_that_cannot_be_built_is_not_saved(
    client, server, async_session_maker, answer, status
):
    server.create_error = SandboxApiException('no', status_code=answer)

    response = await client.post(BASE, json={'name': 'large', **FIELDS})

    assert response.status_code == status
    async with async_session_maker() as session:
        names = list(await session.scalars(select(StoredOpenSandboxSpec.name)))
    assert 'large' not in names


async def test_the_default_spec_cannot_be_deleted(client):
    await client.get(BASE)

    response = await client.delete(f'{BASE}/default')

    assert response.status_code == 409
    assert (await _config(client, 'default'))['name'] == 'default'


async def test_runtime_api_specs_need_an_image(client):
    response = await client.post(BASE, params=REMOTE, json={'name': 'old', **FIELDS})

    assert response.status_code == 422


async def test_an_access_rule_holds_for_both_providers(client, async_session_maker):
    body = {'name': 'large', **FIELDS, 'image': 'registry.example.com/mine:1'}
    for provider in (REMOTE, OPENSANDBOX):
        created = await client.post(BASE, params=provider, json=body)
        assert created.status_code == 201
    await client.put(
        f'{BASE}/large/access', params=REMOTE, json={'is_private': True, 'org_ids': []}
    )
    assert (await _config(client, 'large'))['is_private'] is True

    async def rules():
        async with async_session_maker() as session:
            found = await sandbox_spec_access_store.list_rules(session)
        return [rule.sandbox_name for rule in found]

    # The rule goes with the last spec of its name.
    await client.delete(f'{BASE}/large', params=REMOTE)
    assert await rules() == ['large']
    await client.delete(f'{BASE}/large', params=OPENSANDBOX)
    assert await rules() == []
