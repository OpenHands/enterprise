"""Brokered GitHub.com access for a fresh interactive conversation (beta).

A member who explicitly linked the deployment's GitHub App may start a new
interactive conversation whose sandbox reaches exactly one private GitHub.com
repository through the relay and holds no GitHub credential. The relay
forwards with the member's current GitHub App user access token, read and
refreshed server-side through ``OAuthTokenStore``; the token never reaches the
sandbox, and there is no fallback to an installation token or a saved PAT.

The App is named by configuration, never by the request: the
``auth_providers`` row whose OAuth client is the App's
(``GITHUB_INTERACTIVE_BROKER_PROVIDER_ID``) and the App's numeric id
(``GITHUB_INTERACTIVE_BROKER_APP_ID``). The member's explicit link is their
``auth_provider_users`` row for that provider, whose ``external_subject_id``
is their numeric GitHub user id.

The grant is a relay lease with ``provider='github_user'``, kept apart from an
automation's installation grant (``provider='github'``). It binds the member,
the org, the linked provider row (``git_provider_id``), the link itself (its
``created_at``, in ``github_connection_version``), the App and the
installation the access was confirmed through, and the repository's immutable
id and full name. At launch and again before every forward the server checks,
against ``api.github.com`` only:

1. the token was issued to this App's OAuth client for the linked GitHub user
   (``POST /applications/{client_id}/token``, the App's client credentials);
2. the repository, looked up by id once bound, is the same private repository
   and the member may pull it, or push it for a write;
3. the App's installation on the repository's owner is active and grants
   ``contents`` read, or write for a write.

Git traffic then goes to ``https://github.com`` only. Default off:
``GITHUB_INTERACTIVE_BROKER_ENABLED`` and an explicit
``GITHUB_INTERACTIVE_BROKER_ORG_IDS`` allowlist. A new interactive start
only: no resume, no sandbox reuse, no additional repositories.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import UUID

import httpx

from openhands.app_server.app_conversation.app_conversation_models import (
    ConversationTrigger,
)
from openhands.app_server.integrations.service_types import ProviderType
from server.gitlab_relay.config import (
    gitlab_relay_base_url,
    relay_direct_listener_declared,
)
from server.gitlab_relay.launch import (
    BrokeredScope,
    GitLabBrokerError,
    valid_project_path,
)
from server.gitlab_relay.runtime_identity import runtime_declares_pod_identity
from storage.gitlab_relay_lease import LEASE_ACCESS_READ, LEASE_ACCESS_READ_WRITE

if TYPE_CHECKING:
    from storage.auth_provider import AuthProvider

_logger = logging.getLogger(__name__)

# The relay lease ``provider`` of an interactive member's grant.
GITHUB_USER_PROVIDER = 'github_user'
GITHUB_HOST = 'github.com'
GITHUB_API_URL = 'https://api.github.com'

# Interactive starts only: the web app and a member's own API key.
_INTERACTIVE_TRIGGERS = frozenset(
    {ConversationTrigger.GUI, ConversationTrigger.REMOTE_API_KEY}
)
_API_HEADERS = {
    'accept': 'application/vnd.github+json',
    'x-github-api-version': '2022-11-28',
    'user-agent': 'openhands-github-broker',
}
# Small lookups that must not hold a git request open.
_API_TIMEOUT = httpx.Timeout(5.0)
_CHECK_DEADLINE_SECONDS = 15.0
_MAX_BODY_BYTES = 1024 * 1024
_INSTALLATIONS_PER_PAGE = 100
_MAX_INSTALLATION_PAGES = 5
_REPOSITORY = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}$')


def is_github_interactive_broker_enabled() -> bool:
    return os.getenv('GITHUB_INTERACTIVE_BROKER_ENABLED', 'false').strip().lower() in (
        'true',
        '1',
    )


def github_interactive_broker_allowed_for_org(org_id: UUID | None) -> bool:
    allowed = {
        item.strip()
        for item in os.getenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', '').split(',')
        if item.strip()
    }
    return org_id is not None and str(org_id) in allowed


def _positive_int_env(name: str) -> int | None:
    value = os.getenv(name, '').strip()
    if not (value.isascii() and value.isdigit()):
        return None
    number = int(value)
    return number if number > 0 else None


def github_interactive_app_id() -> int | None:
    return _positive_int_env('GITHUB_INTERACTIVE_BROKER_APP_ID')


def github_interactive_provider_id() -> int | None:
    return _positive_int_env('GITHUB_INTERACTIVE_BROKER_PROVIDER_ID')


def valid_github_repository(repository: str) -> bool:
    """``owner/name`` on GitHub.com that the relay path also accepts."""
    return bool(_REPOSITORY.match(repository)) and valid_project_path(repository)


class GitHubUserAccessRefusal(Exception):
    """The member's GitHub access cannot be confirmed. ``reason`` is logged."""

    def __init__(self, reason: str, *, transient: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


@dataclass(frozen=True)
class LinkedGitHubUser:
    provider: AuthProvider
    client_id: str
    client_secret: str
    github_user_id: int
    link_version: datetime


@dataclass(frozen=True)
class GitHubRepositoryAccess:
    repository_id: int
    full_name: str
    installation_id: int


@dataclass(frozen=True)
class GitHubUserScope(BrokeredScope):
    """A confirmed interactive choice: what a ``github_user`` lease binds."""

    github_app_id: int
    github_installation_id: int
    github_connection_version: datetime
    provider: str = GITHUB_USER_PROVIDER


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def load_linked_github_user(user_id: UUID, provider_id: int) -> LinkedGitHubUser:
    """The member's explicit link to the configured GitHub App provider."""
    from sqlalchemy.exc import MultipleResultsFound

    from server.auth.oauth_v2_refresh import get_github_host
    from storage.auth_provider_details import OAuthProviderDetails
    from storage.auth_provider_store import AuthProviderStore
    from storage.auth_provider_user_store import AuthProviderUserStore

    provider = await AuthProviderStore().get_by_id(provider_id)
    details = provider.details if provider is not None else None
    if (
        provider is None
        or not isinstance(details, OAuthProviderDetails)
        or details.provider_type != ProviderType.GITHUB
        or get_github_host(provider) != GITHUB_HOST
        or not details.client_id
        or details.client_secret is None
        or not details.client_secret.get_secret_value()
    ):
        raise GitHubUserAccessRefusal('provider_config')
    try:
        link = await AuthProviderUserStore().get_by_user(user_id, provider_id)
    except MultipleResultsFound:
        raise GitHubUserAccessRefusal('link_ambiguous') from None
    if link is None:
        raise GitHubUserAccessRefusal('not_linked')
    subject = link.external_subject_id
    if not (subject.isascii() and subject.isdigit()):
        raise GitHubUserAccessRefusal('link_malformed')
    return LinkedGitHubUser(
        provider=provider,
        client_id=details.client_id,
        client_secret=details.client_secret.get_secret_value(),
        github_user_id=int(subject),
        link_version=link.created_at,
    )


async def current_user_token(user_id: UUID, linked: LinkedGitHubUser) -> str:
    """The member's App user token, refreshed server-side when due."""
    from server.auth.oauth_v2_refresh import (
        RefreshTokenRejectedError,
        get_permitted_drift_seconds,
        make_refresh_callback,
    )
    from storage.oauth_token_store import OAuthTokenStore

    try:
        token = await OAuthTokenStore(
            user_id=user_id, oauth_provider_id=linked.provider.id
        ).get_valid_access_token(
            permitted_drift_seconds=get_permitted_drift_seconds(linked.provider),
            refresh=make_refresh_callback(linked.provider),
        )
    except RefreshTokenRejectedError:
        raise GitHubUserAccessRefusal('reconnect') from None
    except ValueError:
        raise GitHubUserAccessRefusal('token_refresh', transient=True) from None
    if not token:
        raise GitHubUserAccessRefusal('no_token')
    return token


async def _api_json(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    authorization: str,
    body: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """One ``api.github.com`` call. Redirects refused, body size capped."""
    request = client.build_request(
        method,
        f'{GITHUB_API_URL}{path}',
        headers={**_API_HEADERS, 'authorization': authorization},
        json=body,
        timeout=_API_TIMEOUT,
    )
    try:
        response = await client.send(request, stream=True)
    except httpx.HTTPError:
        raise GitHubUserAccessRefusal('github_unavailable', transient=True) from None
    try:
        status = response.status_code
        if response.is_redirect or 300 <= status < 400:
            raise GitHubUserAccessRefusal('github_redirect')
        rate_limited = status == 403 and (
            response.headers.get('x-ratelimit-remaining') == '0'
        )
        if status >= 500 or status == 429 or rate_limited:
            raise GitHubUserAccessRefusal('github_unavailable', transient=True)
        if status != 200:
            return status, None
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            raw.extend(chunk)
            if len(raw) > _MAX_BODY_BYTES:
                raise GitHubUserAccessRefusal('github_malformed')
    except httpx.HTTPError:
        raise GitHubUserAccessRefusal('github_unavailable', transient=True) from None
    finally:
        await response.aclose()
    try:
        return 200, json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise GitHubUserAccessRefusal('github_malformed') from None


async def _check_token(
    client: httpx.AsyncClient, linked: LinkedGitHubUser, token: str
) -> None:
    basic = base64.b64encode(
        f'{linked.client_id}:{linked.client_secret}'.encode()
    ).decode()
    status, body = await _api_json(
        client,
        'POST',
        f'/applications/{quote(linked.client_id, safe="")}/token',
        authorization=f'Basic {basic}',
        body={'access_token': token},
    )
    if status in (404, 422):
        raise GitHubUserAccessRefusal('token_revoked')
    if status != 200 or not isinstance(body, dict):
        raise GitHubUserAccessRefusal('token_check')
    app = body.get('app')
    user = body.get('user')
    if not isinstance(app, dict) or app.get('client_id') != linked.client_id:
        raise GitHubUserAccessRefusal('token_app')
    if not isinstance(user, dict) or _int(user.get('id')) != linked.github_user_id:
        raise GitHubUserAccessRefusal('token_user')


async def _installation_on_owner(
    client: httpx.AsyncClient, token: str, app_id: int, owner_id: int
) -> tuple[int, dict[str, Any]]:
    """The App's installation on ``owner_id`` that this member can use."""
    for page in range(1, _MAX_INSTALLATION_PAGES + 1):
        status, body = await _api_json(
            client,
            'GET',
            f'/user/installations?per_page={_INSTALLATIONS_PER_PAGE}&page={page}',
            authorization=f'Bearer {token}',
        )
        if status != 200 or not isinstance(body, dict):
            raise GitHubUserAccessRefusal('installation')
        items = body.get('installations')
        if not isinstance(items, list):
            raise GitHubUserAccessRefusal('github_malformed')
        for item in items:
            if not isinstance(item, dict):
                continue
            account = item.get('account')
            if (
                _int(item.get('app_id')) != app_id
                or not isinstance(account, dict)
                or _int(account.get('id')) != owner_id
            ):
                continue
            installation_id = _int(item.get('id'))
            permissions = item.get('permissions')
            if installation_id is None or not isinstance(permissions, dict):
                raise GitHubUserAccessRefusal('github_malformed')
            if item.get('suspended_at') is not None:
                raise GitHubUserAccessRefusal('installation_suspended')
            return installation_id, permissions
        if len(items) < _INSTALLATIONS_PER_PAGE:
            break
    raise GitHubUserAccessRefusal('installation')


async def _verify(
    client: httpx.AsyncClient,
    linked: LinkedGitHubUser,
    token: str,
    *,
    app_id: int,
    access: str,
    repository_id: int | None,
    repository: str | None,
) -> GitHubRepositoryAccess:
    writes = access == LEASE_ACCESS_READ_WRITE
    await _check_token(client, linked, token)
    if repository_id is not None:
        path = f'/repositories/{repository_id}'
    elif repository is not None and valid_github_repository(repository):
        path = f'/repos/{repository}'
    else:
        raise GitHubUserAccessRefusal('repository_access')
    status, repo = await _api_json(client, 'GET', path, authorization=f'Bearer {token}')
    if status != 200:
        raise GitHubUserAccessRefusal('repository_access')
    if not isinstance(repo, dict):
        raise GitHubUserAccessRefusal('github_malformed')
    found_id = _int(repo.get('id'))
    full_name = repo.get('full_name')
    owner = repo.get('owner')
    owner_id = _int(owner.get('id')) if isinstance(owner, dict) else None
    permissions = repo.get('permissions')
    if (
        found_id is None
        or owner_id is None
        or not isinstance(full_name, str)
        or not isinstance(permissions, dict)
    ):
        raise GitHubUserAccessRefusal('github_malformed')
    if repository_id is not None and found_id != repository_id:
        raise GitHubUserAccessRefusal('repository_changed')
    if repo.get('private') is not True:
        raise GitHubUserAccessRefusal('repository_not_private')
    if permissions.get('pull') is not True:
        raise GitHubUserAccessRefusal('repository_permission')
    if writes and permissions.get('push') is not True:
        raise GitHubUserAccessRefusal('read_only')
    installation_id, app_permissions = await _installation_on_owner(
        client, token, app_id, owner_id
    )
    contents = app_permissions.get('contents')
    if contents not in ('read', 'write'):
        raise GitHubUserAccessRefusal('installation_permission')
    if writes and contents != 'write':
        raise GitHubUserAccessRefusal('installation_read_only')
    return GitHubRepositoryAccess(
        repository_id=found_id, full_name=full_name, installation_id=installation_id
    )


async def verify_user_repository_access(
    client: httpx.AsyncClient,
    linked: LinkedGitHubUser,
    token: str,
    *,
    app_id: int,
    access: str,
    repository_id: int | None = None,
    repository: str | None = None,
) -> GitHubRepositoryAccess:
    """Confirm the token, the repository and the App's access for ``access``.

    Names the repository by immutable id once bound (``repository_id``), by
    ``owner/name`` only at launch. Any failure, timeout or odd answer refuses.
    """
    if access not in (LEASE_ACCESS_READ, LEASE_ACCESS_READ_WRITE):
        raise GitHubUserAccessRefusal('access')
    try:
        return await asyncio.wait_for(
            _verify(
                client,
                linked,
                token,
                app_id=app_id,
                access=access,
                repository_id=repository_id,
                repository=repository,
            ),
            _CHECK_DEADLINE_SECONDS,
        )
    except TimeoutError:
        raise GitHubUserAccessRefusal('github_unavailable', transient=True) from None


# --- launch -------------------------------------------------------------------


def _launch_client() -> httpx.AsyncClient:
    """Verified TLS, no redirects, a forward proxy from the environment."""
    return httpx.AsyncClient(timeout=10, follow_redirects=False)


def requests_interactive_github_broker(request: Any) -> bool:
    """Whether a start asks for brokered GitHub without an automation."""
    return (
        getattr(request, 'github_broker', None) is not None
        and getattr(request, 'brokered_automation', None) is None
    )


async def require_interactive_github_broker_available(
    org_id: UUID | None,
) -> tuple[int, int]:
    """The configured App id and provider row, once this org may launch."""
    app_id = github_interactive_app_id()
    provider_id = github_interactive_provider_id()
    if (
        not is_github_interactive_broker_enabled()
        or not github_interactive_broker_allowed_for_org(org_id)
        or app_id is None
        or provider_id is None
        or gitlab_relay_base_url() is None
        or not relay_direct_listener_declared()
    ):
        raise GitLabBrokerError(
            503, 'github_broker_unavailable', 'Brokered GitHub access is not available.'
        )
    if not await runtime_declares_pod_identity():
        raise GitLabBrokerError(
            503,
            'github_broker_runtime_unsupported',
            'The sandbox runtime cannot verify sandbox identity.',
        )
    return app_id, provider_id


_RECONNECT = (403, 'Reconnect your GitHub account through the OpenHands GitHub App.')
_NO_APP_ACCESS = (
    403,
    'The OpenHands GitHub App cannot reach this repository for you.',
)
_LAUNCH_REFUSALS: dict[str, tuple[int, str]] = {
    'provider_config': (503, 'Brokered GitHub access is not available.'),
    'not_linked': (
        403,
        'Link your GitHub account through the OpenHands GitHub App first.',
    ),
    'link_ambiguous': _RECONNECT,
    'link_malformed': _RECONNECT,
    'reconnect': _RECONNECT,
    'no_token': _RECONNECT,
    'token_revoked': _RECONNECT,
    'token_app': _RECONNECT,
    'token_user': _RECONNECT,
    'repository_access': (
        403,
        'The repository was not found, or you cannot reach it through the '
        'OpenHands GitHub App.',
    ),
    'repository_name': (
        409,
        'Use the repository name exactly as GitHub shows it (owner/name).',
    ),
    'repository_not_private': (
        409,
        'Brokered GitHub access supports private repositories only.',
    ),
    'repository_permission': _NO_APP_ACCESS,
    'installation': _NO_APP_ACCESS,
    'installation_permission': _NO_APP_ACCESS,
    'installation_suspended': _NO_APP_ACCESS,
    'read_only': (403, 'You cannot push to this repository. Choose read access.'),
    'installation_read_only': (
        403,
        'The OpenHands GitHub App cannot push to this repository. Choose read access.',
    ),
}


def _launch_error(exc: GitHubUserAccessRefusal) -> GitLabBrokerError:
    if exc.transient:
        status, message = 503, 'GitHub could not be reached. Try again.'
    else:
        status, message = _LAUNCH_REFUSALS.get(
            exc.reason,
            (403, 'GitHub access to this repository could not be confirmed.'),
        )
    return GitLabBrokerError(status, f'github_broker_{exc.reason}', message)


def _scope_refusal() -> GitLabBrokerError:
    return GitLabBrokerError(
        400,
        'github_broker_scope',
        'Brokered GitHub access needs a new interactive conversation with '
        'exactly one GitHub.com repository, nothing else to clone and no '
        'existing sandbox or conversation.',
    )


async def plan_interactive_github_launch(
    request: Any, user_context: Any, org_id: UUID | None
) -> GitHubUserScope:
    """Confirm an interactive member's brokered GitHub.com choice.

    Refuses unless the beta is on for the org, the start is a fresh
    interactive one with the single repository and nothing else to clone or
    reuse, and the member's linked App credential reaches that private
    repository for the chosen access. On success the start's GitHub
    credentials are suppressed: the sandbox gets none.
    """
    app_id, provider_id = await require_interactive_github_broker_available(org_id)
    choice = getattr(request, 'github_broker', None)
    repository = getattr(choice, 'repository', None)
    access = getattr(choice, 'access', None)
    if (
        choice is None
        or getattr(request, 'brokered_automation', None) is not None
        or getattr(request, 'gitlab_broker', None) is not None
        or request.trigger not in _INTERACTIVE_TRIGGERS
        or request.source_conversation_id is not None
        or request.sandbox_id is not None
        or request.parent_conversation_id is not None
        or request.additional_repositories
        or request.git_provider_id is not None
        or request.git_provider not in (None, ProviderType.GITHUB)
        or not isinstance(repository, str)
        or not valid_github_repository(repository)
        or request.selected_repository != repository
        or access not in (LEASE_ACCESS_READ, LEASE_ACCESS_READ_WRITE)
    ):
        raise _scope_refusal()
    user_id = await user_context.get_user_id()
    if user_id is None or org_id is None:
        raise GitLabBrokerError(
            403, 'github_broker_identity', 'Organization authorization required.'
        )
    suppress = getattr(user_context, 'suppress_github_broker_credentials', None)
    if not callable(suppress):
        raise GitLabBrokerError(
            503, 'github_broker_unavailable', 'Brokered GitHub access is not available.'
        )
    user_uuid = UUID(str(user_id))
    try:
        linked = await load_linked_github_user(user_uuid, provider_id)
        token = await current_user_token(user_uuid, linked)
        async with _launch_client() as client:
            confirmed = await verify_user_repository_access(
                client,
                linked,
                token,
                app_id=app_id,
                access=access,
                repository=repository,
            )
        if confirmed.full_name != repository:
            raise GitHubUserAccessRefusal('repository_name')
    except GitHubUserAccessRefusal as exc:
        _logger.info(
            'github_broker:interactive_refused',
            extra={'reason': exc.reason, 'transient': exc.transient},
        )
        raise _launch_error(exc) from None
    request.git_provider = ProviderType.GITHUB
    suppress()
    _logger.info(
        'github_broker:interactive_planned',
        extra={
            'repository_id': confirmed.repository_id,
            'installation_id': confirmed.installation_id,
            'access': access,
        },
    )
    return GitHubUserScope(
        user_id=user_uuid,
        org_id=org_id,
        git_provider_id=provider_id,
        gitlab_host=GITHUB_HOST,
        project_id=confirmed.repository_id,
        project_path=confirmed.full_name,
        access=access,
        github_app_id=app_id,
        github_installation_id=confirmed.installation_id,
        github_connection_version=linked.link_version,
    )


# --- relay --------------------------------------------------------------------


async def resolve_relay_user_token(
    lease: Any, *, writes: bool, client: httpx.AsyncClient
) -> str:
    """The member's current App user token for one relay request.

    Every binding of the lease is re-checked first: the beta and the org
    allowlist, the configured App and provider, membership, the same link,
    a valid token for the linked GitHub user, and the repository (by id) and
    installation access for this operation.
    """
    from server.services.secret_lookup_service import is_active_org_member

    if not is_github_interactive_broker_enabled() or (
        not github_interactive_broker_allowed_for_org(lease.org_id)
    ):
        raise GitHubUserAccessRefusal('org_not_enabled')
    app_id = github_interactive_app_id()
    provider_id = github_interactive_provider_id()
    if (
        app_id is None
        or provider_id is None
        or lease.provider != GITHUB_USER_PROVIDER
        or lease.gitlab_host != GITHUB_HOST
        or lease.git_provider_id != provider_id
        or lease.github_app_id != app_id
        or lease.github_installation_id is None
        or lease.github_connection_version is None
    ):
        raise GitHubUserAccessRefusal('lease_binding')
    if not await is_active_org_member(str(lease.user_id), lease.org_id):
        raise GitHubUserAccessRefusal('membership')
    linked = await load_linked_github_user(lease.user_id, provider_id)
    if linked.link_version != lease.github_connection_version:
        raise GitHubUserAccessRefusal('link_changed')
    token = await current_user_token(lease.user_id, linked)
    confirmed = await verify_user_repository_access(
        client,
        linked,
        token,
        app_id=app_id,
        access=LEASE_ACCESS_READ_WRITE if writes else LEASE_ACCESS_READ,
        repository_id=lease.project_id,
    )
    if confirmed.full_name != lease.project_path:
        raise GitHubUserAccessRefusal('repository_changed')
    if confirmed.installation_id != lease.github_installation_id:
        raise GitHubUserAccessRefusal('installation_changed')
    return token
