import uuid
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.provider import ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from server.auth.saas_user_auth import SaasUserAuth
from storage.user import ACCOUNT_TYPE_SERVICE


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
