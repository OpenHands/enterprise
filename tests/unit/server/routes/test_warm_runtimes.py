"""Route-level tests for the super-admin warm runtime CRUD API.

Authorization runs through the real ``require_permission``; runtime-api is an
in-process fake (``tests.unit.fake_runtime_api``) reached through the real
``WarmRuntimeAdminService``.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id
from server.routes.warm_runtimes import (
    TEST_TIMEOUT_SECONDS,
    warm_runtime_admin_router,
)
from server.services.warm_runtime_admin_service import WarmRuntimeAdminService
from tests.unit.fake_runtime_api import API_KEY, create_fake_runtime_api

BASE = '/api/admin/warm-runtimes'
BODY = {
    'name': 'large',
    'image': 'ghcr.io/openhands/agent-server:1',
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
TEST_ID = 'spec-test-' + '0' * 32

# What runtime-api reports about a sandbox that does not start.
TAG_NOT_FOUND = (
    'ErrImagePull: failed to resolve reference '
    '"ghcr.io/openhands/agent-server:1": ghcr.io/openhands/agent-server:1: not found'
)
ACCESS_DENIED = (
    'ErrImagePull: failed to resolve reference "ghcr.io/openhands/agent-server:1": '
    'pull access denied, repository does not exist or may require authorization'
)
NO_ROOM = '0/3 nodes are available: 3 Insufficient cpu.'


@pytest.fixture
def runtime_api(monkeypatch, async_session_maker):
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.setenv('SANDBOX_API_KEY', API_KEY)
    app = create_fake_runtime_api()
    service = WarmRuntimeAdminService(transport=httpx.ASGITransport(app=app))
    with (
        patch('server.routes.warm_runtimes.warm_runtime_admin_service', service),
        patch('server.routes.warm_runtimes.a_session_maker', async_session_maker),
    ):
        yield app


@pytest.fixture
def client(runtime_api):
    app = FastAPI()
    app.include_router(warm_runtime_admin_router)
    app.dependency_overrides[get_user_id] = lambda: str(uuid.uuid4())
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.fixture
def as_super_admin():
    superadmin = MagicMock()
    superadmin.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=superadmin),
        ),
    ):
        yield


@pytest.mark.parametrize(
    'method,path,kwargs',
    [
        ('get', BASE, {}),
        ('post', BASE, {'json': BODY}),
        ('put', f'{BASE}/large', {'json': BODY}),
        ('delete', f'{BASE}/large', {}),
        ('get', f'{BASE}/large/access', {}),
        ('put', f'{BASE}/large/access', {'json': {'is_private': False}}),
        ('post', f'{BASE}/large/test', {}),
        ('get', f'{BASE}/large/test/{TEST_ID}', {}),
        ('delete', f'{BASE}/large/test/{TEST_ID}', {}),
    ],
)
async def test_non_super_admins_are_forbidden(
    client, runtime_api, method, path, kwargs
):
    with patch(
        'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
    ):
        resp = await getattr(client, method)(path, **kwargs)

    assert resp.status_code == 403
    assert runtime_api.state.configs == {}
    assert runtime_api.state.runtimes == {}


async def test_create_then_list_returns_the_saved_config(client, as_super_admin):
    created = await client.post(BASE, json=BODY)
    listed = await client.get(BASE)

    assert created.status_code == 201
    assert created.json()['name'] == 'large'
    assert created.json()['source'] == 'db'
    [config] = listed.json()['configs']
    assert config['resources']['requests']['cpu'] == '1'
    assert config['resources']['limits']['memory'] == '4Gi'
    assert config['idle_seconds'] == 600


async def test_image_pull_secrets_are_saved_and_listed(
    client, as_super_admin, runtime_api
):
    body = {**BODY, 'image_pull_secrets': ['ecr-pull']}

    created = await client.post(BASE, json=body)
    listed = await client.get(BASE)

    assert created.status_code == 201
    assert runtime_api.state.configs['large']['image_pull_secrets'] == ['ecr-pull']
    assert listed.json()['configs'][0]['image_pull_secrets'] == ['ecr-pull']


async def test_create_duplicate_name_conflicts(client, as_super_admin):
    await client.post(BASE, json=BODY)

    resp = await client.post(BASE, json={**BODY, 'image': 'other'})

    assert resp.status_code == 409
    [config] = (await client.get(BASE)).json()['configs']
    assert config['image'] == BODY['image']


async def test_update_replaces_the_config(client, as_super_admin):
    await client.post(BASE, json=BODY)
    update = {k: v for k, v in BODY.items() if k not in ('name', 'resources')}

    resp = await client.put(f'{BASE}/large', json={**update, 'idle_seconds': 60})

    assert resp.status_code == 200
    assert resp.json()['idle_seconds'] == 60
    assert resp.json()['resources'] is None


async def test_update_unknown_name_is_not_found(client, as_super_admin, runtime_api):
    resp = await client.put(f'{BASE}/ghost', json=BODY)

    assert resp.status_code == 404
    assert runtime_api.state.configs == {}


async def test_delete_removes_the_config(client, as_super_admin):
    await client.post(BASE, json=BODY)

    resp = await client.delete(f'{BASE}/large')

    assert resp.status_code == 204
    assert (await client.get(BASE)).json()['configs'] == []


async def test_delete_unknown_name_is_not_found(client, as_super_admin):
    assert (await client.delete(f'{BASE}/ghost')).status_code == 404


async def test_configmap_configs_cannot_be_deleted(client, as_super_admin, runtime_api):
    runtime_api.state.configs['baked'] = {
        'image': 'i',
        'working_dir': '/w',
        'environment': {},
        'source': 'file',
    }

    resp = await client.delete(f'{BASE}/baked')

    assert resp.status_code == 409
    assert 'baked' in runtime_api.state.configs


@pytest.mark.parametrize(
    'override',
    [
        {'name': 'bad name'},
        {'name': '../x'},
        {'image': ''},
        {'idle_seconds': 0},
        {'count': -1},
        {'resources': {'requests': {'gpu': '1'}}},
    ],
)
async def test_invalid_bodies_are_rejected_before_reaching_runtime_api(
    client, as_super_admin, runtime_api, override
):
    resp = await client.post(BASE, json={**BODY, **override})

    assert resp.status_code == 422
    assert runtime_api.state.configs == {}


async def test_unconfigured_runtime_api_is_service_unavailable(
    client, as_super_admin, monkeypatch
):
    monkeypatch.delenv('SANDBOX_API_KEY')

    resp = await client.post(BASE, json=BODY)

    assert resp.status_code == 503
    assert 'SANDBOX_API_KEY' in resp.json()['detail']


async def test_runtimes_are_public_until_marked_private(client, as_super_admin):
    await client.post(BASE, json=BODY)

    access = await client.get(f'{BASE}/large/access')
    [config] = (await client.get(BASE)).json()['configs']

    assert access.json() == {'is_private': False, 'orgs': []}
    assert config['is_private'] is False


async def test_marking_private_grants_orgs_and_flags_the_list(
    client, as_super_admin, create_org
):
    await client.post(BASE, json=BODY)
    org = create_org(name='Acme')

    put = await client.put(
        f'{BASE}/large/access', json={'is_private': True, 'org_ids': [str(org.id)]}
    )
    got = await client.get(f'{BASE}/large/access')
    [config] = (await client.get(BASE)).json()['configs']

    expected = {'is_private': True, 'orgs': [{'id': str(org.id), 'name': 'Acme'}]}
    assert put.status_code == 200
    assert put.json() == expected
    assert got.json() == expected
    assert config['is_private'] is True


async def test_marking_public_again_forgets_the_grants(
    client, as_super_admin, create_org
):
    await client.post(BASE, json=BODY)
    org = create_org()
    await client.put(
        f'{BASE}/large/access', json={'is_private': True, 'org_ids': [str(org.id)]}
    )

    resp = await client.put(
        f'{BASE}/large/access', json={'is_private': False, 'org_ids': [str(org.id)]}
    )

    assert resp.json() == {'is_private': False, 'orgs': []}
    assert (await client.get(f'{BASE}/large/access')).json()['orgs'] == []


async def test_granting_an_unknown_org_is_rejected(client, as_super_admin):
    await client.post(BASE, json=BODY)
    ghost = str(uuid.uuid4())

    resp = await client.put(
        f'{BASE}/large/access', json={'is_private': True, 'org_ids': [ghost]}
    )

    assert resp.status_code == 422
    assert ghost in resp.json()['detail']
    assert (await client.get(f'{BASE}/large/access')).json()['is_private'] is False


async def test_access_of_an_unknown_runtime_is_not_found(client, as_super_admin):
    assert (await client.get(f'{BASE}/ghost/access')).status_code == 404
    put = await client.put(f'{BASE}/ghost/access', json={'is_private': True})
    assert put.status_code == 404


async def test_deleting_a_runtime_forgets_its_access_rule(
    client, as_super_admin, create_org
):
    await client.post(BASE, json=BODY)
    await client.put(
        f'{BASE}/large/access',
        json={'is_private': True, 'org_ids': [str(create_org().id)]},
    )

    await client.delete(f'{BASE}/large')
    await client.post(BASE, json=BODY)

    assert (await client.get(f'{BASE}/large/access')).json() == {
        'is_private': False,
        'orgs': [],
    }


async def test_deleting_an_override_keeps_the_access_rule_of_the_configmap_runtime(
    client, as_super_admin, runtime_api, create_org
):
    runtime_api.state.configs['baked'] = {
        'image': 'i',
        'working_dir': '/w',
        'environment': {},
        'source': 'file',
    }
    org = create_org(name='Acme')
    override = {k: v for k, v in BODY.items() if k != 'name'}
    await client.put(f'{BASE}/baked', json=override)
    await client.put(
        f'{BASE}/baked/access', json={'is_private': True, 'org_ids': [str(org.id)]}
    )

    resp = await client.delete(f'{BASE}/baked')

    assert resp.status_code == 204
    assert (await client.get(f'{BASE}/baked/access')).json() == {
        'is_private': True,
        'orgs': [{'id': str(org.id), 'name': 'Acme'}],
    }


@pytest.fixture
async def test_id(client, as_super_admin):
    """A test of the saved ``large`` config, whose sandbox is still starting."""
    await client.post(BASE, json=BODY)
    return (await client.post(f'{BASE}/large/test')).json()['id']


async def test_testing_a_config_starts_a_sandbox_from_it(
    client, as_super_admin, runtime_api
):
    await client.post(BASE, json=BODY)

    resp = await client.post(f'{BASE}/large/test')

    assert resp.status_code == 200
    [runtime] = runtime_api.state.runtimes.values()
    assert runtime['session_id'] == resp.json()['id']
    assert runtime['warm_runtime_config_name'] == 'large'
    assert runtime['image'] == BODY['image']


async def test_testing_an_unknown_config_is_not_found(
    client, as_super_admin, runtime_api
):
    resp = await client.post(f'{BASE}/ghost/test')

    assert resp.status_code == 404
    assert runtime_api.state.runtimes == {}


@pytest.mark.parametrize(
    'runtime,expected',
    [
        pytest.param(
            {'status': 'running'},
            {'status': 'passed', 'reason': None, 'detail': None},
            id='started',
        ),
        pytest.param(
            {},
            {'status': 'starting', 'reason': None, 'detail': None},
            id='still starting',
        ),
        pytest.param(
            {'status_detail': TAG_NOT_FOUND},
            {'status': 'failed', 'reason': 'image_not_found', 'detail': TAG_NOT_FOUND},
            id='image not found',
        ),
        pytest.param(
            {'status_detail': ACCESS_DENIED},
            {
                'status': 'failed',
                'reason': 'permission_denied',
                'detail': ACCESS_DENIED,
            },
            id='registry refuses',
        ),
        pytest.param(
            {
                'image': 'registry.example/credentials-helper:1',
                'status_detail': 'ErrImagePull: failed to resolve reference '
                '"registry.example/credentials-helper:1": not found',
            },
            {
                'status': 'failed',
                'reason': 'image_not_found',
                'detail': 'ErrImagePull: failed to resolve reference '
                '"registry.example/credentials-helper:1": not found',
            },
            id='image not found, with a name that reads like a refusal',
        ),
        pytest.param(
            {'status': 'error', 'status_detail': NO_ROOM},
            {'status': 'failed', 'reason': 'invalid_resources', 'detail': NO_ROOM},
            id='no node has room',
        ),
        pytest.param(
            {'status_detail': NO_ROOM},
            {'status': 'starting', 'reason': None, 'detail': None},
            id='no room yet, still within the wait',
        ),
        pytest.param(
            {
                'last_state_change': (
                    datetime.now(UTC) - timedelta(seconds=TEST_TIMEOUT_SECONDS + 1)
                ).isoformat()
            },
            {'status': 'failed', 'reason': 'timeout', 'detail': None},
            id='starting for too long',
        ),
        pytest.param(
            {'status': 'error'},
            {'status': 'failed', 'reason': 'unknown', 'detail': None},
            id='failed without a reason',
        ),
    ],
)
async def test_a_test_reports_how_the_start_went(
    client, runtime_api, test_id, runtime, expected
):
    runtime_api.state.runtimes[test_id].update(runtime)

    resp = await client.get(f'{BASE}/large/test/{test_id}')

    assert resp.status_code == 200
    assert resp.json() == expected


async def test_stopping_a_test_stops_its_sandbox(client, runtime_api, test_id):
    resp = await client.delete(f'{BASE}/large/test/{test_id}')

    assert resp.status_code == 204
    assert runtime_api.state.runtimes[test_id]['status'] == 'stopped'


async def test_a_test_is_out_of_reach_through_another_config(
    client, runtime_api, test_id
):
    await client.post(BASE, json={**BODY, 'name': 'small'})

    resp = await client.delete(f'{BASE}/small/test/{test_id}')

    assert resp.status_code == 404
    assert runtime_api.state.runtimes[test_id]['status'] == 'starting'


async def test_a_sandbox_that_is_not_a_test_cannot_be_stopped(
    client, as_super_admin, runtime_api
):
    await client.post(BASE, json=BODY)
    runtime_api.state.runtimes['abc123'] = {
        'runtime_id': 'runtime-1',
        'session_id': 'abc123',
        'status': 'running',
        'warm_runtime_config_name': 'large',
    }

    resp = await client.delete(f'{BASE}/large/test/abc123')

    assert resp.status_code == 422
    assert runtime_api.state.runtimes['abc123']['status'] == 'running'


# --- Named egress groups (PRD-224) -----------------------------------------

GROUPED = {**BODY, 'count': 0, 'egress_group': 'restricted'}


async def test_egress_groups_lists_the_runtime_api_catalog(
    client, as_super_admin, runtime_api
):
    runtime_api.state.egress_groups = ['restricted', 'partner-apis']

    resp = await client.get(f'{BASE}/egress-groups')

    assert resp.status_code == 200
    assert resp.json() == {
        'supported': True,
        'groups': ['restricted', 'partner-apis'],
        'label_key': 'sandbox.openhands.dev/egress-group',
    }


async def test_egress_groups_unsupported_by_an_older_runtime_api(
    client, as_super_admin
):
    resp = await client.get(f'{BASE}/egress-groups')

    assert resp.status_code == 200
    assert resp.json()['supported'] is False
    assert resp.json()['groups'] == []


async def test_egress_groups_is_super_admin_only(client, runtime_api):
    with patch(
        'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
    ):
        resp = await client.get(f'{BASE}/egress-groups')

    assert resp.status_code == 403


@pytest.mark.parametrize('group', ['restricted', 'partner-apis'])
async def test_grouped_spec_is_saved_with_its_group(
    client, as_super_admin, runtime_api, group
):
    runtime_api.state.egress_groups = ['restricted', 'partner-apis']

    resp = await client.post(BASE, json={**GROUPED, 'egress_group': group})

    assert resp.status_code == 201
    assert resp.json()['egress_group'] == group
    assert runtime_api.state.configs['large']['egress_group'] == group
    assert runtime_api.state.configs['large']['count'] == 0


async def test_grouped_spec_without_a_count_keeps_no_warm_pool(
    client, as_super_admin, runtime_api
):
    runtime_api.state.egress_groups = ['restricted']
    body = {k: v for k, v in GROUPED.items() if k != 'count'}

    resp = await client.post(BASE, json=body)

    assert resp.status_code == 201
    assert runtime_api.state.configs['large']['count'] == 0


async def test_ungrouped_spec_save_is_unchanged(client, as_super_admin, runtime_api):
    # No catalog, no egress group endpoint: an ungrouped save never asks.
    resp = await client.post(BASE, json=BODY)

    assert resp.status_code == 201
    assert resp.json()['egress_group'] is None
    assert 'egress_group' not in runtime_api.state.configs['large']
    assert runtime_api.state.configs['large']['count'] == 1


@pytest.mark.parametrize(
    'override,status',
    [
        ({'count': 1}, 422),
        ({'fuse_s3_mount': True}, 422),
        ({'egress_group': 'unknown'}, 422),
        ({'egress_group': 'Not A Label'}, 422),
    ],
)
async def test_invalid_grouped_specs_are_refused_before_saving(
    client, as_super_admin, runtime_api, override, status
):
    runtime_api.state.egress_groups = ['restricted']

    resp = await client.post(BASE, json={**GROUPED, **override})

    assert resp.status_code == status
    assert runtime_api.state.configs == {}


async def test_grouped_spec_refused_when_runtime_api_cannot_label(
    client, as_super_admin, runtime_api
):
    resp = await client.post(BASE, json=GROUPED)

    assert resp.status_code == 409
    assert runtime_api.state.configs == {}


async def test_grouped_spec_refused_when_runtime_api_has_no_groups(
    client, as_super_admin, runtime_api
):
    runtime_api.state.egress_groups = []

    resp = await client.post(BASE, json=GROUPED)

    assert resp.status_code == 422
    assert runtime_api.state.configs == {}


async def test_group_dropped_by_runtime_api_is_an_error(
    client, as_super_admin, runtime_api
):
    runtime_api.state.egress_groups = ['restricted']
    runtime_api.state.drop_egress_group = True

    resp = await client.post(BASE, json=GROUPED)

    assert resp.status_code == 502
    assert 'egress group' in resp.json()['detail']


async def test_update_can_add_a_group(client, as_super_admin, runtime_api):
    runtime_api.state.egress_groups = ['restricted']
    await client.post(BASE, json={**BODY, 'count': 0})
    update = {k: v for k, v in GROUPED.items() if k != 'name'}

    resp = await client.put(f'{BASE}/large', json=update)

    assert resp.status_code == 200
    assert runtime_api.state.configs['large']['egress_group'] == 'restricted'
