"""Route-level tests for the super-admin proxy allowlist API.

Authorization runs through the real ``require_permission`` and the table is the
real one. The audit recorder is replaced by a spy: it writes through the
caller's auth context and has its own tests; here only what is recorded matters.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.proxy_allowlist_admin import proxy_allowlist_admin_router
from server.services.proxy_allowlist import (
    PURPOSE_MCP,
    ProxyUrlNotAllowedError,
    ensure_proxy_url_allowed,
    invalidate_allowlist_cache,
)
from storage.audit_event import AuditEvent

BASE = '/api/admin/proxy-allowlist'
ADMIN_ID = str(uuid.uuid4())
ENTRY = {
    'purpose': 'mcp',
    'host_pattern': 'mcp.corp.example',
    'path_prefix': '/mcp',
    'description': 'Corp MCP',
}


@pytest.fixture
def audit():
    with patch(
        'server.routes.proxy_allowlist_admin.record_audit_event', AsyncMock()
    ) as spy:
        yield spy


@pytest.fixture
def client(async_session_maker, audit, monkeypatch):
    monkeypatch.delenv('MCP_TEST_ALLOW_LOCAL_TARGETS', raising=False)
    invalidate_allowlist_cache()
    app = FastAPI()
    app.include_router(proxy_allowlist_admin_router)
    app.dependency_overrides[get_user_id] = lambda: ADMIN_ID
    with patch('storage.proxy_allowlist_store.a_session_maker', async_session_maker):
        yield AsyncClient(transport=ASGITransport(app=app), base_url='http://test')
    invalidate_allowlist_cache()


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
        ('post', BASE, {'json': ENTRY}),
        ('put', f'{BASE}/1', {'json': ENTRY}),
        ('delete', f'{BASE}/1', {}),
    ],
)
async def test_non_super_admins_are_forbidden(client, audit, method, path, kwargs):
    with patch(
        'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
    ):
        response = await getattr(client, method)(path, **kwargs)

    assert response.status_code == 403
    audit.assert_not_called()


async def test_create_normalizes_and_returns_the_entry(client, as_super_admin):
    response = await client.post(
        BASE,
        json={
            'purpose': 'mcp',
            'host_pattern': ' MCP.Corp.Example. ',
            'path_prefix': '/mcp/',
            'description': ' Corp MCP ',
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body['host_pattern'] == 'mcp.corp.example'
    assert (body['scheme'], body['port'], body['path_prefix']) == ('https', 443, '/mcp')
    assert body['description'] == 'Corp MCP'
    assert body['enabled'] is True
    assert body['created_by'] == body['updated_by'] == ADMIN_ID


async def test_http_entries_default_to_port_80(client, as_super_admin):
    response = await client.post(
        BASE,
        json={'purpose': 'mcp', 'scheme': 'http', 'host_pattern': 'mcp.corp.example'},
    )

    assert response.json()['port'] == 80


async def test_create_takes_effect_at_once(client, as_super_admin):
    url = 'https://mcp.corp.example/mcp/v1'
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed(url, PURPOSE_MCP)  # primes the cache

    await client.post(BASE, json=ENTRY)

    await ensure_proxy_url_allowed(url, PURPOSE_MCP)


@pytest.mark.parametrize(
    'body',
    [
        {'host_pattern': '*.com'},
        {'host_pattern': '*'},
        {'host_pattern': 'a b.example.com'},
        {'host_pattern': 'https://mcp.example.com'},
        {'host_pattern': '127.1'},
        {'host_pattern': 'mcp.example.com', 'scheme': 'ftp'},
        {'host_pattern': 'mcp.example.com', 'path_prefix': '/a/../b'},
        {'host_pattern': 'mcp.example.com', 'path_prefix': 'mcp'},
        {'host_pattern': 'mcp.example.com', 'port': 0},
        {'host_pattern': 'mcp.example.com', 'port': 70000},
        {'host_pattern': 'mcp.example.com', 'purpose': 'everything'},
        {'host_pattern': 'mcp.example.com', 'purpose': ''},
    ],
)
async def test_create_rejects_entries_the_matcher_cannot_use(
    client, as_super_admin, audit, body
):
    response = await client.post(BASE, json={'purpose': 'mcp', **body})

    assert response.status_code == 422
    audit.assert_not_called()
    assert (await client.get(BASE)).json()['total'] == 0


async def test_create_rejects_a_duplicate(client, as_super_admin):
    await client.post(BASE, json=ENTRY)

    response = await client.post(
        BASE, json={**ENTRY, 'host_pattern': 'MCP.corp.example'}
    )

    assert response.status_code == 409


async def test_list_is_paged_searched_and_ordered(client, as_super_admin):
    for host in ['c.example.com', 'a.example.com', 'b.other.test']:
        await client.post(
            BASE,
            json={
                'purpose': 'mcp',
                'host_pattern': host,
                'description': f'srv {host}',
            },
        )

    first = (await client.get(BASE, params={'limit': 2})).json()
    second = (await client.get(BASE, params={'limit': 2, 'page_id': '2'})).json()
    searched = (await client.get(BASE, params={'q': 'OTHER'})).json()
    wildcard_chars = (await client.get(BASE, params={'q': '%'})).json()

    assert [i['host_pattern'] for i in first['items']] == [
        'a.example.com',
        'b.other.test',
    ]
    assert (first['total'], first['current_page'], first['per_page']) == (3, 1, 2)
    assert [i['host_pattern'] for i in second['items']] == ['c.example.com']
    assert second['current_page'] == 2
    assert [i['host_pattern'] for i in searched['items']] == ['b.other.test']
    assert wildcard_chars['total'] == 0


async def test_list_can_be_limited_to_one_purpose(client, as_super_admin):
    await client.post(BASE, json=ENTRY)

    mcp = (await client.get(BASE, params={'purpose': 'mcp'})).json()
    other = (await client.get(BASE, params={'purpose': 'other_feature'})).json()

    assert (mcp['total'], other['total']) == (1, 0)
    assert mcp['items'][0]['purpose'] == 'mcp'


async def test_create_requires_a_purpose(client, as_super_admin):
    response = await client.post(BASE, json={'host_pattern': 'mcp.example.com'})

    assert response.status_code == 422


async def test_list_rejects_a_malformed_page_id(client, as_super_admin):
    response = await client.get(BASE, params={'page_id': 'abc'})

    assert response.status_code == 400


async def test_update_replaces_the_editable_fields(client, as_super_admin):
    created = (await client.post(BASE, json=ENTRY)).json()

    response = await client.put(
        f'{BASE}/{created["id"]}',
        json={
            'purpose': 'mcp',
            'host_pattern': '*.mcp.corp.example',
            'path_prefix': '/',
            'enabled': False,
            'description': None,
        },
    )

    body = response.json()
    assert response.status_code == 200
    assert body['host_pattern'] == '*.mcp.corp.example'
    assert body['enabled'] is False
    assert body['description'] is None
    assert body['created_at'] == created['created_at']


async def test_a_disabled_entry_stops_matching_at_once(client, as_super_admin):
    created = (await client.post(BASE, json=ENTRY)).json()
    await ensure_proxy_url_allowed(
        'https://mcp.corp.example/mcp', PURPOSE_MCP
    )  # primes the cache

    await client.put(f'{BASE}/{created["id"]}', json={**ENTRY, 'enabled': False})

    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.corp.example/mcp', PURPOSE_MCP)


async def test_update_to_another_entrys_target_conflicts(client, as_super_admin):
    await client.post(BASE, json=ENTRY)
    other = (
        await client.post(BASE, json={**ENTRY, 'host_pattern': 'other.example.com'})
    ).json()

    response = await client.put(f'{BASE}/{other["id"]}', json=ENTRY)

    assert response.status_code == 409


async def test_update_and_delete_of_an_unknown_entry_are_404(client, as_super_admin):
    assert (await client.put(f'{BASE}/999', json=ENTRY)).status_code == 404
    assert (await client.delete(f'{BASE}/999')).status_code == 404


async def test_delete_removes_the_entry_at_once(client, as_super_admin):
    created = (await client.post(BASE, json=ENTRY)).json()
    await ensure_proxy_url_allowed(
        'https://mcp.corp.example/mcp', PURPOSE_MCP
    )  # primes the cache

    response = await client.delete(f'{BASE}/{created["id"]}')

    assert response.status_code == 204
    assert (await client.get(BASE)).json()['total'] == 0
    with pytest.raises(ProxyUrlNotAllowedError):
        await ensure_proxy_url_allowed('https://mcp.corp.example/mcp', PURPOSE_MCP)


@pytest.fixture
def acting_org(monkeypatch):
    org_id = uuid.uuid4()
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_effective_org_id = AsyncMock(return_value=org_id)
    monkeypatch.setattr(
        'server.routes.proxy_allowlist_admin.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    return org_id


async def test_changes_are_audited_in_the_acting_org(
    client, as_super_admin, audit, acting_org
):
    created = (await client.post(BASE, json=ENTRY)).json()
    await client.put(f'{BASE}/{created["id"]}', json={**ENTRY, 'enabled': False})
    await client.delete(f'{BASE}/{created["id"]}')

    created_call, updated_call, deleted_call = audit.await_args_list
    assert created_call.kwargs['action'] == 'instance.proxy_allowlist.created'
    assert updated_call.kwargs['action'] == 'instance.proxy_allowlist.updated'
    assert deleted_call.kwargs['action'] == 'instance.proxy_allowlist.deleted'
    for call in audit.await_args_list:
        assert call.kwargs['org_id'] == acting_org
        assert call.kwargs['user_id'] == ADMIN_ID
        assert call.kwargs['target_id'] == str(created['id'])
        assert call.kwargs['target_name'] == 'https://mcp.corp.example:443/mcp'
    assert updated_call.kwargs['changes'] == [
        {'field': 'enabled', 'old': True, 'new': False}
    ]
    assert {c['field'] for c in created_call.kwargs['changes']} == {
        'purpose',
        'scheme',
        'host_pattern',
        'port',
        'path_prefix',
        'enabled',
    }


async def test_changes_are_audited_without_an_org_when_none_resolves(
    client, as_super_admin, audit
):
    await client.post(BASE, json=ENTRY)

    assert audit.await_args.kwargs['org_id'] is None


async def test_a_failing_org_lookup_does_not_fail_the_change(
    client, as_super_admin, audit, monkeypatch
):
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_effective_org_id = AsyncMock(side_effect=RuntimeError('boom'))
    monkeypatch.setattr(
        'server.routes.proxy_allowlist_admin.get_user_auth',
        AsyncMock(return_value=user_auth),
    )

    response = await client.post(BASE, json=ENTRY)

    assert response.status_code == 201
    assert audit.await_args.kwargs['org_id'] is None


async def test_a_save_that_changes_nothing_is_not_audited(
    client, as_super_admin, audit
):
    created = (await client.post(BASE, json=ENTRY)).json()
    audit.reset_mock()

    await client.put(
        f'{BASE}/{created["id"]}', json={**ENTRY, 'description': 'new text'}
    )

    audit.assert_not_called()


async def test_the_recorded_event_reaches_the_audit_table(
    async_session_maker, create_org, as_super_admin, monkeypatch
):
    for module in ('audit_event_store', 'org_store', 'org_member_store'):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    org = create_org()
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value='root@acme.org')
    user_auth.is_service_account.return_value = False
    monkeypatch.setattr(
        'server.services.audit_service.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    user_auth.get_effective_org_id = AsyncMock(return_value=org.id)
    monkeypatch.setattr(
        'server.routes.proxy_allowlist_admin.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    invalidate_allowlist_cache()
    app = FastAPI()
    app.include_router(proxy_allowlist_admin_router)
    app.dependency_overrides[get_user_id] = lambda: ADMIN_ID
    with patch('storage.proxy_allowlist_store.a_session_maker', async_session_maker):
        client = AsyncClient(transport=ASGITransport(app=app), base_url='http://test')
        created = (await client.post(BASE, json=ENTRY)).json()

    async with async_session_maker() as session:
        [event] = (await session.execute(select(AuditEvent))).scalars().all()
    assert event.action == 'instance.proxy_allowlist.created'
    assert event.org_id == org.id
    assert str(event.actor_user_id) == ADMIN_ID
    assert event.actor_email == 'root@acme.org'
    assert event.target_id == str(created['id'])
    assert {
        'field': 'host_pattern',
        'old': None,
        'new': 'mcp.corp.example',
    } in event.changes
