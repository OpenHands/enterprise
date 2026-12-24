import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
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
from openhands.app_server.integrations.github.ghe_cloud import (
    ghe_cloud_api_urls,
    is_ghe_cloud_host,
    normalize_ghe_cloud_host,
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
_GITHUB_COM_HOST = 'github.com'
_GITHUB_API_URL = 'https://api.github.com'
_MAX_CACHED_INSTALLATION_TOKENS = 1024


class ServiceAccountGitConnectionError(Exception):
    """A stored connection that cannot produce a token right now."""


@dataclass(frozen=True)
class _InstallationToken:
    token: str
    expires_at: datetime


class _InstallationKey(NamedTuple):
    """What an installation token is cached under.

    The OpenHands organization and service account come first: accounts that
    use the same app installation and private key each get their own token, so
    replacing or deleting one connection never revokes a token another uses.

    Then the GitHub host, app, installation and a hash of the private key, so
    a rotated key never reuses a token minted with the old one, and a token
    minted by one GitHub (github.com or a ghe.com tenant) is never handed out
    for an app or installation with the same IDs on another: IDs are only
    unique per host.
    """

    org_id: UUID
    service_account_id: UUID
    host: str
    app_id: int
    installation_id: int
    key_fingerprint: str


_installation_tokens: dict[_InstallationKey, _InstallationToken] = {}
_installation_locks: dict[_InstallationKey, asyncio.Lock] = {}


def _private_key_fingerprint(private_key: str) -> str:
    return hashlib.sha256(private_key.encode()).hexdigest()


def _github_api_url(host: str | None) -> str:
    """The REST API base of a connection's GitHub: github.com for ``None``."""
    if host is None:
        return _GITHUB_API_URL
    return ghe_cloud_api_urls(host)[0]


def _installation_key(
    org_id: UUID,
    service_account_id: UUID,
    host: str | None,
    app_id: int,
    installation_id: int,
    private_key: str,
) -> _InstallationKey:
    return _InstallationKey(
        org_id=org_id,
        service_account_id=service_account_id,
        host=host or _GITHUB_COM_HOST,
        app_id=app_id,
        installation_id=installation_id,
        key_fingerprint=_private_key_fingerprint(private_key),
    )


def _stored_github_host(connection: ServiceAccountGitConnection) -> str | None:
    """A stored GitHub connection's host, refusing one that is not a tenant.

    Rows written before GitHub Enterprise Cloud support have no host and mean
    github.com. Anything other than ``None`` or ``TENANT.ghe.com`` was never
    written by this service, so no token is minted or sent for it.
    """
    host = connection.host
    if host is None or is_ghe_cloud_host(host):
        return host
    raise ServiceAccountGitConnectionError(
        'the stored GitHub host is not a GitHub Enterprise Cloud tenant'
    )


def _github_connection_key(
    connection: ServiceAccountGitConnection,
) -> _InstallationKey | None:
    """The cache key of a stored GitHub App connection, if it has a usable one."""
    if connection.provider != ProviderType.GITHUB.value:
        return None
    try:
        host = _stored_github_host(connection)
    except ServiceAccountGitConnectionError:
        return None
    credentials = connection.credentials
    return _installation_key(
        connection.org_id,
        connection.service_account_id,
        host,
        int(credentials['app_id']),
        int(credentials['installation_id']),
        str(credentials['private_key']),
    )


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
    # The token goes back only to the GitHub that minted it.
    api_url = _github_api_url(None if key.host == _GITHUB_COM_HOST else key.host)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.delete(
                f'{api_url}/installation/token',
                headers={
                    'Accept': 'application/vnd.github+json',
                    'Authorization': f'Bearer {cached.token}',
                },
            )
        if response.status_code not in (204, 401):
            logger.warning(
                'service_account_github_app_token_revoke_failed',
                extra={
                    'app_id': key.app_id,
                    'github_host': key.host,
                    'status_code': response.status_code,
                },
            )
    except httpx.HTTPError as exc:
        logger.warning(
            'service_account_github_app_token_revoke_failed',
            extra={
                'app_id': key.app_id,
                'github_host': key.host,
                'error_type': type(exc).__name__,
            },
        )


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
            host = self._normalize_github_host(body.host)
            private_key = body.private_key.get_secret_value()
            self._validate_github_private_key(private_key)
            await self._validate_github_credentials(
                org_id,
                service_account_id,
                body.app_id,
                body.installation_id,
                private_key,
                host=host,
            )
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

        # Validation passed, so the previous connection is replaced only now;
        # a failed save above leaves it and its cached token untouched.
        previous = await self.store.get(org_id, service_account_id)
        connection = await self.store.upsert(
            org_id,
            service_account_id,
            provider=body.provider,
            host=host,
            credentials=credentials,
        )
        # A token minted for the replaced GitHub App connection (another
        # host, app, installation or key) must not outlive it here.
        previous_key = _github_connection_key(previous) if previous else None
        if previous_key is not None and previous_key != _github_connection_key(
            connection
        ):
            await _revoke_installation_token(previous_key)
        return self._response(connection)

    async def delete(self, org_id: UUID, service_account_id: UUID) -> bool:
        connection = await self.store.get(org_id, service_account_id)
        deleted = await self.store.delete(org_id, service_account_id)
        key = _github_connection_key(connection) if connection else None
        if deleted and key is not None:
            await _revoke_installation_token(key)
        return deleted

    async def get_provider_token(
        self, org_id: UUID, service_account_id: UUID
    ) -> tuple[ProviderType, ProviderToken] | None:
        connection = await self.store.get(org_id, service_account_id)
        if connection is None:
            return None
        provider = ProviderType(connection.provider)
        installation_id: int | None = None
        if provider == ProviderType.GITHUB:
            credentials = connection.credentials
            installation_id = int(credentials['installation_id'])
            try:
                token = await self._github_installation_token(
                    org_id,
                    service_account_id,
                    int(credentials['app_id']),
                    installation_id,
                    str(credentials['private_key']),
                    host=_stored_github_host(connection),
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
            github_installation_id=installation_id,
        )

    async def _validate_github_credentials(
        self,
        org_id: UUID,
        service_account_id: UUID,
        app_id: int,
        installation_id: int,
        private_key: str,
        *,
        host: str | None = None,
    ) -> None:
        try:
            await self._github_installation_token(
                org_id,
                service_account_id,
                app_id,
                installation_id,
                private_key,
                host=host,
                fresh=True,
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
    def _normalize_github_host(value: str | None) -> str | None:
        """``None`` for github.com, else the ``TENANT.ghe.com`` it names.

        Only GitHub Enterprise Cloud data residency tenants are accepted: the
        connection's token is minted by, sent to and used against that host
        alone. GitHub Enterprise Server is not supported for service accounts.
        """
        if value is None or not value.strip():
            return None
        candidate = value.strip().lower().rstrip('/')
        if candidate in (_GITHUB_COM_HOST, f'https://{_GITHUB_COM_HOST}'):
            return None
        return normalize_ghe_cloud_host(value)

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
        org_id: UUID,
        service_account_id: UUID,
        app_id: int,
        installation_id: int,
        private_key: str,
        *,
        host: str | None = None,
        fresh: bool = False,
    ) -> str:
        """The service account's own installation token, reused across requests
        until it nears expiry.

        ``host`` is the connection's ghe.com tenant, ``None`` for github.com.
        ``fresh`` always asks GitHub, so saving a connection proves the
        credentials work now rather than when a cached token was minted.
        """
        key = _installation_key(
            org_id, service_account_id, host, app_id, installation_id, private_key
        )
        if not fresh and (token := _reusable_installation_token(key)):
            return token
        lock = _installation_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not fresh and (token := _reusable_installation_token(key)):
                return token
            minted = await self._mint_github_app_token(
                app_id, installation_id, private_key, host=host
            )
            _remember_installation_token(key, minted)
            return minted.token

    @staticmethod
    async def _mint_github_app_token(
        app_id: int,
        installation_id: int,
        private_key: str,
        *,
        host: str | None = None,
    ) -> _InstallationToken:
        def mint() -> _InstallationToken:
            auth = Auth.AppAuth(app_id, private_key)
            # github.com keeps PyGithub's default; a tenant's app JWT goes to
            # that tenant's API only.
            integration = (
                GithubIntegration(auth=auth)
                if host is None
                else GithubIntegration(auth=auth, base_url=_github_api_url(host))
            )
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
                    'github_host': host or _GITHUB_COM_HOST,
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
