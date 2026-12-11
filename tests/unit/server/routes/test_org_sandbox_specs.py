"""Route-level tests for the sandbox specs Org Admins manage (OHE-4265).

Authorization runs through the real ``require_permission`` and access rules go
to the test database; runtime-api is an in-process fake
(``tests.unit.fake_runtime_api``) reached through the real
``WarmRuntimeAdminService``.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id
from server.routes.org_sandbox_specs import (
    org_sandbox_spec_limits_router,
    org_sandbox_specs_router,
    validate_org_sandbox_specs_enabled,
)
from server.routes.warm_runtimes import warm_runtime_admin_router
from server.services.warm_runtime_admin_service import (
    WarmRuntimeAdminError,
    WarmRuntimeAdminService,
)
from storage.sandbox_spec_access import StoredSandboxSpecAccess
from tests.unit.fake_runtime_api import API_KEY, create_fake_runtime_api

USER_ID = str(uuid.uuid4())
ADMIN_BASE = '/api/admin/warm-runtimes'
LIMITS = '/api/admin/org-sandbox-spec-limits'
BODY = {
    'name': 'team',
    'image': 'ghcr.io/acme/agent-server:1',
    'working_dir': '/workspace',
    'command': ['agent-server'],
    'environment': {'A': 'b'},
    'resources': {
        'requests': {'cpu': '1', 'memory': '2Gi'},
        'limits': {'cpu': '2', 'memory': '4Gi'},
    },
    'idle_seconds': 600,
    'count': 1,
}
INSTALLER_SPEC = {
    'image': 'i',
    'working_dir': '/w',
    'environment': {},
    'source': 'file',
}


def base(org_id) -> str:
    return f'/api/organizations/{org_id}/sandbox-specs'


def fields(**overrides) -> dict:
    """A request body without the name, as an update sends it."""
    return {k: v for k, v in {**BODY, **overrides}.items() if k != 'name'}


@contextmanager
def acting_as(org_role: str | None = None, super_role: str | None = None):
    """Give the caller this org role and this instance role."""

    def role(name: str | None):
        if name is None:
            return None
        mock = MagicMock()
        mock.name = name
        return mock

    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=role(org_role)),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=role(super_role)),
        ),
    ):
        yield


@pytest.fixture
def runtime_api(monkeypatch, async_session_maker):
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.setenv('SANDBOX_API_KEY', API_KEY)
    app = create_fake_runtime_api()
    # A spec a Super Admin saved earlier, so orgs may add their own.
    app.state.configs['base'] = {**INSTALLER_SPEC, 'source': 'db'}
    service = WarmRuntimeAdminService(transport=httpx.ASGITransport(app=app))
    app.state.service = service
    with (
        patch('server.routes.org_sandbox_specs.warm_runtime_admin_service', service),
        patch('server.routes.org_sandbox_specs.a_session_maker', async_session_maker),
        patch('server.routes.warm_runtimes.warm_runtime_admin_service', service),
        patch('server.routes.warm_runtimes.a_session_maker', async_session_maker),
        patch('storage.instance_settings_store.a_session_maker', async_session_maker),
    ):
        yield app


def make_client(flag_on: bool = True) -> AsyncClient:
    app = FastAPI()
    app.include_router(warm_runtime_admin_router)
    app.include_router(org_sandbox_spec_limits_router)
    app.include_router(org_sandbox_specs_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    if flag_on:
        app.dependency_overrides[validate_org_sandbox_specs_enabled] = lambda: None
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.fixture
def client(runtime_api):
    return make_client()


async def set_limits(client: AsyncClient, **limits) -> None:
    with acting_as(super_role='admin'):
        resp = await client.put(LIMITS, json=limits)
    assert resp.status_code == 200, resp.text


ROUTES = [
    ('get', '', {}),
    ('post', '', {'json': BODY}),
    ('put', '/team', {'json': fields()}),
    ('delete', '/team', {}),
]


@pytest.mark.parametrize('method,path,kwargs', ROUTES)
async def test_routes_are_forbidden_while_the_flag_is_off(
    runtime_api, create_org, method, path, kwargs
):
    # Arrange
    org = create_org()
    client = make_client(flag_on=False)

    # Act
    with (
        acting_as(org_role='admin'),
        patch(
            'server.routes.org_sandbox_specs.feature_flag_service.resolve',
            AsyncMock(return_value=False),
        ) as resolve,
    ):
        resp = await getattr(client, method)(base(org.id) + path, **kwargs)

    # Assert
    assert resp.status_code == 403
    assert 'turned off' in resp.json()['detail']
    resolve.assert_awaited_once_with('ENABLE_ORG_SANDBOX_SPECS')
    assert 'team' not in runtime_api.state.configs


@pytest.mark.parametrize('method,path,kwargs', ROUTES)
async def test_members_are_forbidden(
    client, runtime_api, create_org, method, path, kwargs
):
    # Arrange
    org = create_org()

    # Act
    with acting_as(org_role='member'):
        resp = await getattr(client, method)(base(org.id) + path, **kwargs)

    # Assert
    assert resp.status_code == 403
    assert 'team' not in runtime_api.state.configs


async def test_personal_workspace_is_refused(client, runtime_api):
    # Act: a personal workspace shares its id with the user who owns it.
    with acting_as(org_role='owner'):
        resp = await client.post(base(USER_ID), json=BODY)

    # Assert
    assert resp.status_code == 403
    assert 'team organization' in resp.json()['detail']
    assert 'team' not in runtime_api.state.configs


async def test_created_spec_is_private_to_the_org_that_owns_it(
    client, create_org, async_session_maker
):
    # Arrange
    org = create_org()

    # Act
    with acting_as(org_role='admin'):
        created = await client.post(base(org.id), json=BODY)
        listed = await client.get(base(org.id))

    # Assert
    assert created.status_code == 201
    [config] = listed.json()['configs']
    assert (config['name'], config['is_private']) == ('team', True)
    async with async_session_maker() as session:
        rule = await session.get(StoredSandboxSpecAccess, 'team')
    assert (rule.is_private, rule.owner_org_id) == (True, org.id)


async def test_created_spec_gets_the_launch_user_and_an_explicit_warm_count(
    client, runtime_api, create_org
):
    # Arrange
    org = create_org()
    body = {k: v for k, v in BODY.items() if k != 'count'}

    # Act
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=body)

    # Assert: runtime-api would keep its own pool size for a spec without a
    # count, and only hands out warm instances that run as the launch user.
    saved = runtime_api.state.configs['team']
    assert saved['count'] == 0
    assert (saved['run_as_user'], saved['run_as_group'], saved['fs_group']) == (
        10001,
        10001,
        10001,
    )


async def test_another_org_cannot_see_or_change_the_spec(
    client, runtime_api, create_org
):
    # Arrange
    owner, other = create_org(), create_org()
    with acting_as(org_role='admin'):
        await client.post(base(owner.id), json=BODY)

        # Act
        listed = await client.get(base(other.id))
        updated = await client.put(f'{base(other.id)}/team', json=fields(image='x'))
        deleted = await client.delete(f'{base(other.id)}/team')

    # Assert
    assert listed.json()['configs'] == []
    assert (updated.status_code, deleted.status_code) == (404, 404)
    assert runtime_api.state.configs['team']['image'] == BODY['image']


async def test_a_spec_only_super_admins_manage_is_out_of_reach(
    client, runtime_api, create_org
):
    # Arrange
    org = create_org()

    # Act
    with acting_as(org_role='admin'):
        updated = await client.put(f'{base(org.id)}/base', json=fields())
        deleted = await client.delete(f'{base(org.id)}/base')

    # Assert
    assert (updated.status_code, deleted.status_code) == (404, 404)
    assert 'base' in runtime_api.state.configs


@pytest.mark.parametrize('is_private', [True, False], ids=['shared', 'made-public'])
async def test_a_spec_a_super_admin_opens_to_others_leaves_its_owners_hands(
    client, create_org, is_private
):
    # Arrange
    owner, other = create_org(), create_org()
    with acting_as(org_role='admin'):
        await client.post(base(owner.id), json=BODY)
    with acting_as(super_role='admin'):
        await client.put(
            f'{ADMIN_BASE}/team/access',
            json={'is_private': is_private, 'org_ids': [str(owner.id), str(other.id)]},
        )

    # Act
    with acting_as(org_role='admin'):
        listed = await client.get(base(owner.id))
        updated = await client.put(f'{base(owner.id)}/team', json=fields())

    # Assert
    assert listed.json()['configs'] == []
    assert updated.status_code == 404


async def test_a_name_that_is_taken_conflicts(client, create_org):
    # Arrange
    org = create_org()

    # Act
    with acting_as(org_role='admin'):
        resp = await client.post(base(org.id), json={**BODY, 'name': 'base'})

    # Assert
    assert resp.status_code == 409


@pytest.mark.parametrize(
    'configs', [{}, {'baked': INSTALLER_SPEC}], ids=['no-specs', 'installer-specs']
)
async def test_create_waits_until_a_super_admin_has_saved_a_spec(
    client, runtime_api, create_org, configs
):
    # Arrange: without overlay mode, the first saved spec would replace the
    # installer's specs for every org.
    runtime_api.state.configs.clear()
    runtime_api.state.configs.update(configs)
    org = create_org()

    # Act
    with acting_as(org_role='admin'):
        resp = await client.post(base(org.id), json=BODY)

    # Assert
    assert resp.status_code == 409
    assert 'Super Admin must save' in resp.json()['detail']
    assert set(runtime_api.state.configs) == set(configs)


async def test_a_failed_save_leaves_no_access_rule_behind(
    client, runtime_api, create_org, async_session_maker
):
    # Arrange
    org = create_org()
    down = AsyncMock(side_effect=WarmRuntimeAdminError(502, 'runtime-api is down'))

    # Act
    with (
        acting_as(org_role='admin'),
        patch.object(runtime_api.state.service, 'save_config', down),
    ):
        resp = await client.post(base(org.id), json=BODY)

    # Assert
    assert resp.status_code == 502
    async with async_session_maker() as session:
        assert await session.get(StoredSandboxSpecAccess, 'team') is None


async def test_a_leftover_rule_does_not_pass_the_new_spec_to_its_old_owner(
    client, runtime_api, create_org
):
    # Arrange: the old owner's spec was removed in runtime-api directly.
    old_owner, org = create_org(), create_org()
    with acting_as(org_role='admin'):
        await client.post(base(old_owner.id), json=BODY)
        del runtime_api.state.configs['team']

        # Act
        created = await client.post(base(org.id), json=BODY)
        old_owner_list = await client.get(base(old_owner.id))
        new_owner_list = await client.get(base(org.id))

    # Assert
    assert created.status_code == 201
    assert old_owner_list.json()['configs'] == []
    assert [c['name'] for c in new_owner_list.json()['configs']] == ['team']


@pytest.mark.parametrize('role', ['admin', 'owner'])
async def test_limits_are_for_super_admins_to_set(client, role):
    # Act
    with acting_as(org_role=role):
        read = await client.get(LIMITS)
        saved = await client.put(LIMITS, json={'max_specs': 1})

    # Assert
    assert (read.status_code, saved.status_code) == (403, 403)


async def test_limits_are_unset_until_a_super_admin_saves_them(client, create_org):
    # Arrange
    org = create_org()
    limits = {
        'max_specs': 2,
        'max_warm_instances': 1,
        'max_cpu': '2',
        'max_memory': '4Gi',
        'max_idle_seconds': 600,
    }

    # Act
    with acting_as(org_role='admin'):
        before = await client.get(base(org.id))
    await set_limits(client, **limits)
    with acting_as(org_role='admin'):
        after = await client.get(base(org.id))

    # Assert
    assert before.json()['limits'] == dict.fromkeys(limits)
    assert after.json()['limits'] == limits


@pytest.mark.parametrize(
    'limits',
    [
        {'max_cpu': 'abc'},
        {'max_cpu': 'NaN'},
        {'max_memory': '0'},
        {'max_specs': -1},
        {'max_warm_instances': -1},
        {'max_idle_seconds': 0},
    ],
)
async def test_invalid_limits_are_rejected(client, limits):
    # Act
    with acting_as(super_role='admin'):
        resp = await client.put(LIMITS, json=limits)

    # Assert
    assert resp.status_code == 422


@pytest.mark.parametrize(
    'override,message',
    [
        ({'count': 2}, 'Warm instances 2 is above the maximum of 1'),
        (
            {'idle_seconds': 601},
            'Idle timeout (seconds) 601 is above the maximum of 600',
        ),
        (
            {'resources': {'requests': {'cpu': '2500m'}}},
            'CPU request 2500m is above the maximum of 2',
        ),
        (
            {'resources': {'limits': {'cpu': '3'}}},
            'CPU limit 3 is above the maximum of 2',
        ),
        (
            {'resources': {'requests': {'memory': '5Gi'}}},
            'Memory request 5Gi is above the maximum of 4Gi',
        ),
        (
            {'resources': {'limits': {'memory': '4097Mi'}}},
            'Memory limit 4097Mi is above the maximum of 4Gi',
        ),
    ],
)
async def test_a_value_above_its_limit_is_refused_on_create_and_update(
    client, runtime_api, create_org, override, message
):
    # Arrange
    org = create_org()
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=BODY)
    await set_limits(
        client,
        max_warm_instances=1,
        max_cpu='2',
        max_memory='4Gi',
        max_idle_seconds=600,
    )

    # Act
    with acting_as(org_role='admin'):
        created = await client.post(
            base(org.id), json={**BODY, 'name': 'second', **override}
        )
        updated = await client.put(f'{base(org.id)}/team', json=fields(**override))

    # Assert
    for resp in (created, updated):
        assert resp.status_code == 422
        assert message in resp.json()['detail']
    assert 'second' not in runtime_api.state.configs
    assert runtime_api.state.configs['team']['count'] == BODY['count']


async def test_values_at_the_limit_and_values_left_out_are_accepted(client, create_org):
    # Arrange
    org = create_org()
    await set_limits(
        client,
        max_warm_instances=1,
        max_cpu='2',
        max_memory='4Gi',
        max_idle_seconds=600,
    )
    at_the_limit = {
        **BODY,
        'resources': {
            'requests': {'cpu': '2000m', 'memory': '4096Mi'},
            'limits': {'cpu': '2', 'memory': '4Gi'},
        },
    }
    left_out = {'name': 'plain', 'image': 'i', 'working_dir': '/w'}

    # Act
    with acting_as(org_role='admin'):
        first = await client.post(base(org.id), json=at_the_limit)
        second = await client.post(base(org.id), json=left_out)

    # Assert
    assert (first.status_code, second.status_code) == (201, 201)


async def test_the_spec_cap_counts_only_the_orgs_own_specs(client, create_org):
    # Arrange
    org, other = create_org(), create_org()
    await set_limits(client, max_specs=1)
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=BODY)

        # Act
        over = await client.post(base(org.id), json={**BODY, 'name': 'second'})
        elsewhere = await client.post(base(other.id), json={**BODY, 'name': 'theirs'})
        await client.delete(f'{base(org.id)}/team')
        after_delete = await client.post(base(org.id), json={**BODY, 'name': 'second'})

    # Assert
    assert over.status_code == 422
    assert 'sandbox spec limit of 1' in over.json()['detail']
    assert (elsewhere.status_code, after_delete.status_code) == (201, 201)


@pytest.mark.parametrize(
    'override',
    [
        {'run_as_user': 0},
        {'fs_group': 0},
        {'fuse_s3_mount': True},
        {'persistent_storage_size': '500Gi'},
        {'resources': {'limits': {'ephemeral_storage': '500Gi'}}},
        {'resources': {'limits': {'cpu': 'abc'}}},
        {'resources': {'requests': {'memory': 'NaN'}}},
        {'count': -1},
        {'idle_seconds': 0},
    ],
)
async def test_fields_kept_for_super_admins_and_bad_values_are_rejected(
    client, runtime_api, create_org, override
):
    # Arrange
    org = create_org()

    # Act
    with acting_as(org_role='admin'):
        resp = await client.post(base(org.id), json={**BODY, **override})

    # Assert
    assert resp.status_code == 422
    assert 'team' not in runtime_api.state.configs


async def test_update_keeps_what_only_a_super_admin_can_set(
    client, runtime_api, create_org
):
    # Arrange
    org = create_org()
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=BODY)
    with acting_as(super_role='admin'):
        await client.put(
            f'{ADMIN_BASE}/team',
            json={
                **fields(),
                'resources': {
                    'requests': {'cpu': '1', 'ephemeral_storage': '10Gi'},
                    'limits': {'memory': '4Gi', 'ephemeral_storage': '20Gi'},
                },
                'persistent_storage_size': '50Gi',
                'run_as_user': 1234,
                'fuse_s3_mount': True,
            },
        )

    # Act
    with acting_as(org_role='admin'):
        resp = await client.put(
            f'{base(org.id)}/team',
            json={
                'image': 'ghcr.io/acme/agent-server:2',
                'working_dir': '/workspace',
                'resources': {'limits': {'memory': '3Gi'}},
            },
        )

    # Assert: the Org Admin's fields are replaced, the rest carried over.
    assert resp.status_code == 200
    saved = runtime_api.state.configs['team']
    assert saved['image'] == 'ghcr.io/acme/agent-server:2'
    assert saved['resources'] == {
        'requests': {'ephemeral_storage': '10Gi'},
        'limits': {'memory': '3Gi', 'ephemeral_storage': '20Gi'},
    }
    assert 'idle_seconds' not in saved
    assert saved['count'] == 0
    assert saved['persistent_storage_size'] == '50Gi'
    assert saved['run_as_user'] == 1234
    assert saved['fuse_s3_mount'] is True


async def test_delete_removes_the_spec_and_its_access_rule(
    client, runtime_api, create_org, async_session_maker
):
    # Arrange
    org = create_org()
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=BODY)

        # Act
        resp = await client.delete(f'{base(org.id)}/team')

    # Assert
    assert resp.status_code == 204
    assert 'team' not in runtime_api.state.configs
    async with async_session_maker() as session:
        assert await session.get(StoredSandboxSpecAccess, 'team') is None


async def _org_spec_a_super_admin_grouped(client, runtime_api, org) -> None:
    with acting_as(org_role='admin'):
        created = await client.post(base(org.id), json=BODY)
    assert created.status_code == 201, created.text
    runtime_api.state.egress_groups = ['restricted']
    with acting_as(super_role='admin'):
        grouped = await client.put(
            f'{ADMIN_BASE}/team', json=fields(count=0, egress_group='restricted')
        )
    assert grouped.status_code == 200, grouped.text


async def test_an_org_admin_cannot_delete_a_grouped_spec(
    client, runtime_api, create_org, async_session_maker
):
    # Arrange: deleting would let the stable name come back without the group.
    org = create_org()
    await _org_spec_a_super_admin_grouped(client, runtime_api, org)

    # Act
    with acting_as(org_role='admin'):
        resp = await client.delete(f'{base(org.id)}/team')

    # Assert
    assert resp.status_code == 409
    assert 'restricted' in resp.json()['detail']
    assert 'Super Admin' in resp.json()['detail']
    assert runtime_api.state.configs['team']['egress_group'] == 'restricted'
    async with async_session_maker() as session:
        assert await session.get(StoredSandboxSpecAccess, 'team') is not None


async def test_an_org_admin_deletes_the_spec_once_its_group_is_removed(
    client, runtime_api, create_org, async_session_maker
):
    # Arrange
    org = create_org()
    await _org_spec_a_super_admin_grouped(client, runtime_api, org)
    with acting_as(super_role='admin'):
        ungrouped = await client.put(f'{ADMIN_BASE}/team', json=fields(count=0))
    assert ungrouped.status_code == 200, ungrouped.text

    # Act
    with acting_as(org_role='admin'):
        resp = await client.delete(f'{base(org.id)}/team')

    # Assert
    assert resp.status_code == 204
    assert 'team' not in runtime_api.state.configs
    async with async_session_maker() as session:
        assert await session.get(StoredSandboxSpecAccess, 'team') is None


async def test_the_group_is_read_from_runtime_api_on_every_delete(
    client, runtime_api, create_org
):
    # Arrange: the group is set in runtime-api after anything Enterprise saw.
    org = create_org()
    with acting_as(org_role='admin'):
        await client.post(base(org.id), json=BODY)
        await client.get(base(org.id))
    runtime_api.state.configs['team']['egress_group'] = 'restricted'

    # Act
    with acting_as(org_role='admin'):
        resp = await client.delete(f'{base(org.id)}/team')

    # Assert
    assert resp.status_code == 409
    assert 'team' in runtime_api.state.configs


async def test_another_org_still_gets_not_found_for_a_grouped_spec(
    client, runtime_api, create_org
):
    # Arrange
    owner, other = create_org(), create_org()
    await _org_spec_a_super_admin_grouped(client, runtime_api, owner)

    # Act
    with acting_as(org_role='admin'):
        resp = await client.delete(f'{base(other.id)}/team')

    # Assert: ownership is checked first, so the group is not disclosed.
    assert resp.status_code == 404
    assert 'team' in runtime_api.state.configs


async def test_a_super_admin_can_still_delete_a_grouped_spec(
    client, runtime_api, create_org
):
    # Arrange
    org = create_org()
    await _org_spec_a_super_admin_grouped(client, runtime_api, org)

    # Act
    with acting_as(super_role='admin'):
        resp = await client.delete(f'{ADMIN_BASE}/team')

    # Assert
    assert resp.status_code == 204
    assert 'team' not in runtime_api.state.configs


async def test_super_admins_are_not_limited(client, runtime_api):
    # Arrange
    await set_limits(client, max_specs=0, max_warm_instances=1, max_cpu='2')
    over_every_limit = {
        **BODY,
        'count': 50,
        'resources': {'limits': {'cpu': '64', 'memory': '512Gi'}},
    }

    # Act
    with acting_as(super_role='admin'):
        resp = await client.post(ADMIN_BASE, json=over_every_limit)

    # Assert
    assert resp.status_code == 201
    assert runtime_api.state.configs['team']['count'] == 50
