import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from github import GithubException
from pydantic import SecretStr
from sqlalchemy import text

from openhands.app_server.integrations.service_types import ProviderType
from server.routes.org_models import (
    BitbucketDataCenterServiceAccountGitConnection,
    GitHubAppServiceAccountGitConnection,
)
from server.services import service_account_git_connection_service as module
from server.services.service_account_git_connection_service import (
    ServiceAccountGitConnectionError,
    ServiceAccountGitConnectionService,
    _InstallationToken,
)
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import ACCOUNT_TYPE_SERVICE


@pytest.fixture(autouse=True)
def _no_cached_installation_tokens():
    module._installation_tokens.clear()
    module._installation_locks.clear()
    yield
    module._installation_tokens.clear()
    module._installation_locks.clear()


def _minted(token: str, lifetime: timedelta = timedelta(hours=1)):
    return _InstallationToken(token, datetime.now(UTC) + lifetime)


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
    assert token.managed is True
    assert token.github_installation_id is None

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
        AsyncMock(return_value=_minted('ghs-current-installation-token')),
    ) as mint:
        provider, token = await connection_service.get_provider_token(
            org_id, service_account_id
        )

    assert provider == ProviderType.GITHUB
    assert token.token == SecretStr('ghs-current-installation-token')
    assert token.host is None
    assert token.managed is True
    # Repository listing goes through this installation, not /user.
    assert token.github_installation_id == 456
    mint.assert_awaited_once_with(123, 456, private_key.get_secret_value(), host=None)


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


class _GithubIntegrationFailing:
    """GitHub's installation-token endpoint answering with ``error``."""

    error: Exception

    def __init__(self, auth):
        pass

    def get_access_token(self, installation_id):
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('error', 'reason'),
    [
        (
            GithubException(401, {'message': 'A JSON web token could not be decoded'}),
            'GitHub rejected the App ID or private key',
        ),
        (
            GithubException(403, {'message': 'This installation has been suspended'}),
            'GitHub refused the installation, which may be suspended',
        ),
        (
            GithubException(404, {'message': 'Not Found'}),
            'GitHub found no such installation of the app; it may have been '
            'uninstalled, or the installation ID is wrong',
        ),
        (
            GithubException(500, {'message': 'Server Error'}),
            'GitHub returned HTTP 500',
        ),
        (ConnectionError('Name or service not known'), 'GitHub could not be reached'),
    ],
)
async def test_github_app_mint_failure_tells_the_admin_what_to_fix(
    connection_service, service_account, error, reason
):
    org_id, service_account_id = service_account
    await connection_service.store.upsert(
        org_id,
        service_account_id,
        provider='github',
        host=None,
        credentials={'app_id': 123, 'installation_id': 456, 'private_key': 'pem'},
    )
    _GithubIntegrationFailing.error = error

    with patch(
        'server.services.service_account_git_connection_service.GithubIntegration',
        _GithubIntegrationFailing,
    ):
        with pytest.raises(ServiceAccountGitConnectionError) as at_runtime:
            await connection_service.get_provider_token(org_id, service_account_id)
        with pytest.raises(ValueError) as at_save:
            await ServiceAccountGitConnectionService()._validate_github_credentials(
                org_id, service_account_id, 123, 456, 'pem'
            )

    assert str(at_runtime.value) == (
        "The service account's GitHub App connection could not get an "
        f'installation token: {reason}. An organization admin can fix this '
        'under Settings > Service Accounts.'
    )
    assert str(at_save.value) == (
        f'Could not authenticate the GitHub App installation: {reason}. '
        'Verify the App ID, installation ID, and private key.'
    )


async def _store_github_app(connection_service, service_account, private_key='pem'):
    org_id, service_account_id = service_account
    await connection_service.store.upsert(
        org_id,
        service_account_id,
        provider='github',
        host=None,
        credentials={'app_id': 123, 'installation_id': 456, 'private_key': private_key},
    )


@pytest.mark.asyncio
async def test_installation_token_is_reused_until_half_its_life_is_left(
    connection_service, service_account
):
    await _store_github_app(connection_service, service_account)
    mint = AsyncMock(
        side_effect=[
            _minted('ghs-first', timedelta(minutes=31)),
            _minted('ghs-second'),
        ]
    )

    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        tokens = [
            (await connection_service.get_provider_token(*service_account))[1]
            for _ in range(3)
        ]
        assert [t.token.get_secret_value() for t in tokens] == ['ghs-first'] * 3

        module._installation_tokens[
            module._installation_key(*service_account, None, 123, 456, 'pem')
        ] = _minted('ghs-first', timedelta(minutes=29))
        _, refreshed = await connection_service.get_provider_token(*service_account)

    assert refreshed.token.get_secret_value() == 'ghs-second'
    assert mint.await_count == 2


@pytest.mark.asyncio
async def test_rotated_private_key_never_reuses_the_old_token(
    connection_service, service_account
):
    mint = AsyncMock(side_effect=[_minted('ghs-old-key'), _minted('ghs-new-key')])
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        await _store_github_app(connection_service, service_account, 'old-pem')
        _, old = await connection_service.get_provider_token(*service_account)
        await _store_github_app(connection_service, service_account, 'new-pem')
        _, new = await connection_service.get_provider_token(*service_account)

    assert old.token.get_secret_value() == 'ghs-old-key'
    assert new.token.get_secret_value() == 'ghs-new-key'


@pytest.mark.asyncio
async def test_saving_credentials_always_asks_github(service_account):
    mint = AsyncMock(return_value=_minted('ghs-token'))
    service = ServiceAccountGitConnectionService()
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        await service._github_installation_token(*service_account, 123, 456, 'pem')
        await service._validate_github_credentials(*service_account, 123, 456, 'pem')

    assert mint.await_count == 2


@pytest.mark.asyncio
async def test_disconnect_revokes_the_cached_installation_token(
    connection_service, service_account
):
    await _store_github_app(connection_service, service_account)
    revoked: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        revoked.append(request)
        return httpx.Response(204)

    real_client = httpx.AsyncClient
    with (
        patch.object(
            ServiceAccountGitConnectionService,
            '_mint_github_app_token',
            AsyncMock(return_value=_minted('ghs-live')),
        ),
        patch.object(
            module.httpx,
            'AsyncClient',
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(github), **kwargs
            ),
        ),
    ):
        await connection_service.get_provider_token(*service_account)
        assert await connection_service.delete(*service_account) is True

    assert [(r.method, str(r.url)) for r in revoked] == [
        ('DELETE', 'https://api.github.com/installation/token')
    ]
    assert revoked[0].headers['Authorization'] == 'Bearer ghs-live'
    assert module._installation_tokens == {}


@pytest.mark.parametrize(
    ('host', 'expected'),
    [
        ('bitbucket.example.com', 'bitbucket.example.com'),
        ('https://Bitbucket.Example.com:7990/', 'bitbucket.example.com:7990'),
        ('https://git.example.com/bitbucket/', 'git.example.com/bitbucket'),
    ],
)
def test_bitbucket_host_keeps_port_and_context_path(host, expected):
    assert ServiceAccountGitConnectionService._normalize_host(host) == expected


@pytest.mark.parametrize(
    ('host', 'error'),
    [
        ('http://bitbucket.example.com', 'must use HTTPS'),
        ('https://bitbucket.example.com:notaport', 'invalid port'),
        ('https://bitbucket.example.com/../admin', 'plain context path'),
        ('https://bitbucket.example.com/a%2Fb', 'plain context path'),
        ('https://bitbucket.example.com/?next=x', 'valid HTTPS host'),
        ('https://', 'valid HTTPS host'),
    ],
)
def test_bitbucket_host_rejects_unsafe_values(host, error):
    with pytest.raises(ValueError, match=error):
        ServiceAccountGitConnectionService._normalize_host(host)


# --- GitHub Enterprise Cloud (data residency) tenants ---

TENANT = 'octo-tenant.ghe.com'


def _github_body(host: str | None = None, private_key: str = 'pem'):
    return GitHubAppServiceAccountGitConnection(
        provider='github',
        app_id=123,
        installation_id=456,
        private_key=SecretStr(private_key),
        host=host,
    )


def _revocations():
    """Patch the revoke client; return the DELETE requests it receives."""
    revoked: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        revoked.append(request)
        return httpx.Response(204)

    real_client = httpx.AsyncClient
    return revoked, patch.object(
        module.httpx,
        'AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(github), **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'typed', [TENANT, f'https://{TENANT.upper()}/', f'  {TENANT}  ']
)
async def test_ghe_cloud_host_is_normalized_validated_stored_and_read_back(
    connection_service, service_account, typed
):
    org_id, service_account_id = service_account
    connection_service._validate_github_private_key = lambda value: None

    response = await connection_service.upsert(
        org_id, service_account_id, _github_body(typed)
    )

    connection_service._validate_github_credentials.assert_awaited_once_with(
        org_id, service_account_id, 123, 456, 'pem', host=TENANT
    )
    assert response.model_dump(mode='json') == {
        'provider': 'github',
        'host': TENANT,
        'github_app_id': 123,
        'github_installation_id': 456,
    }
    assert (await connection_service.get(org_id, service_account_id)) == response

    mint = AsyncMock(return_value=_minted('ghs-tenant'))
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        provider, token = await connection_service.get_provider_token(
            org_id, service_account_id
        )
    assert provider == ProviderType.GITHUB
    assert token.host == TENANT
    assert token.managed is True
    assert token.github_installation_id == 456
    mint.assert_awaited_once_with(123, 456, 'pem', host=TENANT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'typed', [None, '', '   ', 'github.com', 'https://GitHub.com/']
)
async def test_github_com_stays_the_default_host(
    connection_service, service_account, typed
):
    org_id, service_account_id = service_account
    connection_service._validate_github_private_key = lambda value: None

    response = await connection_service.upsert(
        org_id, service_account_id, _github_body(typed)
    )

    assert response.host is None
    connection_service._validate_github_credentials.assert_awaited_once_with(
        org_id, service_account_id, 123, 456, 'pem', host=None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'typed',
    [
        'http://octo-tenant.ghe.com',
        'octo-tenant.ghe.com:8443',
        'https://octo-tenant.ghe.com/api/v3',
        'https://user:secret@octo-tenant.ghe.com',
        'api.octo-tenant.ghe.com',
        'ghe.com',
        'octo-tenant.ghe.com.attacker.example',
        'github.example.com',
        'https://octo-tenant.ghe.com/?next=https://attacker.example',
    ],
)
async def test_unsafe_github_host_is_refused_and_keeps_the_previous_connection(
    connection_service, service_account, typed
):
    org_id, service_account_id = service_account
    connection_service._validate_github_private_key = lambda value: None
    await connection_service.upsert(org_id, service_account_id, _github_body(TENANT))
    connection_service._validate_github_credentials.reset_mock()

    with pytest.raises(ValueError, match='GitHub Enterprise Cloud host'):
        await connection_service.upsert(
            org_id, service_account_id, _github_body(typed, private_key='new-pem')
        )

    connection_service._validate_github_credentials.assert_not_awaited()
    stored = await connection_service.store.get(org_id, service_account_id)
    assert stored.host == TENANT
    assert stored.credentials['private_key'] == 'pem'


@pytest.mark.asyncio
async def test_failed_ghe_cloud_validation_keeps_the_github_com_connection_and_token(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    await _store_github_app(connection_service, service_account)
    connection_service._validate_github_private_key = lambda value: None
    connection_service._validate_github_credentials.side_effect = ValueError(
        'Could not authenticate'
    )
    mint = AsyncMock(return_value=_minted('ghs-github-com'))
    revoked, client = _revocations()
    with (
        patch.object(
            ServiceAccountGitConnectionService, '_mint_github_app_token', mint
        ),
        client,
    ):
        await connection_service.get_provider_token(org_id, service_account_id)
        with pytest.raises(ValueError, match='Could not authenticate'):
            await connection_service.upsert(
                org_id, service_account_id, _github_body(TENANT)
            )
        _, token = await connection_service.get_provider_token(
            org_id, service_account_id
        )

    assert token.host is None
    assert token.token.get_secret_value() == 'ghs-github-com'
    assert mint.await_count == 1
    assert revoked == []


@pytest.mark.asyncio
async def test_same_app_and_installation_ids_on_two_hosts_never_share_a_token(
    connection_service, service_account
):
    mint = AsyncMock(side_effect=[_minted('ghs-github-com'), _minted('ghs-tenant')])
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        await _store_github_app(connection_service, service_account)
        _, github_com = await connection_service.get_provider_token(*service_account)
        org_id, service_account_id = service_account
        await connection_service.store.upsert(
            org_id,
            service_account_id,
            provider='github',
            host=TENANT,
            credentials={'app_id': 123, 'installation_id': 456, 'private_key': 'pem'},
        )
        _, tenant = await connection_service.get_provider_token(*service_account)

    assert github_com.token.get_secret_value() == 'ghs-github-com'
    assert tenant.token.get_secret_value() == 'ghs-tenant'
    assert tenant.host == TENANT
    assert [c.kwargs['host'] for c in mint.await_args_list] == [None, TENANT]


@pytest.mark.asyncio
async def test_installation_token_is_minted_by_the_tenant_api():
    seen: dict = {}

    class _Authorization:
        token = 'ghs-tenant'
        expires_at = datetime.now(UTC) + timedelta(hours=1)

    class _GithubIntegration:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def get_access_token(self, installation_id):
            seen['installation_id'] = installation_id
            return _Authorization()

    with patch.object(module, 'GithubIntegration', _GithubIntegration):
        minted = await ServiceAccountGitConnectionService._mint_github_app_token(
            123, 456, 'pem', host=TENANT
        )
        assert minted.token == 'ghs-tenant'
        assert seen['base_url'] == f'https://api.{TENANT}'
        assert seen['installation_id'] == 456

        seen.clear()
        await ServiceAccountGitConnectionService._mint_github_app_token(123, 456, 'pem')
        # github.com keeps PyGithub's default API URL.
        assert 'base_url' not in seen


@pytest.mark.asyncio
async def test_disconnecting_a_tenant_revokes_its_token_at_the_tenant(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    await connection_service.store.upsert(
        org_id,
        service_account_id,
        provider='github',
        host=TENANT,
        credentials={'app_id': 123, 'installation_id': 456, 'private_key': 'pem'},
    )
    revoked, client = _revocations()
    with (
        patch.object(
            ServiceAccountGitConnectionService,
            '_mint_github_app_token',
            AsyncMock(return_value=_minted('ghs-tenant')),
        ),
        client,
    ):
        await connection_service.get_provider_token(org_id, service_account_id)
        assert await connection_service.delete(org_id, service_account_id) is True

    assert [(r.method, str(r.url)) for r in revoked] == [
        ('DELETE', f'https://api.{TENANT}/installation/token')
    ]
    assert revoked[0].headers['Authorization'] == 'Bearer ghs-tenant'
    assert module._installation_tokens == {}


@pytest.mark.asyncio
async def test_moving_a_connection_to_a_tenant_revokes_the_old_token_at_github_com(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    await _store_github_app(connection_service, service_account)
    connection_service._validate_github_private_key = lambda value: None
    revoked, client = _revocations()
    with (
        patch.object(
            ServiceAccountGitConnectionService,
            '_mint_github_app_token',
            AsyncMock(return_value=_minted('ghs-github-com')),
        ),
        client,
    ):
        await connection_service.get_provider_token(org_id, service_account_id)
        await connection_service.upsert(
            org_id, service_account_id, _github_body(TENANT)
        )

    assert [(r.method, str(r.url)) for r in revoked] == [
        ('DELETE', 'https://api.github.com/installation/token')
    ]
    assert revoked[0].headers['Authorization'] == 'Bearer ghs-github-com'


@pytest.mark.asyncio
async def test_resaving_the_same_connection_revokes_nothing(
    connection_service, service_account
):
    org_id, service_account_id = service_account
    connection_service._validate_github_private_key = lambda value: None
    await connection_service.upsert(org_id, service_account_id, _github_body(TENANT))
    revoked, client = _revocations()
    with (
        patch.object(
            ServiceAccountGitConnectionService,
            '_mint_github_app_token',
            AsyncMock(return_value=_minted('ghs-tenant')),
        ),
        client,
    ):
        await connection_service.get_provider_token(org_id, service_account_id)
        await connection_service.upsert(
            org_id, service_account_id, _github_body(TENANT)
        )

    assert revoked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'stored_host', ['attacker.example', 'github.example.com', 'api.octo.ghe.com']
)
async def test_a_stored_non_tenant_github_host_never_gets_a_token(
    connection_service, service_account, stored_host
):
    org_id, service_account_id = service_account
    await connection_service.store.upsert(
        org_id,
        service_account_id,
        provider='github',
        host=stored_host,
        credentials={'app_id': 123, 'installation_id': 456, 'private_key': 'pem'},
    )
    mint = AsyncMock(return_value=_minted('ghs-should-not-mint'))
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        with pytest.raises(
            ServiceAccountGitConnectionError,
            match='not a GitHub Enterprise Cloud tenant',
        ):
            await connection_service.get_provider_token(org_id, service_account_id)

    mint.assert_not_awaited()


def test_installation_key_is_scoped_to_the_organization_and_service_account():
    org_id, service_account_id = uuid.uuid4(), uuid.uuid4()
    app = (TENANT, 123, 456, 'pem')
    key = module._installation_key(org_id, service_account_id, *app)

    assert key == module._InstallationKey(
        org_id=org_id,
        service_account_id=service_account_id,
        host=TENANT,
        app_id=123,
        installation_id=456,
        key_fingerprint=module._private_key_fingerprint('pem'),
    )
    assert key != module._installation_key(uuid.uuid4(), service_account_id, *app)
    assert key != module._installation_key(org_id, uuid.uuid4(), *app)
    github_com = module._installation_key(
        org_id, service_account_id, None, 123, 456, 'pem'
    )
    assert github_com.host == 'github.com'


@pytest.fixture(params=['same organization', 'another organization'])
async def two_accounts_on_one_installation(
    request, connection_service, service_account, create_org, create_org_member
):
    """Two service accounts storing the same GitHub App installation and key."""
    org_id, _ = service_account
    if request.param == 'another organization':
        org_id = create_org().id
    other_account = (org_id, create_org_member(org_id).user_id)
    await _store_github_app(connection_service, service_account)
    await _store_github_app(connection_service, other_account)
    return service_account, other_account


@pytest.mark.asyncio
async def test_accounts_sharing_an_installation_each_get_their_own_token(
    connection_service, two_accounts_on_one_installation
):
    first, second = two_accounts_on_one_installation
    mint = AsyncMock(side_effect=[_minted('ghs-first'), _minted('ghs-second')])
    with patch.object(
        ServiceAccountGitConnectionService, '_mint_github_app_token', mint
    ):
        tokens = [
            (await connection_service.get_provider_token(*account))[1]
            for account in (first, second, first, second)
        ]

    assert [t.token.get_secret_value() for t in tokens] == [
        'ghs-first',
        'ghs-second',
        'ghs-first',
        'ghs-second',
    ]
    assert mint.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['replace', 'delete'])
async def test_changing_one_account_never_revokes_a_token_another_account_uses(
    connection_service, two_accounts_on_one_installation, action
):
    first, second = two_accounts_on_one_installation
    # Real credential validation, so saving mints and caches as it does live.
    service = ServiceAccountGitConnectionService()
    service._validate_github_private_key = lambda value: None
    mint = AsyncMock(
        side_effect=[
            _minted('ghs-first'),
            _minted('ghs-second'),
            _minted('ghs-first-replaced'),
        ]
    )
    revoked, client = _revocations()
    with (
        patch.object(
            ServiceAccountGitConnectionService, '_mint_github_app_token', mint
        ),
        client,
    ):
        await service.get_provider_token(*first)
        await service.get_provider_token(*second)
        if action == 'replace':
            await service.upsert(*first, _github_body(private_key='new-pem'))
            _, replaced = await service.get_provider_token(*first)
            assert replaced.token.get_secret_value() == 'ghs-first-replaced'
        else:
            assert await service.delete(*first) is True
        _, untouched = await service.get_provider_token(*second)

    assert [r.headers['Authorization'] for r in revoked] == ['Bearer ghs-first']
    assert untouched.token.get_secret_value() == 'ghs-second'
    # The other account's token came from the cache, not a new mint.
    assert mint.await_count == (3 if action == 'replace' else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('host', 'api'),
    [('github.com', 'https://api.github.com'), (TENANT, f'https://api.{TENANT}')],
)
async def test_failed_revocation_logs_the_github_host_but_never_the_token(host, api):
    key = module._installation_key(
        uuid.uuid4(),
        uuid.uuid4(),
        None if host == 'github.com' else host,
        123,
        456,
        'pem',
    )
    module._installation_tokens[key] = _minted('ghs-secret-token')
    requests: list[str] = []

    def github(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(500)

    real_client = httpx.AsyncClient
    with (
        patch.object(
            module.httpx,
            'AsyncClient',
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(github), **kwargs
            ),
        ),
        patch.object(module, 'logger') as logger,
    ):
        await module._revoke_installation_token(key)

    assert requests == [f'{api}/installation/token']
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args == (
        'service_account_github_app_token_revoke_failed',
    )
    assert logger.warning.call_args.kwargs['extra'] == {
        'app_id': 123,
        'github_host': host,
        'status_code': 500,
    }
    assert 'ghs-secret-token' not in repr(logger.warning.call_args)
