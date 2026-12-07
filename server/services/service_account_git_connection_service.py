import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from github import Auth, GithubException, GithubIntegration
from pydantic import SecretStr

from openhands.app_server.integrations.bitbucket_data_center.bitbucket_dc_service import (
    BitbucketDCServiceImpl,
)
from openhands.app_server.integrations.provider import ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.utils.logger import openhands_logger as logger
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

_ADMIN_FIX = 'An organization admin can fix this under Settings > Service Accounts.'
_CONTEXT_PATH_SEGMENT = re.compile(r'[A-Za-z0-9_~-][A-Za-z0-9._~-]*')
_PROVIDER_LABELS = {
    ProviderType.GITHUB: 'GitHub',
    ProviderType.BITBUCKET_DATA_CENTER: 'Bitbucket Data Center',
}

# GitHub installation tokens live one hour. Reuse one while at least this much
# of it remains, so every consumer still gets a token good for that long.
_INSTALLATION_TOKEN_MIN_REMAINING = timedelta(minutes=30)
_GITHUB_API_URL = 'https://api.github.com'
_MAX_CACHED_INSTALLATION_TOKENS = 1024


@dataclass(frozen=True)
class _InstallationToken:
    token: str
    expires_at: datetime


# Keyed by app, installation and a hash of the private key, so a rotated key
# never reuses a token minted with the old one.
_InstallationKey = tuple[int, int, str]
_installation_tokens: dict[_InstallationKey, _InstallationToken] = {}
_installation_locks: dict[_InstallationKey, asyncio.Lock] = {}


def _private_key_fingerprint(private_key: str) -> str:
    return hashlib.sha256(private_key.encode()).hexdigest()


def _reusable_installation_token(key: _InstallationKey) -> str | None:
    cached = _installation_tokens.get(key)
    if cached is None:
        return None
    if cached.expires_at - datetime.now(UTC) < _INSTALLATION_TOKEN_MIN_REMAINING:
        return None
    return cached.token


def _remember_installation_token(
    key: _InstallationKey, token: _InstallationToken
) -> None:
    now = datetime.now(UTC)
    for stale in [
        k
        for k, cached in _installation_tokens.items()
        if cached.expires_at - now < _INSTALLATION_TOKEN_MIN_REMAINING
    ]:
        del _installation_tokens[stale]
    while len(_installation_tokens) >= _MAX_CACHED_INSTALLATION_TOKENS:
        del _installation_tokens[next(iter(_installation_tokens))]
    _installation_tokens[key] = token
    for idle in [
        k
        for k, lock in _installation_locks.items()
        if k not in _installation_tokens and not lock.locked()
    ]:
        del _installation_locks[idle]


async def _revoke_installation_token(key: _InstallationKey) -> None:
    """Revoke the token this process handed out for ``key``, best effort.

    Running sandboxes resolve ``GITHUB_TOKEN`` and the credential helper
    through the app server, so they mostly hold this one token. Tokens other
    replicas cached stay valid until GitHub expires them (at most an hour).
    """
    cached = _installation_tokens.pop(key, None)
    if cached is None:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.delete(
                f'{_GITHUB_API_URL}/installation/token',
                headers={
                    'Accept': 'application/vnd.github+json',
                    'Authorization': f'Bearer {cached.token}',
                },
            )
        if response.status_code not in (204, 401):
            logger.warning(
                'service_account_github_app_token_revoke_failed',
                extra={'app_id': key[0], 'status_code': response.status_code},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            'service_account_github_app_token_revoke_failed',
            extra={'app_id': key[0], 'error_type': type(exc).__name__},
        )


class ServiceAccountGitConnectionError(Exception):
    """A stored connection that cannot produce a token right now."""


def _github_app_failure_reason(exc: Exception) -> str:
    status = exc.status if isinstance(exc, GithubException) else None
    if status == 401:
        return 'GitHub rejected the App ID or private key'
    if status == 403:
        return 'GitHub refused the installation, which may be suspended'
    if status == 404:
        return (
            'GitHub found no such installation of the app; it may have been '
            'uninstalled, or the installation ID is wrong'
        )
    if status is not None:
        return f'GitHub returned HTTP {status}'
    return 'GitHub could not be reached'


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
        connection = await self.store.get(org_id, service_account_id)
        deleted = await self.store.delete(org_id, service_account_id)
        if deleted and connection is not None and connection.provider == 'github':
            credentials = connection.credentials
            await _revoke_installation_token(
                (
                    int(credentials['app_id']),
                    int(credentials['installation_id']),
                    _private_key_fingerprint(str(credentials['private_key'])),
                )
            )
        return deleted

    async def get_provider_token(
        self, org_id: UUID, service_account_id: UUID
    ) -> tuple[ProviderType, ProviderToken] | None:
        connection = await self.store.get(org_id, service_account_id)
        if connection is None:
            return None
        provider = ProviderType(connection.provider)
        if provider == ProviderType.GITHUB:
            credentials = connection.credentials
            try:
                token = await self._github_installation_token(
                    int(credentials['app_id']),
                    int(credentials['installation_id']),
                    str(credentials['private_key']),
                )
            except ServiceAccountGitConnectionError as exc:
                raise ServiceAccountGitConnectionError(
                    "The service account's GitHub App connection could not get an "
                    f'installation token: {exc}. {_ADMIN_FIX}'
                ) from exc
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
            managed=True,
        )

    async def _validate_github_credentials(
        self, app_id: int, installation_id: int, private_key: str
    ) -> None:
        try:
            await self._github_installation_token(
                app_id, installation_id, private_key, fresh=True
            )
        except ServiceAccountGitConnectionError as exc:
            raise ValueError(
                f'Could not authenticate the GitHub App installation: {exc}. '
                'Verify the App ID, installation ID, and private key.'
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
        """``host[:port][/context-path]``, the form ``base_domain`` and
        ``get_git_host`` take. Bitbucket Data Center is only reached over
        HTTPS, so the token never travels in clear text."""
        candidate = value.strip()
        parsed = urlsplit(candidate if '://' in candidate else f'https://{candidate}')
        if parsed.scheme != 'https':
            raise ValueError('Bitbucket Data Center host must use HTTPS')
        if parsed.username is not None or parsed.password is not None:
            raise ValueError('Bitbucket Data Center host must not include credentials')
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError('Bitbucket Data Center host has an invalid port') from exc
        if not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError('Bitbucket Data Center host must be a valid HTTPS host')
        segments = [segment for segment in parsed.path.split('/') if segment]
        if any(not _CONTEXT_PATH_SEGMENT.fullmatch(s) for s in segments):
            raise ValueError(
                'Bitbucket Data Center host may only add a plain context path, '
                'such as /bitbucket'
            )
        return '/'.join([parsed.netloc.lower(), *segments])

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

    async def _github_installation_token(
        self,
        app_id: int,
        installation_id: int,
        private_key: str,
        *,
        fresh: bool = False,
    ) -> str:
        """An installation token, reused across requests until it nears expiry.

        ``fresh`` always asks GitHub, so saving a connection proves the
        credentials work now rather than when a cached token was minted.
        """
        key = (app_id, installation_id, _private_key_fingerprint(private_key))
        if not fresh and (token := _reusable_installation_token(key)):
            return token
        lock = _installation_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not fresh and (token := _reusable_installation_token(key)):
                return token
            minted = await self._mint_github_app_token(
                app_id, installation_id, private_key
            )
            _remember_installation_token(key, minted)
            return minted.token

    @staticmethod
    async def _mint_github_app_token(
        app_id: int, installation_id: int, private_key: str
    ) -> _InstallationToken:
        def mint() -> _InstallationToken:
            integration = GithubIntegration(auth=Auth.AppAuth(app_id, private_key))
            authorization = integration.get_access_token(installation_id)
            expires_at = authorization.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            return _InstallationToken(authorization.token, expires_at)

        try:
            return await asyncio.to_thread(mint)
        except Exception as exc:
            reason = _github_app_failure_reason(exc)
            # Only the status: the private key and the JWT signed with it
            # must never reach a log.
            logger.warning(
                'service_account_github_app_token_failed',
                extra={
                    'app_id': app_id,
                    'installation_id': installation_id,
                    'reason': reason,
                    'error_type': type(exc).__name__,
                },
            )
            raise ServiceAccountGitConnectionError(reason) from exc

    @staticmethod
    def access_error(
        repository: str,
        requested: ProviderType | None,
        connected: ProviderType | None,
    ) -> str:
        """Why a service account cannot reach ``repository``, and who fixes it."""
        if requested is not None and requested != connected:
            label = _PROVIDER_LABELS.get(requested, requested.value)
            return f'This service account has no {label} Git connection. {_ADMIN_FIX}'
        if connected is None:
            return f'This service account has no Git connection. {_ADMIN_FIX}'
        if connected == ProviderType.GITHUB:
            check = 'that the GitHub App installation includes the repository'
        else:
            check = 'that the access token is still valid and can read the repository'
        return (
            f"This service account's {_PROVIDER_LABELS[connected]} connection cannot "
            f'access {repository}. Check the repository name and {check}. '
            f'{_ADMIN_FIX}'
        )
