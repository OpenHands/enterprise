"""Route tests for Organization > External Agents.

Authorization runs through the real ``require_permission``. The org setting and
the grants go to the test database, and the grants' tokens to a real Redis.
"""

import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import AnyUrl
from redis.asyncio import Redis
from sqlalchemy import select, update
from testcontainers.community.redis import RedisContainer

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.external_mcp_oauth import (
    PRESET_CLIENTS,
    ExternalMcpOAuth,
    feature_enabled,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.external_agents import (
    external_agents_router,
    validate_external_agents_enabled,
)
from server.services.feature_flag_service import feature_flag_service
from storage import external_mcp_grant_store as store
from storage.audit_event import AuditEvent
from storage.external_mcp_grant import ExternalMcpGrant
from storage.org import Org

BASE_URL = 'https://app.example.com/external-mcp'


@pytest.fixture(scope='module')
def redis_container():
    with RedisContainer('redis:7.4') as container:
        yield container


@pytest.fixture
async def redis(redis_container):
    client = Redis(
        host=redis_container.get_container_host_ip(),
        port=int(redis_container.get_exposed_port(6379)),
    )
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture(autouse=True)
def feature_on(monkeypatch):
    monkeypatch.setenv('ENABLE_EXTERNAL_MCP', 'true')
    feature_flag_service.invalidate()
    yield
    feature_flag_service.invalidate()


@pytest.fixture(autouse=True)
def database(monkeypatch, async_session_maker, redis):
    for module in (
        'server.routes.external_agents',
        'server.auth.external_mcp_oauth',
        'storage.audit_event_store',
        'storage.org_store',
    ):
        monkeypatch.setattr(f'{module}.a_session_maker', async_session_maker)
    monkeypatch.setattr(
        'server.routes.external_agents.get_redis_client_async', lambda: redis
    )


@pytest.fixture
def audit_log(monkeypatch, async_session_maker):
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


@contextmanager
def acting_as(org_role: str | None, *, super_admin: bool = False):
    role = None
    if org_role is not None:
        role = MagicMock()
        role.name = org_role
    super_role = MagicMock() if super_admin else None
    if super_role is not None:
        super_role.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role', AsyncMock(return_value=role)
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=super_role),
        ),
        patch(
            'server.routes.external_agents.get_user_org_role',
            AsyncMock(return_value=role),
        ),
        patch(
            'server.routes.external_agents.get_user_super_role',
            AsyncMock(return_value=super_role),
        ),
    ):
        yield


def make_client(caller: uuid.UUID, flag_on: bool = True) -> AsyncClient:
    app = FastAPI()
    app.include_router(external_agents_router)
    app.dependency_overrides[get_user_id] = lambda: str(caller)
    if flag_on:
        app.dependency_overrides[validate_external_agents_enabled] = lambda: None
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


def path(org_id, tail: str = '') -> str:
    return f'/api/organizations/{org_id}/external-agents{tail}'


@pytest.fixture
def org(create_org):
    return create_org(external_agents_enabled=False)


@pytest.fixture
def admin(create_user, org):
    return create_user(current_org_id=org.id, email='admin@acme.org')


@pytest.fixture
def client(admin):
    return make_client(admin.id)


def add_grant(session_maker, org_id, user, client_id='claude-code', **kwargs):
    grant_id = secrets.token_urlsafe(16)
    grant = ExternalMcpGrant(
        grant_id=grant_id,
        user_id=user.id,
        org_id=org_id,
        client_id=client_id,
        expires_at=datetime.now(UTC) + timedelta(days=30),
        **kwargs,
    )
    with session_maker() as session:
        session.add(grant)
        session.commit()
    return grant_id


def org_setting(session_maker, org_id):
    with session_maker() as session:
        row = session.get(Org, org_id)
        return row.external_agents_enabled, row.external_agents_clients


def revoked_at(session_maker, grant_id):
    with session_maker() as session:
        return session.get(ExternalMcpGrant, grant_id).revoked_at


def active_ids(session_maker, org_id) -> set[str]:
    with session_maker() as session:
        rows = session.scalars(
            select(ExternalMcpGrant.grant_id).where(
                ExternalMcpGrant.org_id == org_id,
                ExternalMcpGrant.revoked_at.is_(None),
            )
        )
        return set(rows)


# ---------------------------------------------------------------------------
# The org setting
# ---------------------------------------------------------------------------


async def test_a_new_org_has_external_agents_off(client, org):
    with acting_as('admin'):
        resp = await client.get(path(org.id))

    assert resp.status_code == 200
    assert resp.json()['enabled'] is False


async def test_an_org_with_no_saved_agents_allows_every_preset(client, org):
    with acting_as('admin'):
        resp = await client.get(path(org.id))

    assert resp.json()['clients'] == list(PRESET_CLIENTS)


async def test_state_reports_the_connection_url(client, org, monkeypatch):
    monkeypatch.setenv('OPENHANDS_EXTERNAL_MCP_BASE_URL', BASE_URL)

    with acting_as('member'):
        resp = await client.get(path(org.id))

    assert resp.status_code == 200
    assert resp.json()['mcp_url'] == f'{BASE_URL}/mcp'


async def test_state_has_no_connection_url_on_plain_http(client, org, monkeypatch):
    # The endpoint only mounts on HTTPS, so pages must not offer an HTTP URL.
    monkeypatch.setenv(
        'OPENHANDS_EXTERNAL_MCP_BASE_URL', 'http://localhost:9343/external-mcp'
    )

    with acting_as('member'):
        resp = await client.get(path(org.id))

    assert resp.status_code == 200
    assert resp.json()['mcp_url'] is None


async def test_an_admin_turns_the_org_on_and_picks_agents(client, org, session_maker):
    with acting_as('admin'):
        resp = await client.put(
            path(org.id), json={'enabled': True, 'clients': ['codex', 'claude-code']}
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()['enabled'] is True
    assert resp.json()['clients'] == ['claude-code', 'codex']
    assert org_setting(session_maker, org.id) == (True, ['claude-code', 'codex'])


async def test_a_member_cannot_change_the_setting(client, org, session_maker):
    with acting_as('member'):
        resp = await client.put(path(org.id), json={'enabled': True, 'clients': []})

    assert resp.status_code == 403
    assert org_setting(session_maker, org.id) == (False, None)


async def test_a_non_member_cannot_read_the_setting(client, org):
    with acting_as(None):
        assert (await client.get(path(org.id))).status_code == 403


@pytest.mark.parametrize(
    'clients', [['unknown'], ['codex', 'codex'], ['claude-code', 'other']]
)
async def test_an_unknown_or_repeated_agent_is_refused(
    client, org, session_maker, clients
):
    with acting_as('admin'):
        resp = await client.put(
            path(org.id), json={'enabled': True, 'clients': clients}
        )

    assert resp.status_code == 422
    assert org_setting(session_maker, org.id) == (False, None)


async def test_the_api_is_closed_while_the_instance_switch_is_off(
    admin, org, monkeypatch
):
    monkeypatch.setenv('ENABLE_EXTERNAL_MCP', 'false')
    feature_flag_service.invalidate()
    async with make_client(admin.id, flag_on=False) as client:
        with acting_as('admin'):
            resp = await client.get(path(org.id))

    assert resp.status_code == 403
    assert 'turned off' in resp.json()['detail']


async def test_a_personal_workspace_has_no_setting_to_save(create_user, create_org):
    personal = create_user(id=uuid.uuid4())
    async with make_client(personal.id) as client:
        with acting_as('owner'):
            state = await client.get(path(personal.id))
            saved = await client.put(
                path(personal.id), json={'enabled': True, 'clients': []}
            )

    assert state.json()['enabled'] is True
    assert saved.status_code == 403


# ---------------------------------------------------------------------------
# What the setting enforces
# ---------------------------------------------------------------------------


async def test_the_endpoint_needs_both_switches(org, admin, session_maker):
    user_id, org_id = str(admin.id), str(org.id)
    assert await feature_enabled(user_id, org_id) is False

    with session_maker() as session:
        session.execute(
            update(Org).where(Org.id == org.id).values(external_agents_enabled=True)
        )
        session.commit()

    assert await feature_enabled(user_id, org_id) is True


async def test_an_agent_the_org_does_not_allow_is_refused(org, admin, session_maker):
    with session_maker() as session:
        session.execute(
            update(Org)
            .where(Org.id == org.id)
            .values(external_agents_enabled=True, external_agents_clients=['codex'])
        )
        session.commit()
    user_id, org_id = str(admin.id), str(org.id)

    assert await feature_enabled(user_id, org_id, 'codex') is True
    assert await feature_enabled(user_id, org_id, 'claude-code') is False
    assert await feature_enabled(user_id, org_id, 'custom-client') is True


async def test_a_personal_workspace_needs_only_the_instance_switch(create_user):
    personal = create_user(id=uuid.uuid4())

    assert await feature_enabled(str(personal.id), str(personal.id)) is True


async def test_turning_the_org_off_revokes_its_grants(
    client, org, admin, session_maker, create_user
):
    other = create_user(current_org_id=org.id)
    first = add_grant(session_maker, org.id, admin)
    second = add_grant(session_maker, org.id, other, 'codex')
    with acting_as('admin'):
        await client.put(path(org.id), json={'enabled': True, 'clients': ['codex']})
        assert (
            await client.put(
                path(org.id), json={'enabled': False, 'clients': ['codex']}
            )
        ).status_code == 200

    assert revoked_at(session_maker, first) is not None
    assert revoked_at(session_maker, second) is not None


async def test_dropping_an_agent_revokes_only_its_grants(
    client, org, admin, session_maker
):
    claude = add_grant(session_maker, org.id, admin, 'claude-code')
    codex = add_grant(session_maker, org.id, admin, 'codex')
    with acting_as('admin'):
        await client.put(
            path(org.id), json={'enabled': True, 'clients': ['claude-code', 'codex']}
        )
        await client.put(path(org.id), json={'enabled': True, 'clients': ['codex']})

    assert revoked_at(session_maker, claude) is not None
    assert revoked_at(session_maker, codex) is None


async def test_saving_the_same_setting_records_nothing(client, org, audit_log):
    body = {'enabled': True, 'clients': ['codex']}
    with acting_as('admin'):
        await client.put(path(org.id), json=body)
        before = len(await audit_log())
        await client.put(path(org.id), json=body)

    assert len(await audit_log()) == before


async def test_saving_the_setting_is_recorded_as_an_org_update(client, org, audit_log):
    with acting_as('admin'):
        await client.put(path(org.id), json={'enabled': True, 'clients': ['codex']})

    (event,) = await audit_log()
    assert (event.action, event.category) == ('org.updated', 'organization')
    assert (event.target_type, event.target_id) == ('org', str(org.id))
    assert event.changes == [
        {'field': 'external_agents_clients', 'old': None, 'new': ['codex']},
        {'field': 'external_agents_enabled', 'old': False, 'new': True},
    ]


# ---------------------------------------------------------------------------
# Listing grants
# ---------------------------------------------------------------------------


@pytest.fixture
def members(create_user, org, session_maker):
    users = [
        create_user(current_org_id=org.id, email=f'member{i:02d}@acme.org')
        for i in range(25)
    ]
    for index, user in enumerate(users):
        add_grant(
            session_maker,
            org.id,
            user,
            ['claude-code', 'codex', 'chatgpt'][index % 3],
        )
    return users


async def test_the_org_list_is_paged_with_a_total(client, org, members):
    with acting_as('admin'):
        first = (await client.get(path(org.id, '/grants'), params={'limit': 10})).json()
        last = (
            await client.get(path(org.id, '/grants'), params={'limit': 10, 'page': 3})
        ).json()

    assert first['total'] == 25
    assert len(first['items']) == 10
    assert len(last['items']) == 5


async def test_the_org_list_filters_by_email_and_agent_in_sql(client, org, members):
    with acting_as('admin'):
        by_email = (
            await client.get(path(org.id, '/grants'), params={'email': 'MEMBER1'})
        ).json()
        by_client = (
            await client.get(path(org.id, '/grants'), params={'client': 'codex'})
        ).json()
        both = (
            await client.get(
                path(org.id, '/grants'), params={'email': 'member1', 'client': 'codex'}
            )
        ).json()

    assert by_email['total'] == 10
    assert all('member1' in item['user_email'] for item in by_email['items'])
    assert by_client['total'] == 8
    assert {item['client_id'] for item in by_client['items']} == {'codex'}
    assert both['total'] == 4


async def test_an_email_filter_matches_literally(client, org, members):
    with acting_as('admin'):
        resp = await client.get(path(org.id, '/grants'), params={'email': '%'})

    assert resp.json()['total'] == 0


async def test_the_list_hides_revoked_and_expired_grants(
    client, org, admin, session_maker
):
    live = add_grant(session_maker, org.id, admin)
    revoked = add_grant(session_maker, org.id, admin)
    expired = add_grant(session_maker, org.id, admin)
    with session_maker() as session:
        session.execute(
            update(ExternalMcpGrant)
            .where(ExternalMcpGrant.grant_id == revoked)
            .values(revoked_at=datetime.now(UTC))
        )
        session.execute(
            update(ExternalMcpGrant)
            .where(ExternalMcpGrant.grant_id == expired)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        session.commit()

    with acting_as('admin'):
        resp = await client.get(path(org.id, '/grants'))

    assert [item['id'] for item in resp.json()['items']] == [live]


async def test_the_list_never_reaches_another_org(
    client, org, admin, create_org, create_user, session_maker
):
    elsewhere = create_org()
    stranger = create_user(current_org_id=elsewhere.id)
    add_grant(session_maker, elsewhere.id, stranger)
    mine = add_grant(session_maker, org.id, admin)

    with acting_as('admin'):
        resp = await client.get(path(org.id, '/grants'))

    assert [item['id'] for item in resp.json()['items']] == [mine]


@pytest.mark.parametrize('params', [{'limit': 101}, {'limit': 0}, {'page': 0}])
async def test_paging_is_bounded(client, org, params):
    with acting_as('admin'):
        resp = await client.get(path(org.id, '/grants'), params=params)

    assert resp.status_code == 422


async def test_a_member_cannot_list_the_whole_org(client, org, members):
    with acting_as('member'):
        assert (await client.get(path(org.id, '/grants'))).status_code == 403


async def test_a_member_lists_only_their_own_grants(org, members, session_maker):
    me = members[4]
    async with make_client(me.id) as client:
        with acting_as('member'):
            resp = await client.get(path(org.id, '/grants/mine'))

    body = resp.json()
    assert body['total'] == 1
    assert body['items'][0]['user_email'] == 'member04@acme.org'


# ---------------------------------------------------------------------------
# Revoking
# ---------------------------------------------------------------------------


async def test_revoking_a_grant_ends_its_tokens_in_redis(
    client, org, admin, session_maker, redis
):
    from server.auth.external_mcp_oauth import _key

    grant_id = add_grant(session_maker, org.id, admin)
    with acting_as('admin'):
        resp = await client.delete(path(org.id, f'/grants/{grant_id}'))

    assert resp.status_code == 204
    assert revoked_at(session_maker, grant_id) is not None
    assert await redis.exists(_key('revoked', grant_id)) == 1


async def test_a_member_revokes_their_own_grant_but_not_a_colleagues(
    org, members, session_maker
):
    me, colleague = members[0], members[1]
    with session_maker() as session:
        mine = session.scalar(
            select(ExternalMcpGrant.grant_id).where(ExternalMcpGrant.user_id == me.id)
        )
        theirs = session.scalar(
            select(ExternalMcpGrant.grant_id).where(
                ExternalMcpGrant.user_id == colleague.id
            )
        )
    async with make_client(me.id) as client:
        with acting_as('member'):
            denied = await client.delete(path(org.id, f'/grants/{theirs}'))
            allowed = await client.delete(path(org.id, f'/grants/{mine}'))

    assert denied.status_code == 403
    assert revoked_at(session_maker, theirs) is None
    assert allowed.status_code == 204
    assert revoked_at(session_maker, mine) is not None


async def test_an_admin_revokes_a_members_grant(client, org, members, session_maker):
    with session_maker() as session:
        grant_id = session.scalar(
            select(ExternalMcpGrant.grant_id).where(
                ExternalMcpGrant.user_id == members[3].id
            )
        )
    with acting_as('admin'):
        resp = await client.delete(path(org.id, f'/grants/{grant_id}'))

    assert resp.status_code == 204


async def test_revoking_a_grant_of_another_org_is_not_found(
    client, org, create_org, create_user, session_maker
):
    elsewhere = create_org()
    stranger = create_user(current_org_id=elsewhere.id)
    theirs = add_grant(session_maker, elsewhere.id, stranger)

    with acting_as('admin'):
        resp = await client.delete(path(org.id, f'/grants/{theirs}'))

    assert resp.status_code == 404
    assert revoked_at(session_maker, theirs) is None


async def test_revoking_an_unknown_or_revoked_grant_is_not_found(
    client, org, admin, session_maker
):
    grant_id = add_grant(session_maker, org.id, admin)
    with acting_as('admin'):
        await client.delete(path(org.id, f'/grants/{grant_id}'))
        again = await client.delete(path(org.id, f'/grants/{grant_id}'))
        unknown = await client.delete(path(org.id, '/grants/nope'))

    assert again.status_code == 404
    assert unknown.status_code == 404


async def test_revoke_all_ends_every_grant_of_the_org_only(
    client, org, members, create_org, create_user, session_maker, redis
):
    elsewhere = create_org()
    stranger = create_user(current_org_id=elsewhere.id)
    theirs = add_grant(session_maker, elsewhere.id, stranger)
    ours = active_ids(session_maker, org.id)
    assert len(ours) == 25

    with acting_as('admin'):
        resp = await client.delete(path(org.id, '/grants'))

    assert resp.status_code == 204
    assert active_ids(session_maker, org.id) == set()
    assert revoked_at(session_maker, theirs) is None


async def test_a_member_cannot_revoke_all(client, org, members, session_maker):
    with acting_as('member'):
        resp = await client.delete(path(org.id, '/grants'))

    assert resp.status_code == 403
    assert len(active_ids(session_maker, org.id)) == 25


async def test_revoking_is_recorded(client, org, admin, audit_log, session_maker):
    grant_id = add_grant(session_maker, org.id, admin, 'codex')
    with acting_as('admin'):
        await client.delete(path(org.id, f'/grants/{grant_id}'))
        await client.delete(path(org.id, '/grants'))

    one, everything = await audit_log()
    assert one.action == 'external_agent.grant.revoked'
    assert (one.target_id, one.target_name) == (grant_id, 'codex')
    assert everything.action == 'external_agent.grants.revoked_all'
    assert everything.event_metadata['revoked_count'] == 0


# ---------------------------------------------------------------------------
# Recording grants when agents connect
# ---------------------------------------------------------------------------


async def test_issuing_tokens_records_the_grant_and_refreshing_updates_it(
    org, admin, session_maker, redis, async_session_maker
):
    with session_maker() as session:
        session.execute(
            update(Org).where(Org.id == org.id).values(external_agents_enabled=True)
        )
        session.commit()
    provider = ExternalMcpOAuth(
        base_url=BASE_URL, clients=dict(PRESET_CLIENTS), redis=redis
    )
    record = {
        'client_id': 'claude-code',
        'resource': provider.resource,
        'user_id': str(admin.id),
        'org_id': str(org.id),
        'issued_at': time.time(),
        'grant_id': 'grant-under-test',
        'scopes': ['tasks:read'],
    }

    with patch.object(provider, '_active_principal', AsyncMock(return_value=True)):
        await provider._issue_tokens(record)
        with session_maker() as session:
            created = session.get(ExternalMcpGrant, 'grant-under-test')
            first_used = created.last_used_at
        time.sleep(0.05)
        await provider._issue_tokens(record)

    with session_maker() as session:
        refreshed = session.get(ExternalMcpGrant, 'grant-under-test')
        assert (refreshed.client_id, refreshed.org_id) == ('claude-code', org.id)
        assert refreshed.created_at == created.created_at
        assert refreshed.last_used_at > first_used


async def test_a_revoked_grant_is_not_brought_back_by_a_late_refresh(
    org, admin, session_maker, async_session_maker
):
    grant_id = add_grant(session_maker, org.id, admin)
    with session_maker() as session:
        session.execute(
            update(ExternalMcpGrant)
            .where(ExternalMcpGrant.grant_id == grant_id)
            .values(revoked_at=datetime.now(UTC))
        )
        session.commit()

    async with async_session_maker() as session:
        await store.record_grant(
            session,
            grant_id=grant_id,
            user_id=admin.id,
            org_id=org.id,
            client_id='claude-code',
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
        await session.commit()

    assert revoked_at(session_maker, grant_id) is not None


async def test_revoking_with_a_presented_token_updates_the_list(
    org, admin, session_maker, redis
):
    from mcp.server.auth.provider import RefreshToken

    provider = ExternalMcpOAuth(
        base_url=BASE_URL, clients=dict(PRESET_CLIENTS), redis=redis
    )
    record = {
        'client_id': 'codex',
        'resource': provider.resource,
        'user_id': str(admin.id),
        'org_id': str(org.id),
        'issued_at': time.time(),
        'grant_id': 'grant-to-revoke',
        'scopes': ['tasks:read'],
    }
    with session_maker() as session:
        session.execute(
            update(Org).where(Org.id == org.id).values(external_agents_enabled=True)
        )
        session.commit()
    with patch.object(provider, '_active_principal', AsyncMock(return_value=True)):
        tokens = await provider._issue_tokens(record)
    refresh = RefreshToken(
        token=tokens.refresh_token,
        client_id='codex',
        scopes=['tasks:read'],
        expires_at=int(time.time()) + 100,
    )

    await provider.revoke_token(refresh)

    assert revoked_at(session_maker, 'grant-to-revoke') is not None


# ---------------------------------------------------------------------------
# Redirect URIs of the built-in agents
# ---------------------------------------------------------------------------


async def client_info(redis, client_id):
    provider = ExternalMcpOAuth(
        base_url=BASE_URL, clients=dict(PRESET_CLIENTS), redis=redis
    )
    return await provider.get_client(client_id)


@pytest.mark.parametrize(
    'client_id, uri',
    [
        ('claude-code', 'http://localhost:53682/callback'),
        ('claude-code', 'http://127.0.0.1:8080/callback'),
        ('claude-code', 'http://localhost/callback'),
        ('codex', 'http://127.0.0.1:61234/callback'),
        ('codex', 'http://127.0.0.1/callback/XuuuHAzzHOni'),
        ('chatgpt', 'https://chatgpt.com/connector_platform_oauth_redirect'),
        ('chatgpt', 'https://chatgpt.com/connector/oauth/abc123'),
    ],
)
async def test_the_built_in_agents_accept_their_own_redirect_uris(
    redis, client_id, uri
):
    info = await client_info(redis, client_id)

    assert str(info.validate_redirect_uri(AnyUrl(uri))) == uri


@pytest.mark.parametrize(
    'client_id, uri',
    [
        ('claude-code', 'http://localhost:53682/other'),
        ('claude-code', 'http://localhost:53682/callbackx'),
        ('claude-code', 'http://evil.example/callback'),
        ('claude-code', 'http://localhost.evil.example:80/callback'),
        ('claude-code', 'https://localhost:53682/callback'),
        ('claude-code', 'http://user@localhost:53682/callback'),
        ('codex', 'http://[::2]:8080/callback'),
        ('chatgpt', 'https://chatgpt.com.evil.example/connector/oauth/abc'),
        ('chatgpt', 'https://evil.example/connector/oauth/abc'),
        ('chatgpt', 'https://chatgpt.com/connector/oauthx/abc'),
        ('chatgpt', 'http://chatgpt.com/connector/oauth/abc'),
    ],
)
async def test_the_built_in_agents_refuse_any_other_redirect_uri(redis, client_id, uri):
    from mcp.shared.auth import InvalidRedirectUriError

    info = await client_info(redis, client_id)

    with pytest.raises(InvalidRedirectUriError):
        info.validate_redirect_uri(AnyUrl(uri))


async def test_a_redirect_uri_is_required_for_the_built_in_agents(redis):
    from mcp.shared.auth import InvalidRedirectUriError

    info = await client_info(redis, 'claude-code')

    with pytest.raises(InvalidRedirectUriError):
        info.validate_redirect_uri(None)
