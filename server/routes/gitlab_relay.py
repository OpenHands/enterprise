"""Project-scoped Git Smart HTTP relay for brokered GitLab sandboxes (OHE-4328).

A brokered sandbox's git reaches exactly one GitLab project through this
route. Every request, including each one on a reused keep-alive connection,
is decided afresh:

1. No forwarding header is accepted (``Forwarded``, ``X-Forwarded-*``,
   ``X-Real-IP``, ``Via`` ...): the relay must see the sandbox's own socket.
2. Only the three Smart HTTP operations, with their exact method, query and
   content type, on the lease's project.
3. The opaque lease (HTTP Basic password) must be active and unexpired; its
   digest is looked up, never the value.
4. The lease's sandbox must still be a brokered sandbox of the lease's owner
   and org.
5. The Runtime API must report exactly one eligible running pod for that
   sandbox right now, with the UID the lease is pinned to, and that pod's IP
   must be the direct L4 peer of this request (the ASGI ``client``, which the
   deployment declares unrewritten through ``GITLAB_RELAY_DIRECT_LISTENER``).
   The route answers only on the dedicated TLS listener
   (``server.gitlab_relay.asgi:app``); the web/API listener never serves it.
6. A Super Admin must still have brokered GitLab enabled for the lease's org
   (``ENABLE_GITLAB_RELAY``, read uncached on every request).
7. The owner must still be an active member of the org, and the GitLab token
   comes from the owner's existing authorization, refreshed server-side.

Request and response bodies are streamed, never buffered or replayed;
upstream redirects are refused; upstream TLS is always verified (the corporate
forward proxy, if configured through the standard proxy environment, carries
it end to end). With ``GIT_EGRESS_PROXY_URL`` set (``server.git_egress_proxy``),
the final Git forward of a GitLab, GitHub App installation (``github``) or
GitHub App user (``github_user``) lease, and only it, goes through that
explicit ``CONNECT`` proxy instead, never directly and without the proxy
environment; a setting that does not validate refuses the request, and a
GitHub lease must then name exactly ``github.com``. Provider API calls (project
lookup, token mint and refresh) keep the client above. A push already
authorized and streaming finishes; the next request is decided again. Logs
carry ids and decisions only.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import ssl
from dataclasses import dataclass

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from server.git_egress_proxy import (
    GitEgressProxyMisconfigured,
    aclose_git_egress_clients,
    git_egress_client,
)
from server.github_broker.config import (
    github_broker_allowed_for_org,
    is_github_broker_enabled,
)
from server.github_broker.token_adapter import (
    GitHubBrokerRefusal,
    load_github_connection,
    mint_repository_token,
)
from server.gitlab_relay.config import (
    is_gitlab_relay_enabled,
    relay_direct_listener_declared,
)
from server.gitlab_relay.launch import (
    GitLabBrokerError,
    normalize_gitlab_host,
    valid_project_path,
)
from server.gitlab_relay.org_gate import gitlab_relay_allowed_for_org
from server.gitlab_relay.runtime_identity import (
    PodIdentityUnavailable,
    lookup_pod_identity,
)
from storage.gitlab_relay_lease import LEASE_ACCESS_READ_WRITE, GitLabRelayLease
from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

_logger = logging.getLogger(__name__)

RELAY_PREFIX = '/api/git-relay/gitlab'
router = APIRouter(prefix=RELAY_PREFIX, include_in_schema=False)

# Set only by the dedicated relay listener (``server.gitlab_relay.asgi``), after
# it has checked that the request arrived over its own TLS socket with no
# forwarding header. Any other app this router is included in serves nothing:
# the web/API listener sits behind ingress and its ``client`` is not the pod.
RELAY_LISTENER_SCOPE_KEY = 'openhands.gitlab_relay.direct_listener'

FORWARDING_HEADERS = frozenset(
    {
        'forwarded',
        'x-forwarded-for',
        'x-forwarded-host',
        'x-forwarded-proto',
        'x-forwarded-port',
        'x-forwarded-prefix',
        'x-original-forwarded-for',
        'x-real-ip',
        'x-client-ip',
        'true-client-ip',
        'cf-connecting-ip',
        'via',
    }
)

_UPLOAD_PACK = 'git-upload-pack'
_RECEIVE_PACK = 'git-receive-pack'
_REQUEST_HEADERS = ('content-type', 'content-encoding', 'accept', 'git-protocol')
_RESPONSE_HEADERS = (
    'content-type',
    'content-encoding',
    'cache-control',
    'expires',
    'pragma',
)
_CHALLENGE = {'WWW-Authenticate': 'Basic realm="OpenHands GitLab relay"'}


class RelayDenied(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True)
class RelayOperation:
    project_id: int
    project_path: str
    service: str
    # Path after ``<project>.git/`` and the exact query, as sent upstream.
    tail: str
    query: str

    @property
    def writes(self) -> bool:
        return self.service == _RECEIVE_PACK


def parse_operation(
    method: str, relay_path: str, query: str, content_type: str | None
) -> RelayOperation:
    """Accept only Smart HTTP discovery, upload-pack and receive-pack.

    ``relay_path`` is the path below the relay prefix:
    ``p/<project_id>/<project_path>.git/<tail>``.
    """
    if not relay_path.startswith('p/'):
        raise RelayDenied(404, 'unknown_path')
    head, sep, tail = relay_path[2:].rpartition('.git/')
    if not sep:
        raise RelayDenied(404, 'unknown_path')
    project_id_text, _, project_path = head.partition('/')
    if not project_id_text.isdigit() or not valid_project_path(project_path):
        raise RelayDenied(404, 'unknown_path')
    project_id = int(project_id_text)
    media = (content_type or '').split(';', 1)[0].strip().lower()
    if tail == 'info/refs':
        if method != 'GET':
            raise RelayDenied(405, 'method')
        if query == f'service={_UPLOAD_PACK}':
            service = _UPLOAD_PACK
        elif query == f'service={_RECEIVE_PACK}':
            service = _RECEIVE_PACK
        else:
            raise RelayDenied(403, 'query')
    elif tail in (_UPLOAD_PACK, _RECEIVE_PACK):
        if method != 'POST':
            raise RelayDenied(405, 'method')
        if query:
            raise RelayDenied(403, 'query')
        if media != f'application/x-{tail}-request':
            raise RelayDenied(415, 'content_type')
        service = tail
    else:
        raise RelayDenied(404, 'unknown_path')
    return RelayOperation(
        project_id=project_id,
        project_path=project_path,
        service=service,
        tail=tail,
        query=query,
    )


def lease_from_authorization(header: str | None) -> str | None:
    """The lease an HTTP Basic ``Authorization`` header carries as password."""
    if not header:
        return None
    scheme, _, encoded = header.partition(' ')
    if scheme.lower() != 'basic' or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    _, sep, password = decoded.partition(':')
    return password if sep and password else None


def _socket_peer(request: Request) -> str | None:
    client = request.scope.get('client')
    if not client:
        return None
    host = client[0]
    return host if isinstance(host, str) and host else None


# An automation's installation grant and an interactive member's App user
# grant (``server.github_broker.interactive``).
_GITHUB_LEASE_PROVIDERS = frozenset({'github', 'github_user'})


async def _verify_sender(lease: GitLabRelayLease, peer: str | None) -> None:
    """The caller must be the lease's pod, as the Runtime API sees it now."""
    record = await GitLabRelayLeaseStore.get_sandbox_record(lease.sandbox_id)
    expected_access = (
        SandboxGitLabAccess.BROKERED_GITHUB.value
        if lease.provider in _GITHUB_LEASE_PROVIDERS
        else SandboxGitLabAccess.BROKERED.value
    )
    if (
        record is None
        or record.gitlab_access != expected_access
        or record.created_by_user_id != str(lease.user_id)
        or record.credential_org_id != lease.org_id
    ):
        raise RelayDenied(403, 'sandbox_scope')
    if peer is None:
        raise RelayDenied(403, 'no_peer')
    try:
        pod = await lookup_pod_identity(lease.sandbox_id)
    except PodIdentityUnavailable as exc:
        raise RelayDenied(403, 'pod_identity_unavailable') from exc
    if pod.pod_uid != lease.pod_uid:
        raise RelayDenied(403, 'pod_uid_mismatch')
    if pod.pod_ip != peer:
        raise RelayDenied(403, 'peer_mismatch')


async def _resolve_github_token(lease: GitLabRelayLease) -> str:
    from server.services.secret_lookup_service import is_active_org_member

    if not is_github_broker_enabled() or not github_broker_allowed_for_org(
        lease.org_id
    ):
        raise RelayDenied(403, 'org_not_enabled')
    if (
        lease.gitlab_host != 'github.com'
        or lease.github_app_id is None
        or lease.github_installation_id is None
        or lease.github_connection_version is None
    ):
        raise RelayDenied(403, 'github_lease_binding')
    if not await is_active_org_member(str(lease.user_id), lease.org_id):
        raise RelayDenied(403, 'membership')
    try:
        connection = await load_github_connection(
            lease.org_id,
            lease.user_id,
            app_id=lease.github_app_id,
            installation_id=lease.github_installation_id,
        )
        if connection.updated_at != lease.github_connection_version:
            raise GitHubBrokerRefusal('connection_changed')
        token = await mint_repository_token(
            _get_upstream_client(),
            app_id=lease.github_app_id,
            installation_id=lease.github_installation_id,
            private_key=connection.credentials['private_key'],
            repository_id=lease.project_id,
            repository=lease.project_path,
            access=lease.access,
        )
    except GitHubBrokerRefusal as exc:
        raise RelayDenied(
            503 if exc.transient else 403, f'github_{exc.reason}'
        ) from None
    return token.get_secret_value()


def _github_interactive_broker_enabled() -> bool:
    from server.github_broker.interactive import (
        is_github_interactive_broker_enabled,
    )

    return is_github_interactive_broker_enabled()


async def _resolve_github_user_token(
    lease: GitLabRelayLease, operation: RelayOperation
) -> str:
    """The interactive member's current GitHub App user token.

    Every binding of the lease and the member's GitHub access for this
    operation is checked again first; nothing falls back to an installation
    token or a saved token.
    """
    from server.github_broker.interactive import (
        GitHubUserAccessRefusal,
        resolve_relay_user_token,
    )

    try:
        return await resolve_relay_user_token(
            lease, writes=operation.writes, client=_get_upstream_client()
        )
    except GitHubUserAccessRefusal as exc:
        if exc.reason == 'org_not_enabled':
            raise RelayDenied(403, 'org_not_enabled') from None
        raise RelayDenied(
            503 if exc.transient else 403, f'github_user_{exc.reason}'
        ) from None


async def _resolve_gitlab_token(lease: GitLabRelayLease) -> str:
    """The owner's current GitLab token, from their existing authorization.

    Refreshed server-side when due (``OAuthTokenStore`` serializes rotation).
    """
    from openhands.app_server.user.auth_user_context import AuthUserContext
    from openhands.app_server.user_auth.user_auth import (
        get_for_user as get_user_auth_for_user,
    )
    from server.services.secret_lookup_service import is_active_org_member

    if not await is_active_org_member(str(lease.user_id), lease.org_id):
        raise RelayDenied(403, 'membership')
    user_auth = await get_user_auth_for_user(str(lease.user_id))
    set_override = getattr(user_auth, 'set_effective_org_id_override', None)
    get_effective_org_id = getattr(user_auth, 'get_effective_org_id', None)
    if set_override is None or get_effective_org_id is None:
        raise RelayDenied(403, 'org_context')
    set_override(lease.org_id)
    await get_effective_org_id()
    user_context = AuthUserContext(user_auth=user_auth)
    handler = await user_context.get_provider_handler(lease.git_provider_id)
    if ProviderType.GITLAB not in handler.provider_tokens:
        raise RelayDenied(403, 'not_connected')
    if handler.auth_provider_ids.get(ProviderType.GITLAB) != lease.git_provider_id:
        raise RelayDenied(403, 'provider_changed')
    try:
        host = normalize_gitlab_host(*handler.get_git_host(ProviderType.GITLAB))
    except (GitLabBrokerError, ValueError) as exc:
        raise RelayDenied(403, 'host') from exc
    if host != lease.gitlab_host:
        raise RelayDenied(403, 'host_changed')
    token = await user_context.get_latest_token(
        ProviderType.GITLAB, lease.git_provider_id
    )
    if not token:
        raise RelayDenied(403, 'no_token')
    return token


_upstream_client: httpx.AsyncClient | None = None
_UPSTREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=600.0, pool=15.0)

# Lease providers whose final Git forward uses the egress proxy when one is
# configured.
_EGRESS_PROXY_PROVIDERS = frozenset({'gitlab'}) | _GITHUB_LEASE_PROVIDERS
# The only Git host a GitHub lease may reach through the egress proxy.
_GITHUB_EGRESS_HOST = 'github.com'


def _get_upstream_client() -> httpx.AsyncClient:
    """One client for GitLab: verified TLS, no redirects, no retries.

    ``trust_env`` lets a configured forward proxy carry the TLS connection.
    """
    global _upstream_client
    if _upstream_client is None:
        _upstream_client = httpx.AsyncClient(
            verify=ssl.create_default_context(),
            follow_redirects=False,
            trust_env=True,
            timeout=_UPSTREAM_TIMEOUT,
        )
    return _upstream_client


def _get_forward_client(provider: str, host: str) -> httpx.AsyncClient:
    """The client for the final Git forward of a ``provider`` lease to ``host``.

    For a provider in ``_EGRESS_PROXY_PROVIDERS``: the explicit egress proxy
    when one is configured, else the upstream client; an unusable egress
    setting refuses. Never a fallback between the two. Through the egress
    proxy a GitHub lease reaches exactly ``github.com``; any other host
    refuses. Any other provider keeps the upstream client and reads no egress
    setting. Provider API calls never use this client.
    """
    if provider not in _EGRESS_PROXY_PROVIDERS:
        return _get_upstream_client()
    try:
        egress = git_egress_client(_UPSTREAM_TIMEOUT)
    except GitEgressProxyMisconfigured as exc:
        raise RelayDenied(503, 'egress_proxy_misconfigured') from exc
    if egress is None:
        return _get_upstream_client()
    if provider in _GITHUB_LEASE_PROVIDERS and host != _GITHUB_EGRESS_HOST:
        raise RelayDenied(403, 'egress_host')
    return egress


async def aclose_upstream_client() -> None:
    """Close the upstream and egress clients at listener shutdown."""
    global _upstream_client
    client, _upstream_client = _upstream_client, None
    try:
        if client is not None:
            await client.aclose()
    finally:
        await aclose_git_egress_clients()


# The project lookup is small and must not hold a git request open: a short
# per-phase timeout, an overall deadline, and a cap on the body read.
_PROJECT_LOOKUP_TIMEOUT = httpx.Timeout(5.0)
_PROJECT_LOOKUP_DEADLINE_SECONDS = 10.0
_PROJECT_LOOKUP_MAX_BYTES = 256 * 1024


async def _fetch_project(lease: GitLabRelayLease, token: str) -> bytes:
    url = f'https://{lease.gitlab_host}/api/v4/projects/{lease.project_id}'
    client = _get_upstream_client()
    lookup = client.build_request(
        'GET',
        url,
        headers={
            'authorization': f'Bearer {token}',
            'accept': 'application/json',
            'user-agent': 'openhands-gitlab-relay',
        },
        timeout=_PROJECT_LOOKUP_TIMEOUT,
    )
    try:
        response = await client.send(lookup, stream=True)
    except httpx.HTTPError as exc:
        raise RelayDenied(503, 'project_lookup_unavailable') from exc
    try:
        if response.is_redirect or response.status_code != 200:
            raise RelayDenied(403, 'project_lookup_status')
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > _PROJECT_LOOKUP_MAX_BYTES:
                raise RelayDenied(403, 'project_lookup_malformed')
        return bytes(body)
    except httpx.HTTPError as exc:
        raise RelayDenied(503, 'project_lookup_unavailable') from exc
    finally:
        await response.aclose()


async def _revalidate_project(lease: GitLabRelayLease, token: str) -> None:
    """Re-read the leased project by its immutable numeric id, on the lease's
    host (mounted path prefix included) with the owner's current token, just
    before forwarding. Its id, ``path_with_namespace`` and private visibility
    must all still match the lease.

    GitLab routes Git Smart HTTP by project path, not id, so this is a
    point-in-time check: it narrows, but cannot close, the window in which a
    concurrent rename or transfer puts a different project at the leased path.
    Any non-200 answer, redirect, oversized or malformed body, timeout or
    failed lookup denies. Runs before the git request body is read.
    """
    try:
        raw = await asyncio.wait_for(
            _fetch_project(lease, token), _PROJECT_LOOKUP_DEADLINE_SECONDS
        )
    except TimeoutError as exc:
        raise RelayDenied(503, 'project_lookup_unavailable') from exc
    try:
        project = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RelayDenied(403, 'project_lookup_malformed') from exc
    if not isinstance(project, dict):
        raise RelayDenied(403, 'project_lookup_malformed')
    project_id = project.get('id')
    project_path = project.get('path_with_namespace')
    if (
        isinstance(project_id, bool)
        or not isinstance(project_id, int)
        or not isinstance(project_path, str)
    ):
        raise RelayDenied(403, 'project_lookup_malformed')
    if project_id != lease.project_id or project_path != lease.project_path:
        raise RelayDenied(403, 'project_changed')
    if project.get('visibility') != 'private':
        raise RelayDenied(403, 'project_not_private')


def _deny(exc: RelayDenied, lease: GitLabRelayLease | None, op: str | None):
    _logger.info(
        'gitlab_relay:denied',
        extra={
            'reason': exc.reason,
            'lease_id': str(lease.id) if lease else None,
            'sandbox_id': lease.sandbox_id if lease else None,
            'operation': op,
        },
    )
    headers = _CHALLENGE if exc.status_code == 401 else None
    return Response(status_code=exc.status_code, headers=headers)


@router.api_route('/{relay_path:path}', methods=['GET', 'POST'])
async def relay(relay_path: str, request: Request) -> Response:
    lease: GitLabRelayLease | None = None
    operation: RelayOperation | None = None
    forward_client: httpx.AsyncClient | None = None
    try:
        if not (
            is_gitlab_relay_enabled()
            or is_github_broker_enabled()
            or _github_interactive_broker_enabled()
        ):
            raise RelayDenied(404, 'disabled')
        if request.scope.get(RELAY_LISTENER_SCOPE_KEY) is not True:
            raise RelayDenied(404, 'not_relay_listener')
        if not relay_direct_listener_declared():
            raise RelayDenied(503, 'listener_not_direct')
        if any(name in FORWARDING_HEADERS for name in request.headers.keys()):
            raise RelayDenied(403, 'forwarded_header')
        if b'%' in request.scope.get('raw_path', b''):
            raise RelayDenied(404, 'encoded_path')
        operation = parse_operation(
            request.method,
            relay_path,
            request.url.query,
            request.headers.get('content-type'),
        )
        lease_value = lease_from_authorization(request.headers.get('authorization'))
        if lease_value is None:
            raise RelayDenied(401, 'no_credentials')
        lease = await GitLabRelayLeaseStore.get_active(lease_value)
        if lease is None:
            raise RelayDenied(403, 'lease')
        if (
            lease.project_id != operation.project_id
            or lease.project_path != operation.project_path
        ):
            raise RelayDenied(403, 'project')
        if operation.writes and lease.access != LEASE_ACCESS_READ_WRITE:
            raise RelayDenied(403, 'read_only')
        await _verify_sender(lease, _socket_peer(request))
        if lease.provider == 'github':
            token = await _resolve_github_token(lease)
        elif lease.provider == 'github_user':
            token = await _resolve_github_user_token(lease, operation)
        elif lease.provider == 'gitlab':
            if not is_gitlab_relay_enabled():
                raise RelayDenied(404, 'disabled')
            if not await gitlab_relay_allowed_for_org(lease.org_id):
                raise RelayDenied(403, 'org_not_enabled')
            # Before any token: an unusable egress setting refuses, and never
            # falls back to a direct connection.
            forward_client = _get_forward_client(lease.provider, lease.gitlab_host)
            token = await _resolve_gitlab_token(lease)
            # Check the upstream project before reading any of the Git body.
            await _revalidate_project(lease, token)
        else:
            raise RelayDenied(403, 'unknown_provider')
        if forward_client is None:
            # GitHub: after its own checks and token mint, before any of the
            # Git body is read.
            forward_client = _get_forward_client(lease.provider, lease.gitlab_host)
    except RelayDenied as exc:
        return _deny(exc, lease, operation.service if operation else None)
    except Exception:
        _logger.warning('gitlab_relay:check_failed', exc_info=True)
        return Response(status_code=503)

    return await _forward(request, lease, operation, token, forward_client)


async def _forward(
    request: Request,
    lease: GitLabRelayLease,
    operation: RelayOperation,
    token: str,
    client: httpx.AsyncClient,
) -> Response:
    url = f'https://{lease.gitlab_host}/{lease.project_path}.git/{operation.tail}'
    if operation.query:
        url = f'{url}?{operation.query}'
    headers = {
        name: value
        for name in _REQUEST_HEADERS
        if (value := request.headers.get(name)) is not None
    }
    if request.method == 'POST' and 'content-length' in request.headers:
        headers['content-length'] = request.headers['content-length']
    username = (
        'x-access-token' if lease.provider in _GITHUB_LEASE_PROVIDERS else 'oauth2'
    )
    basic = base64.b64encode(f'{username}:{token}'.encode()).decode()
    headers['authorization'] = f'Basic {basic}'
    headers['user-agent'] = 'openhands-gitlab-relay'
    upstream_request = client.build_request(
        request.method,
        url,
        headers=headers,
        content=request.stream() if request.method == 'POST' else None,
    )
    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        _logger.warning(
            'gitlab_relay:upstream_failed',
            extra={
                'lease_id': str(lease.id),
                'operation': operation.service,
                'error_type': type(exc).__name__,
            },
        )
        return Response(status_code=502)
    if upstream.is_redirect or 300 <= upstream.status_code < 400:
        await upstream.aclose()
        _logger.warning(
            'gitlab_relay:upstream_redirect_refused',
            extra={'lease_id': str(lease.id), 'operation': operation.service},
        )
        return Response(status_code=502)
    status_code = upstream.status_code
    if status_code in (401, 407):
        # Never ask the sandbox's git for credentials it must not have.
        status_code = 403
    _logger.info(
        'gitlab_relay:forwarded',
        extra={
            'lease_id': str(lease.id),
            'sandbox_id': lease.sandbox_id,
            'project_id': lease.project_id,
            'operation': operation.service,
            'status_code': upstream.status_code,
        },
    )
    response_headers = {
        name: value
        for name in _RESPONSE_HEADERS
        if (value := upstream.headers.get(name)) is not None
    }
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=status_code,
        headers=response_headers,
        background=BackgroundTask(upstream.aclose),
    )
