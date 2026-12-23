"""Who may call the LLM gateway admin API.

Nobody while CUSTOMER_GATEWAY_ENABLED is off: every caller gets 404. When it is on,
org owners and admins, signed in or with an ``org_admin`` API key. Refused even for
an admin: a sandbox's agent token at any level (``org_admin`` included), auth
derived from a sandbox, a full-access key (a sandbox can hold its owner's) and a key
with another access level. What a sandbox holds cannot mint an ``org_admin`` key
through ``POST /api/keys`` instead. Keys and agent tokens go through the real bearer
path: ``SaasUserAuth``, ``ApiKeyStore``, the agent token checks and access levels.
"""

import contextlib
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.sandbox.sandbox_jwt import mint_agent_token
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxRecord,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_store import hash_session_api_key
from openhands.app_server.user_auth import user_auth as user_auth_module
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.access_levels import LLM_GATEWAY_ADMIN, ROUTE_SCOPES
from server.auth.auth_error import AuthError
from server.auth.saas_user_auth import SaasUserAuth
from server.llm_gateway import admin_service
from server.llm_gateway.admin_access import require_llm_gateway_admin
from server.routes import api_keys
from server.routes.org_models import MeResponse
from storage.api_key import ApiKey
from storage.api_key_store import ApiKeyStore
from storage.gateway_config import StoredGatewayConfig
from storage.org_member import OrgMember
from storage.role import Role
from tests.jwt_support import make_jwt_service
from tests.unit.server.llm_gateway.conftest import GATEWAY_CONFIG

ROUTE = '/api/organizations/{org_id}/llm-gateway'
AGENT_SANDBOX_ID = 'sbx-agent'
AGENT_SESSION_KEY = 'session-key-1'


def _app(preset_auth: SaasUserAuth | None = None) -> FastAPI:
    app = FastAPI()

    if preset_auth is not None:

        @app.middleware('http')
        async def preset(request: Request, call_next):
            request.state.user_auth = preset_auth
            return await call_next(request)

    @app.put(ROUTE)
    async def set_gateway(
        org_id: UUID, actor: str = Depends(require_llm_gateway_admin)
    ) -> dict:
        await admin_service.set_org_gateway(
            org_id, 'gw-1', GATEWAY_CONFIG, enabled=False, actor=actor
        )
        return {'actor': actor}

    app.include_router(api_keys.api_router)

    @app.exception_handler(AuthError)
    async def unauthenticated(request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse(status_code=401, content={'detail': str(exc)})

    return app


@pytest.fixture
def org(gateway_org, async_session_maker):
    """Real SaaS auth on the test database. The probe route is listed under the
    gateway scope, as the admin API's routes are."""
    with (
        patch.object(
            user_auth_module.server_config,
            'user_auth_class',
            'server.auth.saas_user_auth.SaasUserAuth',
        ),
        patch('server.auth.saas_user_auth.rate_limiter', None),
        patch('server.auth.saas_user_auth.a_session_maker', async_session_maker),
        patch('storage.api_key_store.a_session_maker', async_session_maker),
        patch('storage.org_member_store.a_session_maker', async_session_maker),
        patch('storage.role_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch.dict(ROUTE_SCOPES, {('PUT', ROUTE): LLM_GATEWAY_ADMIN}),
    ):
        yield gateway_org


async def _put(org, headers=None, preset_auth=None) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app(preset_auth))
    async with httpx.AsyncClient(transport=transport, base_url='http://t') as client:
        return await client.put(ROUTE.format(org_id=org.id), headers=headers or {})


async def _mint(org, token_role, headers=None, preset_auth=None) -> httpx.Response:
    """Create a key through the real ``POST /api/keys`` route."""
    transport = httpx.ASGITransport(app=_app(preset_auth))
    async with httpx.AsyncClient(transport=transport, base_url='http://t') as client:
        return await client.post(
            '/api/keys',
            headers=headers or {},
            json={'name': 'minted', 'org_id': str(org.id), 'token_role': token_role},
        )


def _minted(session_maker, user_id) -> list:
    with session_maker() as s:
        return list(
            s.execute(
                select(ApiKey.token_role).where(
                    ApiKey.user_id == str(user_id), ApiKey.name == 'minted'
                )
            ).scalars()
        )


async def _key(org, user_id, token_role):
    return await ApiKeyStore.get_instance().create_api_key(
        str(user_id), 'k', org_id=org.id, token_role=token_role
    )


def _saved_by(session_maker, org_id):
    with session_maker() as s:
        return s.execute(
            select(StoredGatewayConfig.updated_by).where(
                StoredGatewayConfig.org_id == org_id
            )
        ).scalar_one_or_none()


def _session(user_id) -> SaasUserAuth:
    return SaasUserAuth(
        user_id=str(user_id),
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        _active_user_validated=True,
    )


@pytest.mark.parametrize('role', ['owner', 'admin'])
async def test_signed_in_owner_or_admin_writes_as_themselves(org, session_maker, role):
    user_id = getattr(org, role)
    response = await _put(org, preset_auth=_session(user_id))
    assert response.status_code == 200, response.text
    assert _saved_by(session_maker, org.id) == f'user:{user_id} via session'


async def test_signed_in_member_is_refused(org, session_maker):
    response = await _put(org, preset_auth=_session(org.member))
    assert response.status_code == 403
    assert 'manage_llm_gateway' in response.json()['detail']
    assert _saved_by(session_maker, org.id) is None


async def test_admin_with_an_org_admin_key_writes_as_that_key(org, session_maker):
    key = await _key(org, org.admin, 'org_admin')
    response = await _put(org, {'Authorization': f'Bearer {key}'})
    assert response.status_code == 200, response.text
    assert _saved_by(session_maker, org.id).startswith(f'user:{org.admin} via api-key:')


async def test_an_org_admin_key_does_no_more_than_its_owners_role(org, session_maker):
    key = await _key(org, org.member, 'org_admin')
    response = await _put(org, {'Authorization': f'Bearer {key}'})
    assert response.status_code == 403
    assert _saved_by(session_maker, org.id) is None


@pytest.mark.parametrize('header', ['Authorization', 'X-Session-API-Key'])
async def test_an_admins_full_access_key_is_refused(org, session_maker, header):
    """The key every sandbox holds as OPENHANDS_API_KEY and MCP_API_KEY."""
    key = await _key(org, org.admin, None)
    value = f'Bearer {key}' if header == 'Authorization' else key
    response = await _put(org, {header: value})
    assert response.status_code == 403
    assert 'org_admin access level' in response.json()['detail']
    assert _saved_by(session_maker, org.id) is None


@pytest.mark.parametrize(
    'level', ['read_only', 'agent_runner', 'automation_builder', 'org_auditor']
)
async def test_an_admins_key_with_another_level_is_refused(org, session_maker, level):
    key = await _key(org, org.admin, level)
    response = await _put(org, {'Authorization': f'Bearer {key}'})
    assert response.status_code == 403
    assert _saved_by(session_maker, org.id) is None


@contextlib.contextmanager
def _running_sandbox(org, level):
    """The row of an admin's running sandbox, for the real agent token checks."""
    record = SandboxRecord(
        id=AGENT_SANDBOX_ID,
        created_by_user_id=str(org.admin),
        credential_org_id=org.id,
        sandbox_permission_level=level,
        session_api_key_hash=hash_session_api_key(AGENT_SESSION_KEY),
    )

    class _Sandboxes:
        async def get_sandbox_record(self, sandbox_id):
            return record if sandbox_id == record.id else None

    @contextlib.asynccontextmanager
    async def sandboxes(state, request=None):
        yield _Sandboxes()

    @contextlib.asynccontextmanager
    async def jwt(state, request=None):
        yield make_jwt_service()

    with (
        patch(
            'openhands.app_server.sandbox.session_auth.get_sandbox_service', sandboxes
        ),
        patch('openhands.app_server.sandbox.session_auth.get_jwt_service', jwt),
    ):
        yield mint_agent_token(
            make_jwt_service(),
            sandbox_id=AGENT_SANDBOX_ID,
            user_id=str(org.admin),
            org_id=str(org.id),
            level=level,
            session_api_key=AGENT_SESSION_KEY,
        )


@pytest.mark.parametrize('header', ['Authorization', 'X-Session-API-Key'])
@pytest.mark.parametrize('level', [None, 'org_admin'], ids=['full-access', 'org_admin'])
async def test_an_admins_agent_token_is_refused_at_any_level(
    org, session_maker, level, header
):
    """The OPENHANDS_API_KEY of a sandbox: an agent token at its sandbox's level."""
    with _running_sandbox(org, level) as token:
        value = f'Bearer {token}' if header == 'Authorization' else token
        response = await _put(org, {header: value})
    assert response.status_code == 403, response.text
    assert 'sandbox credentials are refused' in response.json()['detail']
    assert _saved_by(session_maker, org.id) is None


async def test_an_agent_token_is_refused_even_with_a_key_id(org, session_maker):
    """Refused for being a sandbox's, not for lacking the key id an org_admin key has."""
    agent_token = SaasUserAuth(
        user_id=str(org.admin),
        refresh_token=SecretStr(''),
        auth_type=AuthType.BEARER,
        api_key_org_id=org.id,
        api_key_id=1,
        sandbox_id=AGENT_SANDBOX_ID,
        api_key_token_role='org_admin',
        _active_user_validated=True,
    )
    response = await _put(org, preset_auth=agent_token)
    assert response.status_code == 403, response.text
    assert _saved_by(session_maker, org.id) is None


async def _sandbox_auth(org):
    return await SaasUserAuth.get_for_sandbox(
        SandboxInfo(
            id='sandbox-1',
            created_by_user_id=str(org.admin),
            credential_org_id=org.id,
            sandbox_spec_id='spec',
            status=SandboxStatus.RUNNING,
            session_api_key='sandbox-session-key-0123',
        )
    )


async def test_auth_derived_from_an_admins_sandbox_is_refused(org, session_maker):
    auth = await _sandbox_auth(org)
    # Refused by name, like the agent token, not only for carrying no key.
    assert auth.sandbox_id == 'sandbox-1'
    response = await _put(org, preset_auth=auth)
    assert response.status_code == 403
    assert 'sandbox credentials are refused' in response.json()['detail']
    assert _saved_by(session_maker, org.id) is None


@pytest.mark.parametrize(
    'caller', ['full-access key', 'full-access key as X-Session-API-Key', 'sandbox']
)
async def test_what_a_sandbox_holds_cannot_mint_an_org_admin_key(
    org, session_maker, caller
):
    """The one-hop route around the full-access refusal: mint an org_admin key."""
    if caller == 'sandbox':
        response = await _mint(org, 'org_admin', preset_auth=await _sandbox_auth(org))
    else:
        key = await _key(org, org.admin, None)
        header = (
            {'Authorization': f'Bearer {key}'}
            if caller == 'full-access key'
            else {'X-Session-API-Key': key}
        )
        response = await _mint(org, 'org_admin', header)
    assert response.status_code == 403, response.text
    assert 'signed-in session' in response.json()['detail']
    assert _minted(session_maker, org.admin) == []


@pytest.mark.parametrize('level', [None, 'org_admin'], ids=['full-access', 'org_admin'])
async def test_an_agent_token_cannot_mint_an_org_admin_key(org, session_maker, level):
    """At full access the mint needs a signed-in session; at org_admin the level
    does not reach POST /api/keys. Either way, nothing is minted."""
    with _running_sandbox(org, level) as token:
        response = await _mint(org, 'org_admin', {'Authorization': f'Bearer {token}'})
    assert response.status_code == 403, response.text
    assert _minted(session_maker, org.admin) == []


async def test_a_full_access_key_still_mints_keys_without_the_gateway_scope(
    org, session_maker
):
    key = await _key(org, org.admin, None)
    response = await _mint(org, 'read_only', {'Authorization': f'Bearer {key}'})
    assert response.status_code == 200, response.text
    assert _minted(session_maker, org.admin) == ['read_only']


async def test_a_signed_in_admin_mints_an_org_admin_key_that_administers(
    org, session_maker
):
    minted = await _mint(org, 'org_admin', preset_auth=_session(org.admin))
    assert minted.status_code == 200, minted.text
    key = minted.json()['key']
    response = await _put(org, {'Authorization': f'Bearer {key}'})
    assert response.status_code == 200, response.text
    assert _saved_by(session_maker, org.id).startswith(f'user:{org.admin} via api-key:')


@pytest.mark.parametrize(
    'caller', ['owner', 'admin', 'member', 'org_admin key', 'no credentials']
)
async def test_with_the_flag_off_every_caller_gets_404_and_nothing_is_written(
    org, session_maker, monkeypatch, caller
):
    """On SaaS every user is the admin of a personal org: the API must not exist there."""
    headers, preset_auth = {}, None
    if caller == 'org_admin key':
        headers = {'Authorization': f'Bearer {await _key(org, org.admin, "org_admin")}'}
    elif caller != 'no credentials':
        preset_auth = _session(getattr(org, caller))
    monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED')
    response = await _put(org, headers, preset_auth)
    assert response.status_code == 404, response.text
    assert _saved_by(session_maker, org.id) is None


@pytest.mark.parametrize('flag_on', [True, False])
def test_me_lists_manage_llm_gateway_only_with_the_flag_on(
    org, session_maker, monkeypatch, flag_on
):
    if not flag_on:
        monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED')
    with session_maker() as s:
        member = s.execute(
            select(OrgMember).where(
                OrgMember.org_id == org.id, OrgMember.user_id == org.owner
            )
        ).scalar_one()
        me = MeResponse.from_org_member(
            member, s.get(Role, member.role_id), 'owner@example.com'
        )
    assert ('manage_llm_gateway' in me.permissions) is flag_on


async def test_with_the_flag_off_a_full_access_key_still_cannot_mint_an_org_admin_key(
    org, session_maker, monkeypatch
):
    """A key outlives the flag: one minted while it is off would administer once it is on."""
    monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED')
    key = await _key(org, org.admin, None)
    response = await _mint(org, 'org_admin', {'Authorization': f'Bearer {key}'})
    assert response.status_code == 403, response.text
    assert 'signed-in session' in response.json()['detail']
    assert _minted(session_maker, org.admin) == []


async def test_with_the_flag_off_a_signed_in_admin_still_mints_an_org_admin_key(
    org, session_maker, monkeypatch
):
    monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED')
    response = await _mint(org, 'org_admin', preset_auth=_session(org.admin))
    assert response.status_code == 200, response.text
    assert _minted(session_maker, org.admin) == ['org_admin']
