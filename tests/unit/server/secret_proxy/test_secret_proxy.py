"""Tests for proxy secret delivery: placeholders for sandboxes and the config
the secret proxy applies.

The stores and the service run for real against the test database; only the
proxy's management API is stood in for. Every test here runs with the
organization on the Super Admin beta allowlist (``conftest.secret_proxy``);
the beta gate itself is covered in ``test_secret_proxy_beta.py``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, select

from openhands.app_server.integrations.provider import CustomSecret, SecretDelivery
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.secrets.secrets_models import Secrets
from server.secret_proxy import service as proxy_service
from server.secret_proxy.routes import build_router
from storage.org_secrets_store import OrgSecretsStore
from storage.saas_secrets_store import SaasSecretsStore
from storage.stored_secret_proxy_grant import StoredSecretProxyGrant

# The same values as in conftest.py.
USER_ID = 'user-id'
SANDBOX_ID = 'sandbox-1'
CONTROL_TOKEN = 'test-control-token'
REAL_VALUE = 'real-token-value'
SYNC_URL = '/api/secret-proxy/api/v1/proxy/sync'
GITLAB_NAME = 'GITLAB_TOKEN'
OTHER_NAME = 'OTHER_TOKEN'
GITLAB_VALUE = 'synthetic-gitlab-value'
OTHER_VALUE = 'synthetic-other-value'


@pytest.fixture
async def personal_store(secret_proxy, jwt_service, org_id) -> SaasSecretsStore:
    """The member's store, holding one proxy-delivered personal secret."""
    store = SaasSecretsStore(USER_ID, jwt_service, effective_org_id=org_id)
    await store.store(
        Secrets(
            custom_secrets={
                'PERSONAL_TOKEN': CustomSecret(
                    secret=SecretStr(REAL_VALUE),
                    description='internal API',
                    delivery=SecretDelivery.PROXY,
                    proxy_hosts=('api.example.com', '*.example.org'),
                )
            }
        )
    )
    return store


@pytest.fixture
async def org_store(secret_proxy, jwt_service, org_id) -> OrgSecretsStore:
    """The org's store, holding one proxy-delivered shared secret."""
    store = OrgSecretsStore(org_id, jwt_service)
    await store.create_shared(
        'ORG_TOKEN',
        'org-real-value',
        None,
        'admin-id',
        delivery=SecretDelivery.PROXY,
        proxy_hosts=['org.example.com'],
    )
    return store


async def _launch(org_id: UUID, **overrides):
    kwargs = {
        'user_id': USER_ID,
        'org_id': org_id,
        'org_only': False,
        'names': None,
        'taken': (),
        'sandbox_id': SANDBOX_ID,
        'conversation_id': uuid4(),
        **overrides,
    }
    return await proxy_service.launch_secrets(**kwargs)


# ---------------------------------------------------------------------------
# What a conversation receives
# ---------------------------------------------------------------------------


async def _store_policy_test_tokens(personal_store: SaasSecretsStore) -> None:
    await personal_store.store(
        Secrets(
            custom_secrets={
                name: CustomSecret(
                    secret=SecretStr(value),
                    delivery=SecretDelivery.PROXY,
                    proxy_hosts=('relay.example.test',),
                )
                for name, value in (
                    (GITLAB_NAME, GITLAB_VALUE),
                    ('openhands_api_key', 'synthetic-user-key'),
                    ('MCP_API_KEY', 'synthetic-mcp-key'),
                    (OTHER_NAME, OTHER_VALUE),
                )
            }
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('suppressed', [False, True], ids=['direct', 'brokered'])
async def test_launch_restricted_credentials_follow_sandbox_policy(
    personal_store, sandbox, org_id, monkeypatch, suppressed
):
    await _store_policy_test_tokens(personal_store)
    policy = AsyncMock(return_value=suppressed)
    monkeypatch.setattr(proxy_service, 'gitlab_suppressed_for_sandbox', policy)

    launched = await _launch(org_id)

    assert OTHER_NAME in launched
    for name in (GITLAB_NAME, 'openhands_api_key', 'MCP_API_KEY'):
        assert (name in launched) is not suppressed
    policy.assert_awaited_once_with(SANDBOX_ID)


@pytest.mark.asyncio
async def test_sync_drops_credential_grants_and_keeps_unrelated_grant(
    personal_store, sandbox, org_id, monkeypatch
):
    await _store_policy_test_tokens(personal_store)
    policy = AsyncMock(return_value=False)
    monkeypatch.setattr(proxy_service, 'gitlab_suppressed_for_sandbox', policy)
    launched = await _launch(org_id)
    assert {GITLAB_NAME, OTHER_NAME, 'openhands_api_key', 'MCP_API_KEY'} <= set(
        launched
    )

    policy.reset_mock()
    policy.return_value = True
    config = await proxy_service.sync_config()

    values = {entry['source']['value'] for entry in config['secrets']}
    assert OTHER_VALUE in values
    assert not {GITLAB_VALUE, 'synthetic-user-key', 'synthetic-mcp-key'} & values
    policy.assert_awaited_once_with(SANDBOX_ID)


@pytest.mark.asyncio
async def test_launch_gets_a_placeholder_instead_of_the_value(
    personal_store, sandbox, org_id
):
    # Act
    secrets = await _launch(org_id)

    # Assert
    placeholder = secrets['PERSONAL_TOKEN'].get_value()
    assert placeholder.startswith('ohsp_')
    assert REAL_VALUE not in placeholder
    assert 'api.example.com, *.example.org' in secrets['PERSONAL_TOKEN'].description


@pytest.mark.asyncio
async def test_relaunch_of_a_conversation_keeps_its_placeholder(
    personal_store, sandbox, org_id
):
    # Arrange
    conversation_id = uuid4()
    first = await _launch(org_id, conversation_id=conversation_id)

    # Act
    second = await _launch(org_id, conversation_id=conversation_id)

    # Assert
    assert second['PERSONAL_TOKEN'].get_value() == first['PERSONAL_TOKEN'].get_value()


@pytest.mark.asyncio
async def test_each_conversation_gets_its_own_placeholder(
    personal_store, sandbox, org_id
):
    # Act
    first = await _launch(org_id)
    second = await _launch(org_id)

    # Assert
    assert second['PERSONAL_TOKEN'].get_value() != first['PERSONAL_TOKEN'].get_value()


@pytest.mark.asyncio
async def test_profile_secret_scope_limits_the_placeholders(
    personal_store, org_store, sandbox, org_id
):
    # Act
    secrets = await _launch(org_id, names=['ORG_TOKEN'])

    # Assert
    assert set(secrets) == {'ORG_TOKEN'}


@pytest.mark.asyncio
async def test_name_supplied_by_another_source_gets_no_placeholder(
    personal_store, sandbox, org_id
):
    # Act: a provider token of the same name outranks a custom secret.
    secrets = await _launch(org_id, taken={'PERSONAL_TOKEN'})

    # Assert
    assert secrets == {}


@pytest.mark.asyncio
async def test_org_scoped_launch_gets_only_the_shared_secrets(
    personal_store, org_store, sandbox, org_id
):
    # Act
    secrets = await _launch(org_id, org_only=True)

    # Assert
    assert set(secrets) == {'ORG_TOKEN'}
    assert secrets['ORG_TOKEN'].scope == 'organization'


@pytest.mark.asyncio
async def test_personal_only_launch_excludes_the_shared_secrets(
    personal_store, org_store, sandbox, org_id
):
    # A personal profile in PERSONAL_ONLY secrets mode (OHE-3842): the
    # opposite exclusion from org_only, on the merged (non-org-only) path.
    # Act
    secrets = await _launch(org_id, personal_only=True)

    # Assert
    assert set(secrets) == {'PERSONAL_TOKEN'}
    assert secrets['PERSONAL_TOKEN'].scope == 'personal'


@pytest.mark.asyncio
async def test_nothing_is_delivered_where_no_secret_proxy_runs(
    personal_store, sandbox, org_id, monkeypatch
):
    # Arrange
    monkeypatch.delenv('SECRET_PROXY_ENABLED')

    # Act
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}


# ---------------------------------------------------------------------------
# What the proxy is told
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_swaps_the_placeholder_only_for_the_approved_hosts(
    personal_store, sandbox, org_id
):
    # Arrange
    secrets = await _launch(org_id)

    # Act
    config = await proxy_service.sync_config()

    # Assert
    assert config['secrets'] == [
        {
            'source': {'type': 'control_plane', 'value': REAL_VALUE},
            'replace': {'proxy_value': secrets['PERSONAL_TOKEN'].get_value()},
            'rules': [
                {'host': 'api.example.com', 'require_tls': True},
                {'host': '*.example.org', 'require_tls': True},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_secret_switched_to_direct_is_revoked_at_the_proxy(
    personal_store, sandbox, org_id
):
    # Arrange
    await _launch(org_id)

    # Act
    await personal_store.store(
        Secrets(custom_secrets={'PERSONAL_TOKEN': CustomSecret(secret=SecretStr('v'))})
    )

    # Assert
    assert (await proxy_service.sync_config())['secrets'] == []


@pytest.mark.asyncio
async def test_deleting_the_sandbox_revokes_its_placeholders(
    personal_store, sandbox, org_id, async_session_maker
):
    # Arrange
    await _launch(org_id)

    # Act
    async with async_session_maker() as session:
        await session.execute(delete(StoredSandbox).where(StoredSandbox.id == sandbox))
        await session.commit()

    # Assert
    assert (await proxy_service.sync_config())['secrets'] == []
    async with async_session_maker() as session:
        assert (await session.execute(select(StoredSecretProxyGrant))).all() == []


def _management_api(monkeypatch, handler) -> None:
    """Stand in for the proxy's management API."""
    monkeypatch.setenv('SECRET_PROXY_MANAGEMENT_URL', 'http://proxy.test:9092')
    monkeypatch.setenv('SECRET_PROXY_MANAGEMENT_KEY', 'management-key')
    monkeypatch.setattr(
        proxy_service,
        'httpx',
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            HTTPError=httpx.HTTPError,
        ),
    )


@pytest.mark.asyncio
async def test_new_placeholder_asks_the_proxy_to_sync_at_once(
    personal_store, sandbox, org_id, monkeypatch
):
    # Arrange
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202)

    _management_api(monkeypatch, handler)

    # Act
    await _launch(org_id)

    # Assert
    (request,) = requests
    assert request.method == 'POST'
    assert str(request.url) == 'http://proxy.test:9092/v1/sync'
    assert request.headers['Authorization'] == 'Bearer management-key'


@pytest.mark.asyncio
async def test_launch_survives_an_unreachable_proxy(
    personal_store, sandbox, org_id, monkeypatch
):
    # Arrange
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('proxy is down')

    _management_api(monkeypatch, handler)

    # Act
    secrets = await _launch(org_id)

    # Assert: the proxy picks the placeholder up at its next poll.
    assert set(secrets) == {'PERSONAL_TOKEN'}


# ---------------------------------------------------------------------------
# The sync endpoint the proxy polls
# ---------------------------------------------------------------------------


@pytest.fixture
async def sync_client(personal_store, sandbox, org_id):
    """The sync endpoint, with one live placeholder to report."""
    await _launch(org_id)
    app = FastAPI()
    app.include_router(build_router())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://app.test'
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'headers',
    [{}, {'Authorization': 'Bearer wrong-token'}, {'Authorization': CONTROL_TOKEN}],
    ids=['no-token', 'wrong-token', 'not-a-bearer'],
)
async def test_sync_is_refused_without_the_proxy_token(sync_client, headers):
    # Act
    response = await sync_client.post(SYNC_URL, json={}, headers=headers)

    # Assert
    assert response.status_code == 401
    assert REAL_VALUE not in response.text


@pytest.mark.asyncio
async def test_sync_serves_the_config_and_forbids_caching_it(sync_client):
    # Act
    response = await sync_client.post(
        SYNC_URL,
        json={'config_hash': ''},
        headers={'Authorization': f'Bearer {CONTROL_TOKEN}'},
    )

    # Assert
    assert response.status_code == 200
    assert response.json()['secrets'][0]['source']['value'] == REAL_VALUE
    assert response.json()['rules'] == [{'host': '*'}]
    assert response.headers['Cache-Control'].startswith('no-store')


@pytest.mark.asyncio
async def test_sync_confirms_only_the_hash_when_the_proxy_is_up_to_date(sync_client):
    # Arrange
    headers = {'Authorization': f'Bearer {CONTROL_TOKEN}'}
    current = (await sync_client.post(SYNC_URL, json={}, headers=headers)).json()

    # Act
    response = await sync_client.post(
        SYNC_URL, json={'config_hash': current['config_hash']}, headers=headers
    )

    # Assert
    assert response.json() == {'config_hash': current['config_hash']}
