"""The secret-lookup webhook passes an explicit GitLab grant scope (OHE-4328).

Fake identifiers and secret values only.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from openhands.app_server.event_callback import webhook_router
from openhands.app_server.integrations.service_types import ProviderType
from server.gitlab_relay import policy
from server.gitlab_relay.policy import SANDBOX_CLAIM, GitLabGrantScope

USER_ID = str(uuid.UUID(int=1))
ORG_ID = uuid.UUID(int=2)
FAKE_TOKEN = 'fake-gitlab-token-for-tests'

PROVIDER_TARGETS = [
    pytest.param({'provider_type': ProviderType.GITLAB.value}, id='provider_type'),
    pytest.param({'oauth_provider_id': 7}, id='oauth_provider_id'),
]


@pytest.fixture(autouse=True)
def gitlab_oauth_row():
    with patch.object(
        policy, 'is_gitlab_oauth_provider', new=AsyncMock(return_value=True)
    ) as mock:
        yield mock


@pytest.fixture
def grant_policy():
    with patch.object(
        policy, 'gitlab_grant_allowed', new=AsyncMock(return_value=True)
    ) as mock:
        yield mock


@pytest.fixture
def org_user_context():
    context = MagicMock()
    context.get_provider_tokens = AsyncMock(
        return_value={ProviderType.GITLAB: MagicMock()}
    )
    context.get_latest_token = AsyncMock(return_value=SecretStr(FAKE_TOKEN))
    context.get_named_oauth_secret_value = AsyncMock(return_value=SecretStr(FAKE_TOKEN))
    store = MagicMock()
    store.load = AsyncMock(
        return_value=MagicMock(
            custom_secrets={'GITLAB_TOKEN': MagicMock(secret=SecretStr(FAKE_TOKEN))}
        )
    )
    context.user_auth.get_secrets_store = AsyncMock(return_value=store)
    with patch.object(
        webhook_router,
        '_resolve_org_user_context',
        new=AsyncMock(return_value=context),
    ):
        yield context


@pytest.mark.parametrize('target', PROVIDER_TARGETS)
async def test_an_org_bound_provider_grant_is_judged_user_bound(target, grant_policy):
    assert await webhook_router._gitlab_grant_allowed(
        {'user_id': USER_ID, **target}, USER_ID, org_id=ORG_ID
    )
    grant_policy.assert_awaited_once_with(
        USER_ID, sandbox_id=None, org_id=ORG_ID, scope=GitLabGrantScope.USER
    )


@pytest.mark.parametrize('target', PROVIDER_TARGETS)
async def test_a_legacy_provider_grant_is_judged_user_bound(target, grant_policy):
    assert await webhook_router._gitlab_grant_allowed(
        {'user_id': USER_ID, **target}, USER_ID
    )
    grant_policy.assert_awaited_once_with(
        USER_ID, sandbox_id=None, org_id=None, scope=GitLabGrantScope.USER
    )


@pytest.mark.parametrize('target', PROVIDER_TARGETS)
async def test_a_provider_grant_keeps_its_sandbox_claim(target, grant_policy):
    payload = {'user_id': USER_ID, SANDBOX_CLAIM: 'sb-fake', **target}

    assert await webhook_router._gitlab_grant_allowed(payload, USER_ID, ORG_ID)
    grant_policy.assert_awaited_once_with(
        USER_ID, sandbox_id='sb-fake', org_id=ORG_ID, scope=GitLabGrantScope.USER
    )


async def test_a_custom_gitlab_token_grant_is_judged_org_bound(grant_policy):
    payload = {'user_id': USER_ID, 'secret_name': 'gitlab_token'}

    assert await webhook_router._gitlab_grant_allowed(payload, USER_ID, ORG_ID)
    grant_policy.assert_awaited_once_with(
        USER_ID, sandbox_id=None, org_id=ORG_ID, scope=GitLabGrantScope.ORG
    )


@pytest.mark.parametrize(
    'target',
    [
        pytest.param({'provider_type': ProviderType.GITHUB.value}, id='github'),
        pytest.param({'secret_name': 'SOME_OTHER_SECRET'}, id='custom'),
    ],
)
async def test_non_gitlab_grants_skip_the_policy(target, grant_policy):
    assert await webhook_router._gitlab_grant_allowed(
        {'user_id': USER_ID, **target}, USER_ID, ORG_ID
    )
    grant_policy.assert_not_awaited()


@pytest.mark.parametrize('target', PROVIDER_TARGETS)
async def test_a_refused_org_bound_provider_grant_reads_no_secret(
    target, grant_policy, org_user_context
):
    grant_policy.return_value = False
    payload = {'user_id': USER_ID, 'org_id': str(ORG_ID), **target}

    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(payload, USER_ID)

    assert exc.value.status_code == 403
    assert grant_policy.await_args.kwargs['scope'] == GitLabGrantScope.USER
    org_user_context.get_provider_tokens.assert_not_awaited()
    org_user_context.get_latest_token.assert_not_awaited()
    org_user_context.get_named_oauth_secret_value.assert_not_awaited()


async def test_an_allowed_org_bound_provider_grant_reads_the_user_token(
    grant_policy, org_user_context
):
    payload = {
        'user_id': USER_ID,
        'org_id': str(ORG_ID),
        'provider_type': ProviderType.GITLAB.value,
    }

    await webhook_router._get_org_secret(payload, USER_ID)

    assert grant_policy.await_args.kwargs['scope'] == GitLabGrantScope.USER
    org_user_context.get_latest_token.assert_awaited_once_with(ProviderType.GITLAB)


async def test_an_allowed_custom_gitlab_token_reads_the_org_store(
    grant_policy, org_user_context
):
    payload = {'user_id': USER_ID, 'org_id': str(ORG_ID), 'secret_name': 'GITLAB_TOKEN'}

    await webhook_router._get_org_secret(payload, USER_ID)

    grant_policy.assert_awaited_once_with(
        USER_ID, sandbox_id=None, org_id=ORG_ID, scope=GitLabGrantScope.ORG
    )
    store = await org_user_context.user_auth.get_secrets_store()
    store.load.assert_awaited_once()
