"""Mint a GitHub App installation token for exactly one repository."""

import logging
import re
from datetime import UTC, datetime
from uuid import UUID

import httpx
from github import Auth
from pydantic import SecretStr

from storage.service_account_git_connection import ServiceAccountGitConnection
from storage.service_account_git_connection_store import (
    ServiceAccountGitConnectionStore,
)

_logger = logging.getLogger(__name__)

_REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}')


class GitHubBrokerRefusal(Exception):
    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


def valid_github_repository(path: str) -> bool:
    return (
        _REPOSITORY.fullmatch(path) is not None
        and not path.lower().endswith('.git')
        and path.split('/', 1)[1] not in ('.', '..')
    )


def _contents_permission(access: str) -> str:
    if access == 'read':
        return 'read'
    if access == 'read_write':
        return 'write'
    raise GitHubBrokerRefusal('access')


async def load_github_connection(
    org_id: UUID, service_account_id: UUID, *, app_id: int, installation_id: int
) -> ServiceAccountGitConnection:
    connection = await ServiceAccountGitConnectionStore().get(
        org_id, service_account_id
    )
    if (
        connection is None
        or connection.provider != 'github'
        or connection.host not in (None, 'github.com')
        or connection.credentials.get('app_id') != app_id
        or connection.credentials.get('installation_id') != installation_id
        or not isinstance(connection.credentials.get('private_key'), str)
        or not connection.credentials['private_key']
    ):
        raise GitHubBrokerRefusal('connection_changed')
    return connection


async def mint_repository_token(
    client: httpx.AsyncClient,
    *,
    app_id: int,
    installation_id: int,
    private_key: str,
    repository_id: int,
    repository: str,
    access: str,
) -> SecretStr:
    permission = _contents_permission(access)
    if not valid_github_repository(repository):
        raise GitHubBrokerRefusal('repository')
    try:
        app_jwt = Auth.AppAuth(app_id, private_key).create_jwt()
    except Exception:
        raise GitHubBrokerRefusal('app_key_unusable') from None
    try:
        response = await client.post(
            f'https://api.github.com/app/installations/{installation_id}/access_tokens',
            headers={
                'Authorization': f'Bearer {app_jwt}',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28',
            },
            json={
                'repository_ids': [repository_id],
                'permissions': {'contents': permission},
            },
            follow_redirects=False,
        )
    except httpx.HTTPError:
        raise GitHubBrokerRefusal('mint_unavailable', transient=True) from None
    if response.status_code != 201:
        raise GitHubBrokerRefusal(
            f'mint_status_{response.status_code}',
            transient=response.status_code >= 500 or response.status_code == 429,
        )
    try:
        grant = response.json()
    except ValueError:
        raise GitHubBrokerRefusal('mint_malformed') from None
    token = grant.get('token') if isinstance(grant, dict) else None
    if not isinstance(token, str) or not token:
        raise GitHubBrokerRefusal('mint_malformed')
    issued = SecretStr(token)
    try:
        _validate_grant(grant, permission, repository_id, repository)
    except GitHubBrokerRefusal:
        await _revoke_after_refusal(client, issued)
        raise
    return issued


def _validate_grant(
    grant: dict, permission: str, repository_id: int, repository: str
) -> None:
    try:
        expires_at = datetime.fromisoformat(grant['expires_at'])
        granted = grant['permissions']
        repositories = grant['repositories']
    except (KeyError, TypeError, ValueError):
        raise GitHubBrokerRefusal('mint_malformed') from None
    if expires_at.tzinfo is None or expires_at <= datetime.now(UTC):
        raise GitHubBrokerRefusal('mint_malformed')
    if not isinstance(granted, dict) or granted not in (
        {'contents': permission},
        {'contents': permission, 'metadata': 'read'},
    ):
        raise GitHubBrokerRefusal('permissions_widened')
    if (
        grant.get('repository_selection') != 'selected'
        or not isinstance(repositories, list)
        or len(repositories) != 1
        or not isinstance(repositories[0], dict)
        or type(repositories[0].get('id')) is not int
        or repositories[0]['id'] != repository_id
        or repositories[0].get('full_name') != repository
    ):
        raise GitHubBrokerRefusal('repository_scope')


async def _revoke_after_refusal(client: httpx.AsyncClient, token: SecretStr) -> None:
    # The refusal stands whatever revocation does; GitHub expires it within an hour.
    try:
        await revoke_probe_token(client, token)
    except Exception:
        _logger.warning('github_broker:refused_grant_revocation_failed')


async def revoke_probe_token(client: httpx.AsyncClient, token: SecretStr) -> None:
    """Release a token used only to verify the repository before launch."""
    try:
        response = await client.delete(
            'https://api.github.com/installation/token',
            headers={
                'Authorization': f'Bearer {token.get_secret_value()}',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28',
            },
            follow_redirects=False,
        )
    except httpx.HTTPError:
        _logger.warning('github_broker:probe_revocation_unavailable')
        return
    if response.status_code != 204:
        _logger.warning(
            'github_broker:probe_revocation_refused',
            extra={'status_code': response.status_code},
        )
