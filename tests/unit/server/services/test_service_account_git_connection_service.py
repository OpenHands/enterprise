import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from openhands.app_server.integrations.service_types import ProviderType
from server.routes.org_models import (
    BitbucketDataCenterServiceAccountGitConnection,
    GitHubAppServiceAccountGitConnection,
)
from server.services.service_account_git_connection_service import (
    ServiceAccountGitConnectionService,
)
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import ACCOUNT_TYPE_SERVICE


@pytest.fixture
async def service_account(async_session_maker, create_org, create_user):
    org = create_org()
    user = create_user(current_org_id=org.id, account_type=ACCOUNT_TYPE_SERVICE)
    async with async_session_maker() as session:
        role = Role(name=f'service_account_{uuid.uuid4().hex}', rank=2000)
        session.add(role)
        await session.flush()
        session.add(
            OrgMember(
                org_id=org.id,
                user_id=user.id,
                role_id=role.id,
                llm_api_key='',
                status='active',
                agent_settings_diff={},
                conversation_settings_diff={},
            )
        )
        await session.commit()
    return org.id, user.id


@pytest.fixture
async def connection_service(oauth_v2_stores, async_session_maker):
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                'storage.service_account_git_connection_store.a_session_maker',
                async_session_maker,
            )
        )
        service = ServiceAccountGitConnectionService()
        service._validate_bitbucket_credentials = AsyncMock()
        service._validate_github_credentials = AsyncMock()
        yield service


@pytest.mark.asyncio
async def test_bitbucket_connection_is_encrypted_and_resolves_provider_token(
    connection_service,
    service_account,
    async_session_maker,
):
    org_id, service_account_id = service_account

    response = await connection_service.upsert(
        org_id,
        service_account_id,
        BitbucketDataCenterServiceAccountGitConnection(
            provider='bitbucket_data_center',
            host='https://bitbucket.example.com/',
            token=SecretStr('repository-token'),
        ),
    )

    assert response.model_dump(mode='json') == {
        'provider': 'bitbucket_data_center',
        'host': 'bitbucket.example.com',
        'github_app_id': None,
        'github_installation_id': None,
    }
    provider, token = await connection_service.get_provider_token(
        org_id, service_account_id
    )
    assert provider == ProviderType.BITBUCKET_DATA_CENTER
    assert token.token == SecretStr('repository-token')
    assert token.host == 'bitbucket.example.com'
    assert token.allow_token_in_url is False

    async with async_session_maker() as session:
        raw = (
            await session.execute(
                text(
                    'SELECT credentials FROM service_account_git_connections '
                    'WHERE service_account_id = :service_account_id'
                ),
                {'service_account_id': service_account_id},
            )
        ).scalar_one()
    assert 'repository-token' not in raw


@pytest.mark.asyncio
async def test_bitbucket_host_rejects_embedded_credentials(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    with pytest.raises(ValueError, match='must not include credentials'):
        await connection_service.upsert(
            org_id,
            service_account_id,
            BitbucketDataCenterServiceAccountGitConnection(
                provider='bitbucket_data_center',
                host='https://user:password@bitbucket.example.com',
                token=SecretStr('repository-token'),
            ),
        )

    assert await connection_service.store.get(org_id, service_account_id) is None


@pytest.mark.asyncio
async def test_github_app_connection_mints_current_installation_token(
    connection_service,
    service_account,
):
    org_id, service_account_id = service_account
    private_key = SecretStr(
        '-----BEGIN PRIVATE KEY-----\nprivate-key\n-----END PRIVATE KEY-----'
    )
    connection_service._validate_github_private_key = lambda value: None

    await connection_service.upsert(
        org_id,
        service_account_id,
        GitHubAppServiceAccountGitConnection(
            provider='github',
            app_id=123,
            installation_id=456,
            private_key=private_key,
        ),
    )

    with patch.object(
        connection_service,
        '_mint_github_app_token',
        AsyncMock(return_value='ghs-current-installation-token'),
    ) as mint:
        provider, token = await connection_service.get_provider_token(
            org_id, service_account_id
        )

    assert provider == ProviderType.GITHUB
    assert token.token == SecretStr('ghs-current-installation-token')
    assert token.host is None
    assert token.allow_token_in_url is False
    mint.assert_awaited_once_with(123, 456, private_key.get_secret_value())


@pytest.mark.asyncio
async def test_bitbucket_validation_requires_successful_scoped_access_probe():
    verify_access = AsyncMock(side_effect=RuntimeError('401 Unauthorized'))
    with patch(
        'openhands.app_server.integrations.bitbucket_data_center.service.base.'
        'BitbucketDCMixinBase.verify_access',
        verify_access,
    ):
        with pytest.raises(
            ValueError,
            match='Could not authenticate to Bitbucket Data Center',
        ):
            await ServiceAccountGitConnectionService._validate_bitbucket_credentials(
                'bitbucket.example.com', 'invalid-token'
            )

    verify_access.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_invalid_credentials_are_not_stored(connection_service, service_account):
    org_id, service_account_id = service_account
    connection_service._validate_bitbucket_credentials.side_effect = ValueError(
        'Could not authenticate'
    )

    with pytest.raises(ValueError, match='Could not authenticate'):
        await connection_service.upsert(
            org_id,
            service_account_id,
            BitbucketDataCenterServiceAccountGitConnection(
                provider='bitbucket_data_center',
                host='bitbucket.example.com',
                token=SecretStr('bad-token'),
            ),
        )

    assert await connection_service.get(org_id, service_account_id) is None


@pytest.mark.asyncio
async def test_invalid_rotation_preserves_existing_credentials(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    await connection_service.upsert(
        org_id,
        service_account_id,
        BitbucketDataCenterServiceAccountGitConnection(
            provider='bitbucket_data_center',
            host='bitbucket.example.com',
            token=SecretStr('working-token'),
        ),
    )
    connection_service._validate_bitbucket_credentials.side_effect = ValueError(
        'Could not authenticate'
    )

    with pytest.raises(ValueError, match='Could not authenticate'):
        await connection_service.upsert(
            org_id,
            service_account_id,
            BitbucketDataCenterServiceAccountGitConnection(
                provider='bitbucket_data_center',
                host='bitbucket.example.com',
                token=SecretStr('bad-token'),
            ),
        )

    _, token = await connection_service.get_provider_token(org_id, service_account_id)
    assert token.token == SecretStr('working-token')


@pytest.mark.asyncio
async def test_delete_revokes_connection(connection_service, service_account):
    org_id, service_account_id = service_account
    await connection_service.upsert(
        org_id,
        service_account_id,
        BitbucketDataCenterServiceAccountGitConnection(
            provider='bitbucket_data_center',
            host='bitbucket.example.com',
            token=SecretStr('repository-token'),
        ),
    )

    assert await connection_service.delete(org_id, service_account_id) is True
    assert await connection_service.get(org_id, service_account_id) is None
    assert (
        await connection_service.get_provider_token(org_id, service_account_id) is None
    )
