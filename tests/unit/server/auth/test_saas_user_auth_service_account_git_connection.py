import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from openhands.app_server.integrations.provider import ProviderHandler, ProviderToken
from openhands.app_server.integrations.service_types import (
    AuthenticationError,
    ProviderType,
    Repository,
)
from openhands.app_server.user.auth_user_context import AuthUserContext
from server.auth.saas_user_auth import SaasUserAuth
from server.services.service_account_git_connection_service import (
    ServiceAccountGitConnectionError,
)
from storage.user import ACCOUNT_TYPE_SERVICE

GET_PROVIDER_TOKEN = (
    'server.services.service_account_git_connection_service.'
    'ServiceAccountGitConnectionService.get_provider_token'
)
ADMIN_FIX = 'An organization admin can fix this under Settings > Service Accounts.'


def _auth(account_type: str = ACCOUNT_TYPE_SERVICE) -> SaasUserAuth:
    auth = SaasUserAuth(
        refresh_token=SecretStr(''),
        user_id=str(uuid.uuid4()),
        account_type=account_type,
    )
    auth.get_effective_org_id = AsyncMock(return_value=uuid.uuid4())
    return auth


def _connection(provider: ProviderType):
    return provider, ProviderToken(
        token=SecretStr('managed-token'), host='git.example.com', managed=True
    )


@pytest.mark.asyncio
async def test_service_account_uses_only_admin_managed_git_connection():
    org_id = uuid.uuid4()
    service_account_id = uuid.uuid4()
    auth = SaasUserAuth(
        refresh_token=SecretStr(''),
        user_id=str(service_account_id),
        account_type=ACCOUNT_TYPE_SERVICE,
    )
    auth.get_effective_org_id = AsyncMock(return_value=org_id)
    managed = (
        ProviderType.BITBUCKET_DATA_CENTER,
        ProviderToken(
            token=SecretStr('repository-token'),
            host='bitbucket.example.com',
        ),
    )

    with patch(
        'server.services.service_account_git_connection_service.'
        'ServiceAccountGitConnectionService.get_provider_token',
        AsyncMock(return_value=managed),
    ) as get_provider_token:
        tokens = await auth.get_provider_tokens()

    assert tokens == {ProviderType.BITBUCKET_DATA_CENTER: managed[1]}
    get_provider_token.assert_awaited_once_with(org_id, service_account_id)


@pytest.mark.asyncio
async def test_service_account_without_managed_connection_has_no_provider_tokens():
    org_id = uuid.uuid4()
    auth = SaasUserAuth(
        refresh_token=SecretStr(''),
        user_id=str(uuid.uuid4()),
        account_type=ACCOUNT_TYPE_SERVICE,
    )
    auth.get_effective_org_id = AsyncMock(return_value=org_id)
    auth.get_secrets = AsyncMock()

    with patch(
        'server.services.service_account_git_connection_service.'
        'ServiceAccountGitConnectionService.get_provider_token',
        AsyncMock(return_value=None),
    ):
        tokens = await auth.get_provider_tokens()

    assert tokens == {}
    auth.get_secrets.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('connection', 'requested', 'expected'),
    [
        (None, None, 'This service account has no Git connection.'),
        (
            ProviderType.BITBUCKET_DATA_CENTER,
            ProviderType.GITHUB,
            'This service account has no GitHub Git connection.',
        ),
        (
            ProviderType.GITHUB,
            None,
            "This service account's GitHub connection cannot access acme/repo. "
            'Check the repository name and that the GitHub App installation '
            'includes the repository.',
        ),
        (
            ProviderType.BITBUCKET_DATA_CENTER,
            ProviderType.BITBUCKET_DATA_CENTER,
            "This service account's Bitbucket Data Center connection cannot access "
            'acme/repo. Check the repository name and that the access token is '
            'still valid and can read the repository.',
        ),
    ],
)
async def test_service_account_git_url_failure_says_what_an_admin_must_fix(
    connection, requested, expected
):
    context = AuthUserContext(user_auth=_auth())
    managed = _connection(connection) if connection else None

    # The provider's repository lookup is a call to GitHub / Bitbucket.
    with (
        patch(GET_PROVIDER_TOKEN, AsyncMock(return_value=managed)),
        patch.object(
            ProviderHandler,
            'verify_repo_provider',
            AsyncMock(side_effect=AuthenticationError('Unable to access repo')),
        ),
        pytest.raises(Exception) as raised,
    ):
        await context.get_authenticated_git_url(
            'acme/repo', specified_provider=requested
        )

    assert str(raised.value) == f'{expected} {ADMIN_FIX}'
    assert not isinstance(raised.value, AuthenticationError)


@pytest.mark.asyncio
async def test_service_account_non_access_failure_keeps_its_own_error(monkeypatch):
    monkeypatch.delenv('ALLOW_INSECURE_GIT_ACCESS', raising=False)
    managed = (
        ProviderType.BITBUCKET_DATA_CENTER,
        ProviderToken(
            token=SecretStr('managed-token'),
            host='http://bitbucket.example.com',
            managed=True,
        ),
    )
    repository = Repository(
        id='1',
        full_name='acme/repo',
        git_provider=ProviderType.BITBUCKET_DATA_CENTER,
        is_public=False,
    )
    context = AuthUserContext(user_auth=_auth())

    with (
        patch(GET_PROVIDER_TOKEN, AsyncMock(return_value=managed)),
        patch.object(
            ProviderHandler,
            'verify_repo_provider',
            AsyncMock(return_value=repository),
        ),
        pytest.raises(ValueError, match='insecure git repository over HTTP'),
    ):
        await context.get_authenticated_git_url('acme/repo')


@pytest.mark.asyncio
async def test_human_git_url_failure_keeps_the_provider_error():
    auth = _auth(account_type='human')
    auth.provider_tokens = {ProviderType.GITHUB: ProviderToken(token=SecretStr('t'))}
    context = AuthUserContext(user_auth=auth)

    with (
        patch.object(
            ProviderHandler,
            'verify_repo_provider',
            AsyncMock(side_effect=AuthenticationError('Unable to access repo')),
        ),
        pytest.raises(Exception) as raised,
    ):
        await context.get_authenticated_git_url('acme/repo')

    assert str(raised.value) == (
        'Git provider authentication issue when getting remote URL'
    )


@pytest.mark.asyncio
async def test_unusable_managed_connection_is_a_403_with_the_admin_fix():
    message = f'GitHub App broken. {ADMIN_FIX}'
    with (
        patch(
            GET_PROVIDER_TOKEN,
            AsyncMock(side_effect=ServiceAccountGitConnectionError(message)),
        ),
        pytest.raises(HTTPException) as raised,
    ):
        await _auth().get_provider_tokens()

    assert raised.value.status_code == 403
    assert raised.value.detail == message
