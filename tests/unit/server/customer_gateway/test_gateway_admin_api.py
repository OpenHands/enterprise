"""Admin API for gateway configuration and member keys, end to end on PostgreSQL.

Requests authenticate with real API keys (``Authorization: Bearer``) through
``SaasUserAuth`` and ``require_permission`` with the seeded roles. Only the customer's
gateway is stood in by an ``httpx.MockTransport``.
"""

from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import user_auth as user_auth_module
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.customer_gateway.admin_routes import build_admin_router, gateway_transport
from storage.api_key_store import ApiKeyStore
from storage.customer_gateway_store import CustomerGatewayStore
from storage.org_member import OrgMember
from storage.role import Role

ORG = UUID('e1111111-1111-1111-1111-111111111111')
ADMIN = UUID('e2222222-2222-2222-2222-222222222222')
MEMBER = UUID('e3333333-3333-3333-3333-333333333333')
SUPER = UUID('e4444444-4444-4444-4444-444444444444')
SUSAN = UUID('e5555555-5555-5555-5555-555555555555')
DAVID = UUID('e6666666-6666-6666-6666-666666666666')

GOOD_KEY = 'sk-good-0123456789'
ROTATED_KEY = 'sk-rotated-9876543210'
LIMITED_KEY = 'sk-limited-0000000000'
REVOKED_KEY = 'sk-revoked-1111111111'
CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat', 'sonnet': 'anthropic/sonnet'},
}
BASE = f'/api/organizations/{ORG}/llm-gateway'


def _gateway(request: httpx.Request) -> httpx.Response:
    """Lists only the models a key may use, as LiteLLM and Bifrost do."""
    if request.url.path != '/v1/models':
        return httpx.Response(404)
    listed = {
        f'Bearer {GOOD_KEY}': ['deepseek/chat', 'anthropic/sonnet'],
        f'Bearer {ROTATED_KEY}': ['deepseek/chat', 'anthropic/sonnet'],
        f'Bearer {LIMITED_KEY}': ['deepseek/chat'],
    }.get(request.headers.get('authorization', ''))
    if listed is None:
        return httpx.Response(401, json={'error': 'invalid key'})
    return httpx.Response(200, json={'data': [{'id': m} for m in listed]})


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError('connection refused', request=request)


@pytest.fixture
def db(async_session_maker, session_maker, create_org, create_user, monkeypatch):
    create_org(id=ORG)
    with session_maker() as session:
        roles = {r.name: r.id for r in session.execute(select(Role)).scalars()}
        for name, rank in (('admin', 1), ('member', 3)):
            if name not in roles:
                role = Role(name=name, rank=rank)
                session.add(role)
                session.flush()
                roles[name] = role.id
        session.commit()
        create_user(id=SUPER, role_id=roles['admin'])
        for uid, role in (
            (ADMIN, 'admin'),
            (MEMBER, 'member'),
            (SUSAN, 'member'),
            (DAVID, 'member'),
        ):
            create_user(id=uid, current_org_id=ORG)
            session.add(
                OrgMember(
                    org_id=ORG,
                    user_id=uid,
                    role_id=roles[role],
                    llm_api_key='k',
                    status='active',
                )
            )
        session.commit()
    for module in (
        'storage.database',
        'storage.api_key_store',
        'storage.user_store',
        'storage.org_member_store',
        'storage.role_store',
        'storage.org_store',
        'storage.customer_gateway_store',
        'server.auth.saas_user_auth',
    ):
        monkeypatch.setattr(f'{module}.a_session_maker', async_session_maker)
    monkeypatch.delenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', raising=False)
    monkeypatch.setattr(
        user_auth_module.server_config,
        'user_auth_class',
        'server.auth.saas_user_auth.SaasUserAuth',
    )
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt):
        yield


@pytest.fixture
def keys(db):
    """Bearer tokens for each kind of caller."""

    async def make() -> dict[str, str]:
        store = ApiKeyStore.get_instance()
        return {
            'admin': await store.create_api_key(str(ADMIN), 'ci-script', org_id=ORG),
            'member': await store.create_api_key(str(MEMBER), 'laptop', org_id=ORG),
            # Org-bound keys only act in their own org, so the instance admin's is
            # unbound.
            'super': await store.create_api_key(
                str(SUPER), 'ops-script', use_current_org_fallback=False
            ),
            'admin_sandbox_system': await store.get_or_create_system_api_key(
                user_id=str(ADMIN), org_id=ORG, name='OPENHANDS_API_KEY'
            ),
            'admin_sandbox_mcp': await store.create_api_key(
                str(ADMIN), 'MCP_API_KEY', org_id=ORG
            ),
        }

    return make


def _client(transport_handler=_gateway) -> httpx.AsyncClient:
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(build_admin_router())
    app.dependency_overrides[gateway_transport] = lambda: httpx.MockTransport(
        transport_handler
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    )


def _auth(token: str, **extra: str) -> dict[str, str]:
    return {'Authorization': f'Bearer {token}', **extra}


async def _configure(client, super_key, *, enabled=True):
    return await client.put(
        BASE,
        json={'gateway_id': 'litellm-prod', 'enabled': enabled, 'config': CONFIG},
        headers=_auth(super_key),
    )


async def test_instance_admin_configures_and_org_admin_onboards(keys):
    k = await keys()
    async with _client() as client:
        r = await _configure(client, k['super'])
        assert r.status_code == 200, r.text
        assert r.json()['enabled'] is True
        assert r.json()['capabilities'] == ['stream', 'tools']

        r = await client.get(BASE, headers=_auth(k['admin']))
        assert r.status_code == 200
        assert r.json()['gateway_id'] == 'litellm-prod'
        assert r.json()['config_error'] is None

        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': GOOD_KEY, 'models': ['deepseek', 'sonnet']},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 200, r.text
        assert r.json() == {'user_id': str(SUSAN), 'credential_version': 1}

        # Rotation without models keeps the member's grants (PRD-210).
        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': ROTATED_KEY},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 200, r.text
        assert r.json()['credential_version'] == 2

        r = await client.get(f'{BASE}/credentials', headers=_auth(k['admin']))
        assert r.status_code == 200
        [status] = r.json()
        assert status['user_id'] == str(SUSAN)
        assert status['allowed_models'] == ['deepseek', 'sonnet']
        assert status['enabled'] is True
        assert GOOD_KEY not in r.text and ROTATED_KEY not in r.text

        r = await client.patch(
            f'{BASE}/credentials/{SUSAN}',
            json={'enabled': False},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 200
        assert r.json()['enabled'] is False
        assert r.json()['policy_version'] == status['policy_version'] + 1

        r = await client.delete(
            f'{BASE}/credentials/{SUSAN}', headers=_auth(k['admin'])
        )
        assert r.status_code == 204
        assert (
            await client.get(f'{BASE}/credentials', headers=_auth(k['admin']))
        ).json() == []
        r = await client.delete(
            f'{BASE}/credentials/{SUSAN}', headers=_auth(k['admin'])
        )
        assert r.status_code == 404
        assert r.json()['detail'] == {'error': 'no_credential'}


@pytest.mark.parametrize(
    'caller, extra_headers',
    [
        ('admin_sandbox_system', {}),
        ('admin_sandbox_mcp', {}),
        ('admin', {'X-Session-API-Key': 'any-sandbox-session-key'}),
        ('member', {}),
    ],
    ids=['sandbox-system-key', 'sandbox-mcp-key', 'sandbox-session-key', 'member'],
)
async def test_sandbox_and_member_credentials_are_refused(keys, caller, extra_headers):
    k = await keys()
    async with _client() as client:
        assert (await _configure(client, k['super'])).status_code == 200
        requests = [
            ('GET', BASE, None),
            ('GET', f'{BASE}/credentials', None),
            ('POST', f'{BASE}/credentials/validate', None),
            (
                'PUT',
                f'{BASE}/credentials/{SUSAN}',
                {'key': GOOD_KEY, 'models': ['deepseek']},
            ),
            ('PATCH', f'{BASE}/credentials/{SUSAN}', {'enabled': False}),
            ('DELETE', f'{BASE}/credentials/{SUSAN}', None),
            ('PUT', BASE, {'gateway_id': 'x', 'enabled': False, 'config': CONFIG}),
            ('POST', f'{BASE}/probe', {'config': CONFIG}),
        ]
        for method, url, body in requests:
            r = await client.request(
                method, url, json=body, headers=_auth(k[caller], **extra_headers)
            )
            assert r.status_code == 403, (method, url, r.text)
    assert await CustomerGatewayStore.masked_status(ORG) == []
    assert (
        await CustomerGatewayStore.get_org_gateway(ORG)
    ).gateway_id == 'litellm-prod'


async def test_org_admin_cannot_change_or_probe_the_gateway_configuration(keys):
    k = await keys()
    async with _client() as client:
        r = await _configure(client, k['admin'])
        assert r.status_code == 403
        assert 'manage_llm_gateway' in r.text
        r = await client.post(
            f'{BASE}/probe', json={'config': CONFIG}, headers=_auth(k['admin'])
        )
        assert r.status_code == 403
    assert await CustomerGatewayStore.get_org_gateway(ORG) is None


async def test_wrong_key_or_unusable_model_is_reported_on_save(keys):
    k = await keys()
    async with _client() as client:
        assert (await _configure(client, k['super'])).status_code == 200

        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': REVOKED_KEY, 'models': ['deepseek']},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 422
        assert r.json()['detail']['error'] == 'gateway_check_failed'
        assert 'refused' in r.json()['detail']['detail']

        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': LIMITED_KEY, 'models': ['deepseek', 'sonnet']},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 422
        assert r.json()['detail']['unavailable_models'] == ['sonnet']

        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': GOOD_KEY, 'models': ['opus']},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 422
        assert r.json()['detail']['error'] == 'invalid_request'

        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': GOOD_KEY},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 422
        assert 'required for a new credential' in r.text
    assert await CustomerGatewayStore.masked_status(ORG) == []


async def test_unreachable_gateway_is_reported_on_save_and_can_be_switched_off(keys):
    k = await keys()
    async with _client(_unreachable) as client:
        r = await _configure(client, k['super'])
        assert r.status_code == 422
        assert r.json()['detail']['detail'] == 'unreachable: ConnectError'
        assert await CustomerGatewayStore.get_org_gateway(ORG) is None

        r = await client.post(
            f'{BASE}/probe', json={'config': CONFIG}, headers=_auth(k['super'])
        )
        assert r.status_code == 200
        assert r.json()['ok'] is False

        r = await _configure(client, k['super'], enabled=False)
        assert r.status_code == 200
        assert r.json()['enabled'] is False


async def test_invalid_configuration_is_refused(keys):
    k = await keys()
    async with _client() as client:
        r = await client.put(
            BASE,
            json={
                'gateway_id': 'gw',
                'enabled': True,
                'config': {**CONFIG, 'base_url': 'http://plain.example'},
            },
            headers=_auth(k['super']),
        )
        assert r.status_code == 422
        assert 'base_url must be https' in r.text


async def test_credentials_need_a_gateway_configuration(keys):
    k = await keys()
    async with _client() as client:
        r = await client.put(
            f'{BASE}/credentials/{SUSAN}',
            json={'key': GOOD_KEY, 'models': ['deepseek']},
            headers=_auth(k['admin']),
        )
        assert r.status_code == 409
        assert r.json()['detail']['error'] == 'gateway_not_configured'


async def test_validate_reports_stored_keys_that_fail(keys):
    """Keys saved before checks existed (the CLI wrote them unchecked) are found."""
    k = await keys()
    async with _client() as client:
        assert (await _configure(client, k['super'])).status_code == 200
        await CustomerGatewayStore.set_member_credential(
            ORG, SUSAN, GOOD_KEY, ['deepseek', 'sonnet'], 'op'
        )
        await CustomerGatewayStore.set_member_credential(
            ORG, DAVID, REVOKED_KEY, ['deepseek'], 'op'
        )
        r = await client.post(f'{BASE}/credentials/validate', headers=_auth(k['admin']))
    assert r.status_code == 200
    by_user = {row['user_id']: row for row in r.json()}
    assert by_user[str(SUSAN)]['ok'] is True
    assert by_user[str(DAVID)]['ok'] is False
    assert 'refused' in by_user[str(DAVID)]['detail']
    assert GOOD_KEY not in r.text and REVOKED_KEY not in r.text
