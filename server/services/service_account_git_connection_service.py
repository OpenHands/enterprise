import asyncio
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from github import Auth, GithubIntegration
from pydantic import SecretStr

from openhands.app_server.integrations.bitbucket_data_center.bitbucket_dc_service import (
    BitbucketDCServiceImpl,
)
from openhands.app_server.integrations.provider import ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from server.routes.org_models import (
    BitbucketDataCenterServiceAccountGitConnection,
    GitHubAppServiceAccountGitConnection,
    ServiceAccountGitConnectionResponse,
    ServiceAccountGitConnectionUpsert,
)
from storage.service_account_git_connection import ServiceAccountGitConnection
from storage.service_account_git_connection_store import (
    ServiceAccountGitConnectionStore,
)


class ServiceAccountGitConnectionService:
    def __init__(self, store: ServiceAccountGitConnectionStore | None = None) -> None:
        self.store = store or ServiceAccountGitConnectionStore()

    @staticmethod
    def _response(
        connection: ServiceAccountGitConnection,
    ) -> ServiceAccountGitConnectionResponse:
        credentials = connection.credentials
        return ServiceAccountGitConnectionResponse(
            provider=ProviderType(connection.provider),
            host=connection.host,
            github_app_id=credentials.get('app_id'),
            github_installation_id=credentials.get('installation_id'),
        )

    async def get(
        self, org_id: UUID, service_account_id: UUID
    ) -> ServiceAccountGitConnectionResponse | None:
        connection = await self.store.get(org_id, service_account_id)
        return self._response(connection) if connection else None

    async def upsert(
        self,
        org_id: UUID,
        service_account_id: UUID,
        body: ServiceAccountGitConnectionUpsert,
    ) -> ServiceAccountGitConnectionResponse:
        if isinstance(body, GitHubAppServiceAccountGitConnection):
            private_key = body.private_key.get_secret_value()
            self._validate_github_private_key(private_key)
            await self._validate_github_credentials(
                body.app_id, body.installation_id, private_key
            )
            host = None
            credentials = {
                'app_id': body.app_id,
                'installation_id': body.installation_id,
                'private_key': private_key,
            }
        elif isinstance(body, BitbucketDataCenterServiceAccountGitConnection):
            host = self._normalize_host(body.host)
            token = body.token.get_secret_value()
            if not token:
                raise ValueError('Bitbucket Data Center token is required')
            await self._validate_bitbucket_credentials(host, token)
            credentials = {'token': token}
        else:
            raise ValueError('Unsupported service account Git provider')

        connection = await self.store.upsert(
            org_id,
            service_account_id,
            provider=body.provider,
            host=host,
            credentials=credentials,
        )
        return self._response(connection)

    async def delete(self, org_id: UUID, service_account_id: UUID) -> bool:
        return await self.store.delete(org_id, service_account_id)

    async def get_provider_token(
        self, org_id: UUID, service_account_id: UUID
    ) -> tuple[ProviderType, ProviderToken] | None:
        connection = await self.store.get(org_id, service_account_id)
        if connection is None:
            return None
        provider = ProviderType(connection.provider)
        if provider == ProviderType.GITHUB:
            credentials = connection.credentials
            token = await self._mint_github_app_token(
                int(credentials['app_id']),
                int(credentials['installation_id']),
                str(credentials['private_key']),
            )
        elif provider == ProviderType.BITBUCKET_DATA_CENTER:
            token = str(connection.credentials['token'])
        else:
            raise ValueError(
                f'Unsupported service account Git provider: {provider.value}'
            )
        return provider, ProviderToken(
            token=SecretStr(token),
            user_id=None,
            host=connection.host,
            allow_token_in_url=False,
        )

    async def _validate_github_credentials(
        self, app_id: int, installation_id: int, private_key: str
    ) -> None:
        try:
            await self._mint_github_app_token(app_id, installation_id, private_key)
        except Exception as exc:
            raise ValueError(
                'Could not authenticate the GitHub App installation. Verify the '
                'App ID, installation ID, and private key.'
            ) from exc

    @staticmethod
    async def _validate_bitbucket_credentials(host: str, token: str) -> None:
        try:
            service = BitbucketDCServiceImpl(token=SecretStr(token), base_domain=host)
            await service.verify_access()
        except Exception as exc:
            raise ValueError(
                'Could not authenticate to Bitbucket Data Center. Verify the host '
                'and token permissions.'
            ) from exc

    @staticmethod
    def _normalize_host(value: str) -> str:
        candidate = value.strip()
        parsed = urlsplit(candidate if '://' in candidate else f'https://{candidate}')
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError('Bitbucket Data Center host must be a valid HTTP(S) host')
        if parsed.username is not None or parsed.password is not None:
            raise ValueError('Bitbucket Data Center host must not include credentials')
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValueError('Bitbucket Data Center host must not include a path')
        return parsed.netloc

    @staticmethod
    def _validate_github_private_key(value: str) -> None:
        try:
            key = serialization.load_pem_private_key(value.encode(), password=None)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                'GitHub App private key must be a valid PEM private key'
            ) from exc
        if not isinstance(key, RSAPrivateKey):
            raise ValueError('GitHub App private key must be an RSA private key')

    @staticmethod
    async def _mint_github_app_token(
        app_id: int, installation_id: int, private_key: str
    ) -> str:
        def mint() -> str:
            integration = GithubIntegration(auth=Auth.AppAuth(app_id, private_key))
            return integration.get_access_token(installation_id).token

        try:
            return await asyncio.to_thread(mint)
        except Exception as exc:
            raise RuntimeError(
                'Could not mint a GitHub App installation token. Verify the app ID, '
                'installation ID, private key, and installation access.'
            ) from exc
