"""Shared fixtures for the secret proxy tests.

The stores, the service and the feature flag service run for real against the
test database; only the proxy's management API is stood in for, per test.
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from pydantic import SecretStr

from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.secret_proxy import service as proxy_service
from server.secret_proxy.eligibility import SECRET_PROXY_FLAG
from server.services.feature_flag_service import FeatureFlagService
from storage.feature_flag import FeatureFlagRuleEffect
from storage.feature_flag_store import FeatureFlagStore
from storage.org_secrets_store import OrgSecretsStore
from storage.saas_secrets_store import SaasSecretsStore

USER_ID = 'user-id'
SANDBOX_ID = 'sandbox-1'
CONTROL_TOKEN = 'test-control-token'


async def allowlist(org_id: UUID) -> None:
    """Turn the Instance switch on and add ``org_id`` to its allowlist."""
    if await FeatureFlagStore.get_flag(SECRET_PROXY_FLAG) is None:
        await FeatureFlagStore.create_flag(key=SECRET_PROXY_FLAG, enabled=True)
    else:
        await FeatureFlagStore.update_flag(key=SECRET_PROXY_FLAG, enabled=True)
    await FeatureFlagStore.create_rule(
        SECRET_PROXY_FLAG, FeatureFlagRuleEffect.INCLUDE, org_id=str(org_id)
    )


@pytest.fixture
def jwt_service():
    return JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )


@pytest.fixture
def org_id(create_org) -> UUID:
    return create_org().id


@pytest.fixture
def flag_db(async_session_maker, monkeypatch):
    """The feature flag service on the test database, with empty caches."""
    monkeypatch.setattr(
        'storage.feature_flag_store.a_session_maker', async_session_maker
    )
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    yield
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()


@pytest.fixture
def secret_proxy_transport(async_session_maker, jwt_service, flag_db, monkeypatch):
    """A deployment whose operator runs the secret proxy, on the test database.

    No organization is eligible yet: the Instance switch has no row.
    """
    for module in (
        'storage.gitlab_relay_lease_store',
        'storage.saas_secrets_store',
        'storage.org_secrets_store',
        'server.secret_proxy.service',
    ):
        monkeypatch.setattr(f'{module}.a_session_maker', async_session_maker)
    monkeypatch.setattr(proxy_service, 'get_jwt_service', lambda: jwt_service)
    monkeypatch.setattr(
        SaasSecretsStore,
        'get_instance',
        AsyncMock(
            side_effect=lambda user_id, effective_org_id=None: SaasSecretsStore(
                user_id, jwt_service, effective_org_id=effective_org_id
            )
        ),
    )
    monkeypatch.setattr(
        OrgSecretsStore,
        'get_instance',
        AsyncMock(side_effect=lambda org: OrgSecretsStore(org, jwt_service)),
    )
    monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
    monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', CONTROL_TOKEN)
    monkeypatch.delenv('SECRET_PROXY_MANAGEMENT_URL', raising=False)
    monkeypatch.delenv('SECRET_PROXY_REQUIRED_EGRESS_GROUP', raising=False)
    with patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        AsyncMock(return_value=MagicMock()),
    ):
        yield


@pytest.fixture
async def secret_proxy(secret_proxy_transport, org_id):
    """The secret proxy runs and ``org_id`` is on the beta allowlist."""
    await allowlist(org_id)


@pytest.fixture
async def sandbox(async_session_maker) -> str:
    async with async_session_maker() as session:
        session.add(StoredSandbox(id=SANDBOX_ID, sandbox_spec_id='spec'))
        await session.commit()
    return SANDBOX_ID
