"""The Super Admin beta gate on proxy secret delivery (OHE-4274).

An organization gets placeholders, and the proxy gets its values, only while
the operator runs the secret proxy, the ``ENABLE_SECRET_PROXY`` Instance
switch is on and an include rule on that flag names the organization. Turning
any of that off revokes live grants, and turning it back on does not bring
them back. The feature flag service, the stores and the service run for real
against the test database; only the proxy's management API is stood in for.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Response
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.integrations.provider import CustomSecret, SecretDelivery
from openhands.app_server.secrets.secrets_models import Secrets
from server.routes.feature_flags import (
    SECRET_PROXY_REVOKED_HEADER,
    SECRET_PROXY_WINDOW_HEADER,
    UpdateFlagRequest,
    update_flag,
)
from server.secret_proxy import eligibility
from server.secret_proxy import service as proxy_service
from server.secret_proxy.eligibility import SECRET_PROXY_FLAG
from server.services.feature_flag_service import feature_flag_service
from storage.feature_flag import FeatureFlagRuleEffect
from storage.feature_flag_store import FeatureFlagStore
from storage.saas_secrets_store import SaasSecretsStore
from storage.stored_secret_proxy_grant import StoredSecretProxyGrant

# The same values as in conftest.py.
USER_ID = 'user-id'
SANDBOX_ID = 'sandbox-1'
REAL_VALUE = 'real-token-value'


@pytest.fixture
async def proxy_secret(secret_proxy_transport, jwt_service, org_id) -> None:
    """One proxy-delivered personal secret in ``org_id``. Eligibility is up to
    each test."""
    await SaasSecretsStore(USER_ID, jwt_service, effective_org_id=org_id).store(
        Secrets(
            custom_secrets={
                'PERSONAL_TOKEN': CustomSecret(
                    secret=SecretStr(REAL_VALUE),
                    delivery=SecretDelivery.PROXY,
                    proxy_hosts=('api.example.com',),
                )
            }
        )
    )


async def _launch(org_id: UUID, conversation_id: UUID | None = None):
    return await proxy_service.launch_secrets(
        user_id=USER_ID,
        org_id=org_id,
        org_only=False,
        names=None,
        taken=(),
        sandbox_id=SANDBOX_ID,
        conversation_id=conversation_id or uuid4(),
    )


async def _include(org: str) -> None:
    await FeatureFlagStore.create_rule(
        SECRET_PROXY_FLAG, FeatureFlagRuleEffect.INCLUDE, org_id=org
    )


async def _set_switch(enabled: bool) -> None:
    if await FeatureFlagStore.get_flag(SECRET_PROXY_FLAG) is None:
        await FeatureFlagStore.create_flag(key=SECRET_PROXY_FLAG, enabled=enabled)
    else:
        await FeatureFlagStore.update_flag(key=SECRET_PROXY_FLAG, enabled=enabled)
    feature_flag_service.invalidate(SECRET_PROXY_FLAG)


async def _grant_count(async_session_maker) -> int:
    async with async_session_maker() as session:
        return len((await session.execute(select(StoredSecretProxyGrant))).all())


# ---------------------------------------------------------------------------
# Flag off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_off_by_default_delivers_nothing(proxy_secret, sandbox, org_id):
    # Act: the transport is configured but no Super Admin turned the beta on.
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}
    assert await eligibility.org_eligible(org_id) is False
    assert (await proxy_service.sync_config())['secrets'] == []


@pytest.mark.asyncio
async def test_switch_on_without_an_allowlist_admits_no_org(
    proxy_secret, sandbox, org_id
):
    # Arrange: on, but no include rule names any organization.
    await _set_switch(True)

    # Act
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}
    assert await feature_flag_service.is_switched_on(SECRET_PROXY_FLAG) is True
    assert await eligibility.org_eligible(org_id) is False


@pytest.mark.asyncio
async def test_allowlisted_org_without_the_transport_is_not_eligible(
    proxy_secret, sandbox, org_id, monkeypatch
):
    # Arrange: the beta and the allowlist, but the operator runs no proxy.
    await _set_switch(True)
    await _include(str(org_id))
    monkeypatch.delenv('SECRET_PROXY_ENABLED')

    # Act
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}
    assert await eligibility.org_eligible(org_id) is False


# ---------------------------------------------------------------------------
# Wrong org
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_org_outside_the_allowlist_gets_nothing(
    proxy_secret, sandbox, org_id, create_org
):
    # Arrange: the allowlist names another organization only.
    other_org = create_org().id
    await _set_switch(True)
    await _include(str(other_org))

    # Act
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}
    assert await eligibility.org_eligible(org_id) is False
    assert await eligibility.org_eligible(other_org) is True
    assert (await proxy_service.sync_config())['secrets'] == []


@pytest.mark.asyncio
async def test_exclude_rule_wins_over_the_include_rule(proxy_secret, sandbox, org_id):
    # Arrange
    await _set_switch(True)
    await _include(str(org_id))
    await FeatureFlagStore.create_rule(
        SECRET_PROXY_FLAG, FeatureFlagRuleEffect.EXCLUDE, org_id=str(org_id)
    )

    # Act
    secrets = await _launch(org_id)

    # Assert
    assert secrets == {}


# ---------------------------------------------------------------------------
# Allowed org
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allowlisted_org_gets_a_placeholder_and_the_proxy_its_value(
    proxy_secret, sandbox, org_id
):
    # Arrange: rules may name the org in any case.
    await _set_switch(True)
    await _include(str(org_id).upper())

    # Act
    secrets = await _launch(org_id)
    config = await proxy_service.sync_config()

    # Assert
    placeholder = secrets['PERSONAL_TOKEN'].get_value()
    assert placeholder.startswith('ohsp_')
    assert [entry['replace']['proxy_value'] for entry in config['secrets']] == [
        placeholder
    ]
    assert config['secrets'][0]['source']['value'] == REAL_VALUE


# ---------------------------------------------------------------------------
# Disabling an active grant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabling_revokes_an_active_grant_and_reports_the_window(
    proxy_secret, sandbox, org_id, async_session_maker
):
    # Arrange: a live grant; the proxy has no management API configured, so
    # it only learns of the revocation at its next periodic poll.
    await _set_switch(True)
    await _include(str(org_id))
    await _launch(org_id)
    assert len((await proxy_service.sync_config())['secrets']) == 1

    # Act
    await _set_switch(False)
    revocation = await proxy_service.revoke_ineligible_grants()

    # Assert
    assert revocation == proxy_service.SecretProxyRevocation(
        revoked_grants=1, proxy_sync_requested=False, revoke_window_open=True
    )
    assert await _grant_count(async_session_maker) == 0
    assert (await proxy_service.sync_config())['secrets'] == []


@pytest.mark.asyncio
async def test_re_enabling_does_not_resurrect_a_revoked_grant(
    proxy_secret, sandbox, org_id
):
    # Arrange
    await _set_switch(True)
    await _include(str(org_id))
    conversation_id = uuid4()
    first = await _launch(org_id, conversation_id)
    await _set_switch(False)
    await proxy_service.revoke_ineligible_grants()

    # Act
    await _set_switch(True)
    config = await proxy_service.sync_config()
    relaunched = await _launch(org_id, conversation_id)

    # Assert: the running sandbox's placeholder stays dead; only an explicit
    # new launch mints a new one.
    assert config['secrets'] == []
    old = first['PERSONAL_TOKEN'].get_value()
    new = relaunched['PERSONAL_TOKEN'].get_value()
    assert new != old
    live = [
        entry['replace']['proxy_value']
        for entry in (await proxy_service.sync_config())['secrets']
    ]
    assert live == [new]


@pytest.mark.asyncio
async def test_removing_the_org_from_the_allowlist_revokes_at_the_next_poll(
    proxy_secret, sandbox, org_id, async_session_maker
):
    # Arrange: revoked by the poll itself, with no explicit revoke call.
    await _set_switch(True)
    await _include(str(org_id))
    await _launch(org_id)
    (rule,) = await FeatureFlagStore.list_rules(SECRET_PROXY_FLAG)

    # Act
    await FeatureFlagStore.delete_rule(rule.id)
    config = await proxy_service.sync_config()

    # Assert
    assert config['secrets'] == []
    assert await _grant_count(async_session_maker) == 0


@pytest.mark.asyncio
async def test_disabling_through_the_super_admin_switch_closes_the_window(
    proxy_secret, sandbox, org_id, monkeypatch, async_session_maker
):
    # Arrange: the management API acknowledges a sync request at once.
    await _set_switch(True)
    await _include(str(org_id))
    await _launch(org_id)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202)

    monkeypatch.setenv('SECRET_PROXY_MANAGEMENT_URL', 'http://proxy.test:9092')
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
    response = Response()

    # Act: what the Instance page toggle sends.
    await update_flag(
        MagicMock(),
        SECRET_PROXY_FLAG,
        UpdateFlagRequest(enabled=False),
        response,
        'admin',
    )

    # Assert
    assert response.headers[SECRET_PROXY_REVOKED_HEADER] == '1'
    assert response.headers[SECRET_PROXY_WINDOW_HEADER] == 'closed'
    assert [str(request.url) for request in requests] == [
        'http://proxy.test:9092/v1/sync'
    ]
    assert await _grant_count(async_session_maker) == 0


@pytest.mark.asyncio
async def test_disabled_org_keeps_the_stored_proxy_delivery(
    proxy_secret, sandbox, org_id, jwt_service
):
    # Arrange
    await _set_switch(True)
    await _include(str(org_id))

    # Act
    await _set_switch(False)
    store = SaasSecretsStore(USER_ID, jwt_service, effective_org_id=org_id)
    personal = await store.load_personal()
    runtime = await store.load()

    # Assert: still proxy-delivered, and its value still withheld from the
    # secrets a sandbox is given.
    assert personal is not None
    assert personal.custom_secrets['PERSONAL_TOKEN'].delivery == SecretDelivery.PROXY
    assert runtime is not None
    assert 'PERSONAL_TOKEN' not in runtime.custom_secrets
