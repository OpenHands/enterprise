"""Route-level tests for Organization > Sandbox Access (OHE-4441).

Authorization runs through the real ``require_permission``; grants and the
org's allowlist go to the test database. The spec catalog is a preset spec
service, wrapped the way the app wraps it, and CPU/memory come from an
in-process fake runtime-api reached through the real ``WarmRuntimeAdminService``.
"""

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox import docker_sandbox_spec_service
from openhands.app_server.sandbox.docker_sandbox_service import DockerSandboxService
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    SandboxSpecAccess,
    ScopedSandboxSpecService,
)
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.instance_admin import instance_admin_router
from server.routes.org_sandbox_access import (
    org_sandbox_access_router,
    sandbox_spec_service_dependency,
    validate_org_sandbox_access_enabled,
)
from server.services.warm_runtime_admin_service import WarmRuntimeAdminService
from server.utils.saas_sandbox_spec_access import SaasSandboxSpecAccess
from storage import sandbox_spec_access_store as store
from storage.audit_event import AuditEvent
from storage.org import Org
from tests.unit.fake_runtime_api import API_KEY, create_fake_runtime_api

USER_ID = str(uuid.uuid4())
CATALOG = ['standard', 'build-tools', 'data-science', 'theirs']
RESOURCES = {
    'standard': {'limits': {'cpu': '2', 'memory': '4Gi'}},
    'build-tools': {'requests': {'cpu': '4', 'memory': '8Gi'}},
}


def url(org_id) -> str:
    return f'/api/organizations/{org_id}/sandbox-access'


@contextmanager
def acting_as(org_role: str | None = None, *, super_admin: bool = False):
    role = None
    if org_role is not None:
        role = MagicMock()
        role.name = org_role
    super_role = MagicMock() if super_admin else None
    if super_role is not None:
        super_role.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=role),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=super_role),
        ),
    ):
        yield


class _CallerOrgOnly(SandboxSpecAccess):
    """The request's own scoping: here it hides everything but ``standard``,
    to show the page reads the path org's grants, not the caller's view."""

    async def filter_accessible(self, spec_ids):
        return {spec_id for spec_id in spec_ids if spec_id == 'standard'}


@pytest.fixture
def runtime_api(monkeypatch, async_session_maker):
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.setenv('SANDBOX_API_KEY', API_KEY)
    app = create_fake_runtime_api()
    for name in CATALOG:
        app.state.configs[name] = {
            'image': f'ghcr.io/acme/{name}:1',
            'working_dir': '/w',
            'environment': {},
            'resources': RESOURCES.get(name),
        }
    service = WarmRuntimeAdminService(transport=httpx.ASGITransport(app=app))
    with (
        patch('server.routes.org_sandbox_access.warm_runtime_admin_service', service),
        patch('server.routes.org_sandbox_access.a_session_maker', async_session_maker),
    ):
        yield app


def make_client(
    flag_on: bool = True, catalog: PresetSandboxSpecService | None = None
) -> AsyncClient:
    app = FastAPI()
    app.include_router(org_sandbox_access_router)
    app.include_router(instance_admin_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    if catalog is None:
        catalog = PresetSandboxSpecService(
            specs=[
                SandboxSpecInfo(id=name, name=name, command=None) for name in CATALOG
            ]
        )
    app.dependency_overrides[sandbox_spec_service_dependency.dependency] = lambda: (
        ScopedSandboxSpecService(delegate=catalog, access=_CallerOrgOnly())
    )
    if flag_on:
        app.dependency_overrides[validate_org_sandbox_access_enabled] = lambda: None
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.fixture
def client(runtime_api):
    return make_client()


@pytest.fixture
async def org(create_org, async_session_maker):
    """The org; another org owns the private spec ``theirs``."""
    mine, theirs = create_org(), create_org()
    async with async_session_maker() as session:
        await store.set_rule(session, 'theirs', True, [theirs.id])
        await session.commit()
    return mine


def _policy(session_maker, org_id):
    with session_maker() as session:
        row = session.get(Org, org_id)
        assert row is not None
        return row.allowed_sandbox_spec_names, row.default_sandbox_spec_name


async def test_saved_docker_default_survives_image_upgrade(
    runtime_api, org, async_session_maker, monkeypatch
):
    old_image = 'ghcr.io/openhands/agent-server:1.68.0-python'
    new_image = 'ghcr.io/openhands/agent-server:1.69.0-python'
    monkeypatch.setattr(
        docker_sandbox_spec_service, 'get_agent_server_image', lambda: old_image
    )
    catalog = PresetSandboxSpecService(
        docker_sandbox_spec_service.get_default_sandbox_specs()
    )
    async with make_client(catalog=catalog) as client:
        with acting_as('admin'):
            saved = await client.put(
                url(org.id),
                json={
                    'allowed_sandbox_spec_names': [old_image],
                    'default_sandbox_spec_name': old_image,
                },
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()['default_sandbox_spec_name'] == old_image

        monkeypatch.setattr(
            docker_sandbox_spec_service, 'get_agent_server_image', lambda: new_image
        )
        stock_spec = docker_sandbox_spec_service.get_default_sandbox_specs()[0]
        named_spec = SandboxSpecInfo(id='new-custom-image', command=None)
        catalog.specs = [stock_spec, named_spec]
        with acting_as('admin'):
            loaded = await client.get(url(org.id))

    user = SimpleNamespace(
        resolver_org_id=org.id,
        get_user_id=AsyncMock(return_value=USER_ID),
        get_agent_profile_sandbox_spec_id=AsyncMock(return_value=None),
    )
    docker = MagicMock()
    docker.containers.list.return_value = []
    docker.containers.run.return_value.status = 'running'
    docker.containers.run.return_value.attrs = {
        'Config': {'Env': []},
        'NetworkSettings': {'Ports': {}},
    }
    async with async_session_maker() as session:
        scoped = ScopedSandboxSpecService(
            delegate=catalog,
            access=SaasSandboxSpecAccess(db_session=session, user_context=user),
        )
        service = DockerSandboxService(
            sandbox_spec_service=scoped,
            user_context=user,
            db_session=session,
            container_name_prefix='test-',
            host_port=3000,
            container_url_pattern='http://localhost:{port}',
            mounts=[],
            exposed_ports=[],
            health_check_path=None,
            httpx_client=AsyncMock(),
            max_num_sandboxes=3,
            docker_client=docker,
        )
        started = await service.start_sandbox()
        assert started.sandbox_spec_id == new_image
        assert docker.containers.run.call_args.kwargs['image'] == new_image

        assert loaded.status_code == 200, loaded.text
        assert loaded.json()['restricted'] is True
        assert loaded.json()['default_sandbox_spec_name'] == new_image
        assert {spec['id'] for spec in loaded.json()['specs'] if spec['allowed']} == {
            new_image
        }

        with pytest.raises(SandboxError) as refused:
            await service.start_sandbox(named_spec.id)
        assert refused.value.status_code == 422
        assert docker.containers.run.call_count == 1

        # Even a preset with the same concrete image does not inherit the
        # policy when the deployment stops offering its generated default.
        catalog.specs = [
            stock_spec.model_copy(update={'follows_deployment_agent_server': False})
        ]
        with pytest.raises(SandboxError, match='No sandbox specs are available'):
            await service.start_sandbox()
        assert docker.containers.run.call_count == 1


async def test_unsaved_policy_lists_every_granted_spec_as_allowed(client, org):
    with acting_as('admin'):
        resp = await client.get(url(org.id))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['restricted'] is False
    assert body['default_sandbox_spec_name'] is None
    assert body['specs'] == [
        {
            'id': 'build-tools',
            'display_name': 'build-tools',
            'cpu': '4',
            'memory': '8Gi',
            'allowed': True,
            'is_default': False,
        },
        {
            'id': 'data-science',
            'display_name': 'data-science',
            'cpu': None,
            'memory': None,
            'allowed': True,
            'is_default': False,
        },
        {
            'id': 'standard',
            'display_name': 'standard',
            'cpu': '2',
            'memory': '4Gi',
            'allowed': True,
            'is_default': False,
        },
    ]


async def test_save_stores_allowlist_and_default_together(client, org, session_maker):
    with acting_as('admin'):
        resp = await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': ['standard', 'build-tools'],
                'default_sandbox_spec_name': 'standard',
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['restricted'] is True
    assert body['default_sandbox_spec_name'] == 'standard'
    assert {s['id']: (s['allowed'], s['is_default']) for s in body['specs']} == {
        'build-tools': (True, False),
        'data-science': (False, False),
        'standard': (True, True),
    }
    assert _policy(session_maker, org.id) == (['build-tools', 'standard'], 'standard')


@pytest.mark.parametrize(
    'body',
    [
        # Another org's private spec.
        {'allowed_sandbox_spec_names': ['standard', 'theirs'],
         'default_sandbox_spec_name': 'standard'},
        {'allowed_sandbox_spec_names': None, 'default_sandbox_spec_name': 'theirs'},
        # Not offered by the deployment.
        {'allowed_sandbox_spec_names': ['standard', 'gone'],
         'default_sandbox_spec_name': 'standard'},
        # Default outside the allowlist, or missing.
        {'allowed_sandbox_spec_names': ['standard'],
         'default_sandbox_spec_name': 'data-science'},
        {'allowed_sandbox_spec_names': ['standard'],
         'default_sandbox_spec_name': None},
        {'allowed_sandbox_spec_names': [], 'default_sandbox_spec_name': None},
    ],
)  # fmt: skip
async def test_invalid_choices_are_refused_and_nothing_changes(
    client, org, session_maker, body
):
    with acting_as('admin'):
        saved = await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': ['standard', 'build-tools'],
                'default_sandbox_spec_name': 'build-tools',
            },
        )
        assert saved.status_code == 200, saved.text

        resp = await client.put(url(org.id), json=body)

    assert resp.status_code == 422, resp.text
    assert _policy(session_maker, org.id) == (
        ['build-tools', 'standard'],
        'build-tools',
    )


async def test_allowlist_is_required_in_the_body(client, org):
    with acting_as('admin'):
        resp = await client.put(
            url(org.id), json={'default_sandbox_spec_name': 'standard'}
        )

    assert resp.status_code == 422


async def test_null_allowlist_restores_unrestricted_use(client, org, session_maker):
    with acting_as('admin'):
        await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': ['standard'],
                'default_sandbox_spec_name': 'standard',
            },
        )
        resp = await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': None,
                'default_sandbox_spec_name': 'data-science',
            },
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()['restricted'] is False
    assert _policy(session_maker, org.id) == (None, 'data-science')


async def test_default_that_lost_its_grant_is_not_shown_as_chosen(
    client, org, async_session_maker
):
    async with async_session_maker() as session:
        await store.set_rule(session, 'build-tools', True, [org.id])
        await session.commit()
    with acting_as('admin'):
        await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': ['standard', 'build-tools'],
                'default_sandbox_spec_name': 'build-tools',
            },
        )
    async with async_session_maker() as session:
        await store.set_rule(session, 'build-tools', True, [])  # revoked
        await session.commit()

    with acting_as('admin'):
        resp = await client.get(url(org.id))

    body = resp.json()
    assert body['default_sandbox_spec_name'] is None
    assert [s['id'] for s in body['specs']] == ['data-science', 'standard']


@pytest.mark.parametrize('method', ['get', 'put'])
async def test_members_are_forbidden(client, org, session_maker, method):
    kwargs = (
        {
            'json': {
                'allowed_sandbox_spec_names': ['standard'],
                'default_sandbox_spec_name': 'standard',
            }
        }
        if method == 'put'
        else {}
    )
    with acting_as('member'):
        resp = await getattr(client, method)(url(org.id), **kwargs)

    assert resp.status_code == 403
    assert _policy(session_maker, org.id) == (None, None)


async def test_personal_workspace_is_refused(client):
    # A personal workspace shares its id with the user who owns it.
    with acting_as('owner'):
        resp = await client.get(url(USER_ID))

    assert resp.status_code == 403
    assert 'team organization' in resp.json()['detail']


async def test_page_is_off_while_the_flag_is_off(runtime_api, org):
    client = make_client(flag_on=False)
    with (
        acting_as('admin'),
        patch(
            'server.routes.org_sandbox_access.feature_flag_service.resolve',
            AsyncMock(return_value=False),
        ) as resolve,
    ):
        resp = await client.get(url(org.id))

    assert resp.status_code == 403
    assert 'turned off' in resp.json()['detail']
    resolve.assert_awaited_once_with('ENABLE_ORG_SANDBOX_SPECS')


async def test_specs_without_runtime_api_have_no_resources(
    monkeypatch, async_session_maker, org
):
    # Compose: no runtime-api, so the page shows names only.
    monkeypatch.delenv('SANDBOX_REMOTE_RUNTIME_API_URL', raising=False)
    with (
        patch('server.routes.org_sandbox_access.a_session_maker', async_session_maker),
        acting_as('admin'),
    ):
        resp = await make_client().get(url(org.id))

    assert resp.status_code == 200, resp.text
    assert {(s['cpu'], s['memory']) for s in resp.json()['specs']} == {(None, None)}


async def test_private_specs_do_not_use_the_catalog_limit(
    monkeypatch, runtime_api, create_org, async_session_maker
):
    monkeypatch.setitem(
        globals(), 'CATALOG', ['private-a', 'private-b', 'standard', 'build-tools']
    )
    monkeypatch.setattr('server.routes.org_sandbox_access._PAGE_SIZE', 1)
    monkeypatch.setattr('server.routes.org_sandbox_access._MAX_SPECS', 2)
    mine, other = create_org(), create_org()
    async with async_session_maker() as session:
        for spec_name in ('private-a', 'private-b'):
            await store.set_rule(session, spec_name, True, [other.id])
        await session.commit()

    async with make_client() as client:
        with acting_as('admin'):
            response = await client.get(url(mine.id))
            assert response.status_code == 200
            assert {item['id'] for item in response.json()['specs']} == {
                'standard',
                'build-tools',
            }
            saved = await client.put(
                url(mine.id),
                json={
                    'allowed_sandbox_spec_names': ['build-tools'],
                    'default_sandbox_spec_name': 'build-tools',
                },
            )
            assert saved.status_code == 200, saved.text


async def test_only_super_admin_can_reset_sandbox_policy_with_org_editing_off(
    runtime_api, org, async_session_maker, session_maker
):
    async with async_session_maker() as session:
        await store.save_org_spec_policy(
            session, org.id, ['standard'], 'standard', CATALOG
        )
        await store.delete_rule(session, 'standard')
        await session.commit()
    assert _policy(session_maker, org.id) == ([], None)
    path = f'/api/admin/organizations/{org.id}/sandbox-access'
    async with make_client(flag_on=False) as client:
        with (
            patch('server.routes.instance_admin.a_session_maker', async_session_maker),
            patch(
                'server.routes.org_sandbox_access.feature_flag_service.resolve',
                AsyncMock(return_value=False),
            ),
        ):
            with acting_as('admin'):
                assert (await client.delete(path)).status_code == 403
            with acting_as(super_admin=True):
                assert (await client.delete(path)).status_code == 204
    assert _policy(session_maker, org.id) == (None, None)


@pytest.fixture
def audit_log(monkeypatch, async_session_maker):
    """The audit log on the test database, for an Admin signed in with a browser."""
    for module in ('audit_event_store', 'org_store'):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    role = MagicMock()
    role.name = 'admin'
    monkeypatch.setattr(
        'server.services.audit_service.get_user_org_role', AsyncMock(return_value=role)
    )
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value='alice@acme.org')
    user_auth.is_service_account.return_value = False
    monkeypatch.setattr(
        'server.services.audit_service.get_user_auth', AsyncMock(return_value=user_auth)
    )

    async def events():
        async with async_session_maker() as session:
            rows = await session.scalars(select(AuditEvent).order_by(AuditEvent.id))
            return list(rows)

    return events


async def test_saving_sandbox_access_is_recorded_as_an_org_update(
    client, org, audit_log
):
    # Act
    with acting_as('admin'):
        resp = await client.put(
            url(org.id),
            json={
                'allowed_sandbox_spec_names': ['standard', 'build-tools'],
                'default_sandbox_spec_name': 'standard',
            },
        )

    # Assert
    assert resp.status_code == 200, resp.text
    (event,) = await audit_log()
    assert (event.action, event.category) == ('org.updated', 'organization')
    assert (event.target_type, event.target_id, event.target_name) == (
        'org',
        str(org.id),
        org.name,
    )
    assert (event.actor_email, event.actor_role) == ('alice@acme.org', 'admin')
    assert event.changes == [
        {
            'field': 'allowed_sandbox_spec_names',
            'old': None,
            'new': ['build-tools', 'standard'],
        },
        {'field': 'default_sandbox_spec_name', 'old': None, 'new': 'standard'},
    ]


async def test_saving_the_sandbox_access_an_org_already_has_records_nothing(
    client, org, audit_log
):
    # Arrange
    body = {
        'allowed_sandbox_spec_names': ['standard'],
        'default_sandbox_spec_name': 'standard',
    }
    with acting_as('admin'):
        await client.put(url(org.id), json=body)

        # Act
        resp = await client.put(url(org.id), json=body)

    # Assert
    assert resp.status_code == 200, resp.text
    assert len(await audit_log()) == 1
