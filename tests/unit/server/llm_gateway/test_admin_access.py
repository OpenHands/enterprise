"""Who may call the LLM gateway admin API.

Org owners and admins, signed in or with an ``org_admin`` API key. Refused even for
an admin: a full-access key (every sandbox holds its owner's), a key with another
access level, a sandbox session key and auth derived from a sandbox. API keys go
through the real bearer path: ``SaasUserAuth``, ``ApiKeyStore`` and access levels.
"""

from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.sandbox.sandbox_models import SandboxInfo, SandboxStatus
from openhands.app_server.user_auth import user_auth as user_auth_module
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.access_levels import LLM_GATEWAY_ADMIN, ROUTE_SCOPES
from server.auth.auth_error import AuthError
from server.auth.saas_user_auth import SaasUserAuth
from server.llm_gateway import admin_service
from server.llm_gateway.admin_access import require_llm_gateway_admin
from storage.api_key_store import ApiKeyStore
from storage.gateway_config import StoredGatewayConfig
from tests.unit.server.llm_gateway.conftest import GATEWAY_CONFIG

ROUTE = '/api/organizations/{org_id}/llm-gateway'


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


async def test_a_sandbox_session_key_is_refused(org, session_maker):
    response = await _put(org, {'X-Session-API-Key': 'sandbox-session-key-0123'})
    assert response.status_code == 401
    assert _saved_by(session_maker, org.id) is None


async def test_auth_derived_from_an_admins_sandbox_is_refused(org, session_maker):
    sandbox = SandboxInfo(
        id='sandbox-1',
        created_by_user_id=str(org.admin),
        credential_org_id=org.id,
        sandbox_spec_id='spec',
        status=SandboxStatus.RUNNING,
        session_api_key='sandbox-session-key-0123',
    )
    response = await _put(org, preset_auth=await SaasUserAuth.get_for_sandbox(sandbox))
    assert response.status_code == 403
    assert _saved_by(session_maker, org.id) is None
