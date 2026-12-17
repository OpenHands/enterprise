"""The brokered GitLab Git Smart HTTP relay (OHE-4328).

The relay is driven through ASGI with a fixed socket peer; GitLab is an httpx
mock. The lease store, the Runtime API pod lookup and the owner's token are
replaced at the relay's seams.
"""

import base64
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from server.gitlab_relay.asgi import create_app
from server.gitlab_relay.runtime_identity import PodIdentity, PodIdentityUnavailable
from server.routes import gitlab_relay
from server.routes.gitlab_relay import (
    RelayDenied,
    lease_from_authorization,
    parse_operation,
)
from storage.gitlab_relay_lease import GitLabRelayLease

LEASE = 'opaque-lease-value'
TOKEN = 'glpat-upstream-token'
POD_IP = '10.20.30.40'
PROJECT_PATH = 'group/sub/project'
PREFIX = f'/api/git-relay/gitlab/p/42/{PROJECT_PATH}.git'
OWNER = uuid.uuid4()
ORG = uuid.uuid4()


def _lease(access='read_write', **overrides):
    values = dict(
        id=uuid.uuid4(),
        lease_digest='d' * 64,
        user_id=OWNER,
        org_id=ORG,
        conversation_id=uuid.uuid4(),
        sandbox_id='sb-1',
        git_provider_id=None,
        gitlab_host='gitlab.example.com',
        project_id=42,
        project_path=PROJECT_PATH,
        access=access,
        provider='gitlab',
        pod_uid='pod-uid-1',
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        revoked_at=None,
    )
    values.update(overrides)
    return GitLabRelayLease(**values)


def _record(**overrides):
    values = dict(
        sandbox_id='sb-1',
        created_by_user_id=str(OWNER),
        credential_org_id=ORG,
        gitlab_access='brokered',
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _basic(password=LEASE, user='openhands-relay'):
    raw = base64.b64encode(f'{user}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


class _StreamedBody(httpx.AsyncByteStream):
    """An upstream body that arrives as a stream, as from a real socket.

    ``httpx.Response(content=...)`` reads its body when built, and an already
    read response cannot be streamed again (``aiter_raw`` raises
    ``StreamConsumed``), so the relay's streaming would never be exercised.
    """

    def __init__(self, chunks: tuple[bytes, ...]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        pass


class Upstream:
    """A GitLab stand-in recording what reaches it.

    Every request gets a fresh, streamed response built from the current
    ``respond`` settings, so keep-alive tests can send several requests.
    """

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.respond(
            200,
            headers={
                'content-type': 'application/x-git-upload-pack-advertisement',
                'set-cookie': 'gitlab_session=x',
                'www-authenticate': 'Basic realm="GitLab"',
            },
            body=b'001e# service=git-upload-pack\n0000',
        )

    def respond(self, status: int, headers=None, body: bytes = b'') -> None:
        self._status = status
        self._headers = dict(headers or {})
        # Two chunks, so a body is relayed as a stream and not in one piece.
        middle = len(body) // 2
        self._chunks = (body[:middle], body[middle:]) if body else ()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        return httpx.Response(
            self._status,
            headers=self._headers,
            stream=_StreamedBody(self._chunks),
        )


@pytest.fixture
def relay_env(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')


@pytest.fixture
def seams(relay_env, monkeypatch):
    store = SimpleNamespace(
        get_active=AsyncMock(return_value=_lease()),
        get_sandbox_record=AsyncMock(return_value=_record()),
    )
    pod = AsyncMock(
        return_value=PodIdentity(sandbox_id='sb-1', pod_uid='pod-uid-1', pod_ip=POD_IP)
    )
    token = AsyncMock(return_value=TOKEN)
    revalidate = AsyncMock(return_value=None)
    monkeypatch.setattr(gitlab_relay, '_revalidate_project', revalidate)
    upstream = Upstream()
    monkeypatch.setattr(gitlab_relay, 'GitLabRelayLeaseStore', store)
    monkeypatch.setattr(gitlab_relay, 'lookup_pod_identity', pod)
    monkeypatch.setattr(gitlab_relay, '_resolve_gitlab_token', token)
    monkeypatch.setattr(
        gitlab_relay,
        '_upstream_client',
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    return SimpleNamespace(
        store=store, pod=pod, token=token, upstream=upstream, revalidate=revalidate
    )


def _client(peer=POD_IP, app=None, base_url='https://relay.internal'):
    """A client of the dedicated relay listener (``server.gitlab_relay.asgi``)."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app or create_app(), client=(peer, 51000)),
        base_url=base_url,
    )


async def _discover(client, service='git-upload-pack', headers=None):
    return await client.get(
        f'{PREFIX}/info/refs',
        params={'service': service},
        headers={**_basic(), **(headers or {})},
    )


# --- request rules -----------------------------------------------------------


@pytest.mark.parametrize(
    ('method', 'path', 'query', 'content_type', 'service', 'writes'),
    [
        ('GET', 'info/refs', 'service=git-upload-pack', None, 'git-upload-pack', 0),
        ('GET', 'info/refs', 'service=git-receive-pack', None, 'git-receive-pack', 1),
        (
            'POST',
            'git-upload-pack',
            '',
            'application/x-git-upload-pack-request',
            'git-upload-pack',
            0,
        ),
        (
            'POST',
            'git-receive-pack',
            '',
            'application/x-git-receive-pack-request; charset=binary',
            'git-receive-pack',
            1,
        ),
    ],
)
def test_the_three_smart_http_operations_are_accepted(
    method, path, query, content_type, service, writes
):
    operation = parse_operation(
        method, f'p/42/{PROJECT_PATH}.git/{path}', query, content_type
    )

    assert operation.project_id == 42
    assert operation.project_path == PROJECT_PATH
    assert operation.service == service
    assert operation.writes is bool(writes)


@pytest.mark.parametrize(
    ('method', 'path', 'query', 'content_type', 'status'),
    [
        ('GET', 'p/42/group/project.git/info/refs', '', None, 403),
        (
            'GET',
            'p/42/group/project.git/info/refs',
            'service=git-upload-archive',
            None,
            403,
        ),
        (
            'GET',
            'p/42/group/project.git/info/refs',
            'service=git-upload-pack&x=1',
            None,
            403,
        ),
        (
            'POST',
            'p/42/group/project.git/info/refs',
            'service=git-upload-pack',
            None,
            405,
        ),
        ('GET', 'p/42/group/project.git/git-upload-pack', '', None, 405),
        (
            'POST',
            'p/42/group/project.git/git-upload-pack',
            'x=1',
            'application/x-git-upload-pack-request',
            403,
        ),
        ('POST', 'p/42/group/project.git/git-receive-pack', '', 'text/plain', 415),
        ('GET', 'p/42/group/project.git/HEAD', '', None, 404),
        ('GET', 'p/42/group/project.git/objects/info/packs', '', None, 404),
        ('GET', 'p/42/group/project.git/info/lfs/objects', '', None, 404),
        (
            'GET',
            'p/x/group/project.git/info/refs',
            'service=git-upload-pack',
            None,
            404,
        ),
        ('GET', 'p/42/project.git/info/refs', 'service=git-upload-pack', None, 404),
        ('GET', 'p/42/group/../x.git/info/refs', 'service=git-upload-pack', None, 404),
        ('GET', 'api/v4/projects', '', None, 404),
    ],
)
def test_everything_else_is_refused(method, path, query, content_type, status):
    with pytest.raises(RelayDenied) as denied:
        parse_operation(method, path, query, content_type)

    assert denied.value.status_code == status


def test_the_lease_is_the_basic_password():
    assert lease_from_authorization(_basic()['Authorization']) == LEASE
    assert lease_from_authorization('Bearer ' + LEASE) is None
    assert lease_from_authorization('Basic !!!') is None
    assert lease_from_authorization(None) is None
    assert lease_from_authorization(_basic(password='')['Authorization']) is None


# --- happy path --------------------------------------------------------------


async def test_discovery_reaches_exactly_the_project_with_the_owner_token(seams):
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    assert response.content == b'001e# service=git-upload-pack\n0000'
    # GitLab's cookies and auth challenge never reach the sandbox.
    assert 'set-cookie' not in response.headers
    assert 'www-authenticate' not in response.headers
    [upstream] = seams.upstream.requests
    assert str(upstream.url) == (
        f'https://gitlab.example.com/{PROJECT_PATH}.git/info/refs'
        '?service=git-upload-pack'
    )
    expected = base64.b64encode(f'oauth2:{TOKEN}'.encode()).decode()
    assert upstream.headers['authorization'] == f'Basic {expected}'
    assert LEASE not in str(upstream.headers)
    seams.store.get_active.assert_awaited_once_with(LEASE)
    seams.pod.assert_awaited_once_with('sb-1')


async def test_upload_pack_body_is_streamed_through(seams):
    body = b'0032want ' + b'a' * 40 + b'\n00000009done\n'
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-upload-pack',
            content=body,
            headers={
                **_basic(),
                'content-type': 'application/x-git-upload-pack-request',
                'git-protocol': 'version=2',
                'cookie': 'oh_session=x',
            },
        )

    assert response.status_code == 200
    [upstream] = seams.upstream.requests
    assert seams.upstream.bodies == [body]
    assert upstream.headers['git-protocol'] == 'version=2'
    assert 'cookie' not in upstream.headers


async def test_a_read_write_lease_may_push(seams):
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=b'0000',
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert response.status_code == 200
    assert len(seams.upstream.requests) == 1


async def test_nothing_secret_is_logged(seams, caplog):
    caplog.set_level(logging.DEBUG)
    async with _client() as client:
        await _discover(client)
        seams.store.get_active.return_value = None
        await _discover(client)

    text = caplog.text + ' '.join(str(r.__dict__) for r in caplog.records)
    assert LEASE not in text
    assert TOKEN not in text


# --- sender binding ----------------------------------------------------------


@pytest.mark.parametrize(
    'header',
    [
        'X-Forwarded-For',
        'Forwarded',
        'X-Real-IP',
        'Via',
        'X-Forwarded-Host',
        'True-Client-IP',
    ],
)
async def test_forwarded_headers_are_refused_before_anything_is_read(seams, header):
    async with _client() as client:
        response = await _discover(client, headers={header: POD_IP})

    assert response.status_code == 403
    seams.store.get_active.assert_not_awaited()
    seams.pod.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_a_lease_from_another_socket_peer_is_refused(seams):
    async with _client(peer='10.99.99.99') as client:
        response = await _discover(client)

    assert response.status_code == 403
    seams.token.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_a_lease_for_another_pod_is_refused(seams):
    seams.pod.return_value = PodIdentity(
        sandbox_id='sb-1', pod_uid='pod-uid-2', pod_ip=POD_IP
    )
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert seams.upstream.requests == []


async def test_no_verified_pod_identity_refuses(seams):
    seams.pod.side_effect = PodIdentityUnavailable('2 eligible pods')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert seams.upstream.requests == []


@pytest.mark.parametrize(
    'record',
    [
        None,
        _record(gitlab_access='direct'),
        _record(created_by_user_id=str(uuid.uuid4())),
        _record(credential_org_id=uuid.uuid4()),
    ],
    ids=['deleted', 'direct', 'other-owner', 'other-org'],
)
async def test_the_lease_sandbox_must_still_be_brokered_and_owned(seams, record):
    seams.store.get_sandbox_record.return_value = record
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    seams.pod.assert_not_awaited()


# --- lease scope -------------------------------------------------------------


async def test_without_credentials_git_is_challenged(seams):
    async with _client() as client:
        response = await client.get(
            f'{PREFIX}/info/refs', params={'service': 'git-upload-pack'}
        )

    assert response.status_code == 401
    assert response.headers['www-authenticate'].startswith('Basic ')
    seams.store.get_active.assert_not_awaited()


async def test_an_unknown_revoked_or_expired_lease_is_refused(seams):
    seams.store.get_active.return_value = None
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert 'www-authenticate' not in response.headers


async def test_a_lease_reaches_only_its_project(seams):
    async with _client() as client:
        other_path = await client.get(
            '/api/git-relay/gitlab/p/42/group/other.git/info/refs',
            params={'service': 'git-upload-pack'},
            headers=_basic(),
        )
        other_id = await client.get(
            f'/api/git-relay/gitlab/p/43/{PROJECT_PATH}.git/info/refs',
            params={'service': 'git-upload-pack'},
            headers=_basic(),
        )

    assert other_path.status_code == 403
    assert other_id.status_code == 403
    assert seams.upstream.requests == []


async def test_a_read_lease_cannot_push(seams):
    seams.store.get_active.return_value = _lease(access='read')
    async with _client() as client:
        discovery = await _discover(client, service='git-receive-pack')
        push = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=b'0000',
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert discovery.status_code == 403
    assert push.status_code == 403
    assert seams.upstream.requests == []


async def test_revocation_applies_to_the_next_request_on_a_reused_connection(seams):
    async with _client() as client:
        first = await _discover(client)
        seams.store.get_active.return_value = None  # revoked meanwhile
        second = await _discover(client)

    assert first.status_code == 200
    assert second.status_code == 403
    assert len(seams.upstream.requests) == 1
    assert seams.store.get_active.await_count == 2


async def test_each_request_rechecks_the_pod(seams):
    async with _client() as client:
        first = await _discover(client)
        seams.pod.side_effect = PodIdentityUnavailable('paused')
        second = await _discover(client)

    assert (first.status_code, second.status_code) == (200, 403)


async def test_a_revoked_authorization_refuses(seams):
    seams.token.side_effect = RelayDenied(403, 'membership')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert seams.upstream.requests == []


async def test_an_unexpected_check_failure_refuses(seams):
    seams.store.get_sandbox_record.side_effect = RuntimeError('db down')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 503
    assert seams.upstream.requests == []


# --- upstream ----------------------------------------------------------------


@pytest.mark.parametrize('status', [301, 302, 307, 308])
async def test_upstream_redirects_are_refused(seams, status):
    seams.upstream.respond(status, headers={'location': 'https://elsewhere.example/'})
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 502
    assert len(seams.upstream.requests) == 1


async def test_upstream_auth_failure_never_prompts_the_sandbox(seams):
    seams.upstream.respond(401, headers={'www-authenticate': 'Basic realm="GitLab"'})
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert 'www-authenticate' not in response.headers


async def test_an_upstream_failure_is_not_retried(seams):
    calls = []

    async def fail(request):
        calls.append(request)
        raise httpx.ConnectError('refused')

    gitlab_relay._upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(fail)
    )
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=b'0000',
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert response.status_code == 502
    assert len(calls) == 1


def test_the_upstream_client_verifies_tls_and_never_follows_redirects(monkeypatch):
    import ssl

    monkeypatch.setattr(gitlab_relay, '_upstream_client', None)
    with patch.object(gitlab_relay.httpx, 'AsyncClient') as client_type:
        gitlab_relay._get_upstream_client()

    kwargs = client_type.call_args.kwargs
    assert kwargs['follow_redirects'] is False
    assert isinstance(kwargs['verify'], ssl.SSLContext)
    assert kwargs['verify'].verify_mode == ssl.CERT_REQUIRED
    assert kwargs['verify'].check_hostname is True
    # A configured forward proxy may carry the (still verified) connection.
    assert kwargs['trust_env'] is True


# --- deployment switches ------------------------------------------------------


async def test_the_relay_is_closed_with_the_beta_off(seams, monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'false')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 404
    seams.store.get_active.assert_not_awaited()


async def test_the_relay_is_closed_without_a_declared_direct_listener(
    seams, monkeypatch
):
    monkeypatch.delenv('GITLAB_RELAY_DIRECT_LISTENER')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 503
    seams.store.get_active.assert_not_awaited()


async def test_the_web_listener_never_serves_the_relay(seams):
    """Included in any app but the dedicated listener, the route serves nothing."""
    web_app = FastAPI()
    web_app.include_router(gitlab_relay.router)

    async with _client(app=web_app) as client:
        response = await _discover(client)

    assert response.status_code == 404
    seams.store.get_active.assert_not_awaited()
    seams.pod.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_a_plaintext_request_is_refused_before_anything_is_read(seams):
    async with _client(base_url='http://relay.internal') as client:
        response = await _discover(client)

    assert response.status_code == 421
    seams.store.get_active.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_a_forgotten_no_proxy_headers_flag_fails_closed(seams):
    """Uvicorn's proxy-header middleware (on unless ``--no-proxy-headers``)
    rewrites the client or scheme only from headers the listener refuses."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    proxied = ProxyHeadersMiddleware(create_app(), trusted_hosts='*')

    async with _client(peer='10.99.0.1', app=proxied) as client:
        spoofed = await _discover(client, headers={'X-Forwarded-For': POD_IP})
    async with _client(
        peer=POD_IP, app=proxied, base_url='http://relay.internal'
    ) as client:
        upgraded = await _discover(client, headers={'X-Forwarded-Proto': 'https'})

    assert spoofed.status_code == 403
    assert upgraded.status_code == 403
    seams.store.get_active.assert_not_awaited()
    seams.pod.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_the_listener_passes_the_socket_peer_through(seams):
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    seams.pod.assert_awaited_once_with('sb-1')


# --- owner token resolution ---------------------------------------------------


async def test_a_member_who_left_the_org_gets_no_token(relay_env):
    with patch(
        'server.services.secret_lookup_service.is_active_org_member',
        new=AsyncMock(return_value=False),
    ):
        with pytest.raises(RelayDenied) as denied:
            await gitlab_relay._resolve_gitlab_token(_lease())

    assert denied.value.reason == 'membership'


# --- OHE-4328 organization gate (ENABLE_GITLAB_RELAY) -------------------------


@pytest.fixture(autouse=True)
def org_gate(monkeypatch):
    """Enabled for the tests above; the ones below set it."""
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(gitlab_relay, 'gitlab_relay_allowed_for_org', gate)
    return gate


async def test_an_org_not_enabled_is_denied_after_the_sender_and_before_oauth(
    seams, org_gate
):
    org_gate.return_value = False

    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    org_gate.assert_awaited_once_with(ORG)
    seams.pod.assert_awaited()
    seams.token.assert_not_awaited()
    assert seams.upstream.requests == []


async def test_the_org_gate_is_decided_again_for_every_request(seams, org_gate):
    async with _client() as client:
        first = await _discover(client)
        org_gate.return_value = False
        second = await _discover(client)

    assert first.status_code == 200
    assert second.status_code == 403
    assert org_gate.await_count == 2
    assert seams.token.await_count == 1
    assert len(seams.upstream.requests) == 1


async def test_the_org_gate_is_not_read_for_an_unverified_sender(seams, org_gate):
    async with _client(peer='10.0.0.99') as client:
        response = await _discover(client)

    assert response.status_code == 403
    org_gate.assert_not_awaited()


# --- OHE-4328 project revalidation by immutable id ---------------------------

import asyncio as _asyncio  # noqa: E402

# Captured at import, before the seams fixture replaces it.
_REAL_REVALIDATE = gitlab_relay._revalidate_project
_PROJECT_JSON = {'id': 42, 'path_with_namespace': PROJECT_PATH, 'visibility': 'private'}


def _metadata_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _answer(payload, status=200, seen=None, headers=None):
    async def handler(request):
        if seen is not None:
            seen.append(request)
        if isinstance(payload, bytes):
            return httpx.Response(status, headers=headers, content=payload)
        return httpx.Response(status, headers=headers, json=payload)

    return handler


async def _revalidate_with(monkeypatch, handler, lease=None):
    monkeypatch.setattr(gitlab_relay, '_upstream_client', _metadata_client(handler))
    await _REAL_REVALIDATE(lease or _lease(), TOKEN)


async def test_revalidation_reads_the_project_by_id_with_the_owner_token(monkeypatch):
    seen = []
    await _revalidate_with(monkeypatch, _answer(_PROJECT_JSON, seen=seen))

    [request] = seen
    assert request.method == 'GET'
    assert str(request.url) == 'https://gitlab.example.com/api/v4/projects/42'
    assert request.headers['authorization'] == f'Bearer {TOKEN}'
    assert LEASE not in str(request.headers)


async def test_revalidation_keeps_a_mounted_path_prefix(monkeypatch):
    seen = []
    await _revalidate_with(
        monkeypatch,
        _answer(_PROJECT_JSON, seen=seen),
        _lease(gitlab_host='gitlab.example.com:8443/gitlab'),
    )

    assert (
        str(seen[0].url) == 'https://gitlab.example.com:8443/gitlab/api/v4/projects/42'
    )


@pytest.mark.parametrize(
    ('payload', 'reason'),
    [
        ({**_PROJECT_JSON, 'id': 43}, 'project_changed'),
        (
            {**_PROJECT_JSON, 'path_with_namespace': 'group/sub/renamed'},
            'project_changed',
        ),
        (
            {**_PROJECT_JSON, 'path_with_namespace': 'other/sub/project'},
            'project_changed',
        ),
        ({**_PROJECT_JSON, 'visibility': 'internal'}, 'project_not_private'),
        ({**_PROJECT_JSON, 'visibility': 'public'}, 'project_not_private'),
        ({'id': 42, 'path_with_namespace': PROJECT_PATH}, 'project_not_private'),
        ({**_PROJECT_JSON, 'id': '42'}, 'project_lookup_malformed'),
        ({**_PROJECT_JSON, 'id': True}, 'project_lookup_malformed'),
        ({**_PROJECT_JSON, 'path_with_namespace': None}, 'project_lookup_malformed'),
        ([_PROJECT_JSON], 'project_lookup_malformed'),
        (b'not json', 'project_lookup_malformed'),
        (b'', 'project_lookup_malformed'),
        (b' ' * (300 * 1024) + b'{}', 'project_lookup_malformed'),
    ],
)
async def test_revalidation_refuses_a_changed_or_malformed_project(
    monkeypatch, payload, reason
):
    with pytest.raises(RelayDenied) as denied:
        await _revalidate_with(monkeypatch, _answer(payload))

    assert (denied.value.status_code, denied.value.reason) == (403, reason)


@pytest.mark.parametrize('status', [401, 403, 404, 410, 500, 503])
async def test_revalidation_refuses_a_negative_status(monkeypatch, status):
    with pytest.raises(RelayDenied) as denied:
        await _revalidate_with(monkeypatch, _answer(_PROJECT_JSON, status=status))

    assert denied.value.reason == 'project_lookup_status'


@pytest.mark.parametrize('status', [301, 302, 307, 308])
async def test_revalidation_never_follows_a_redirect(monkeypatch, status):
    seen = []
    handler = _answer(
        _PROJECT_JSON,
        status=status,
        seen=seen,
        headers={'location': 'https://elsewhere.example/api/v4/projects/42'},
    )
    with pytest.raises(RelayDenied) as denied:
        await _revalidate_with(monkeypatch, handler)

    assert denied.value.reason == 'project_lookup_status'
    assert len(seen) == 1


async def test_an_unavailable_lookup_fails_closed(monkeypatch):
    async def fail(request):
        raise httpx.ConnectError('refused')

    with pytest.raises(RelayDenied) as denied:
        await _revalidate_with(monkeypatch, fail)

    assert (denied.value.status_code, denied.value.reason) == (
        503,
        'project_lookup_unavailable',
    )


async def test_a_slow_lookup_hits_the_deadline(monkeypatch):
    monkeypatch.setattr(gitlab_relay, '_PROJECT_LOOKUP_DEADLINE_SECONDS', 0.05)

    async def stall(request):
        await _asyncio.sleep(5)
        return httpx.Response(200, json=_PROJECT_JSON)

    with pytest.raises(RelayDenied) as denied:
        await _revalidate_with(monkeypatch, stall)

    assert denied.value.reason == 'project_lookup_unavailable'


async def test_the_relay_revalidates_after_the_token_and_before_forwarding(
    seams, monkeypatch
):
    monkeypatch.setattr(gitlab_relay, '_revalidate_project', _REAL_REVALIDATE)
    order = []

    async def route(request):
        if request.url.path == '/api/v4/projects/42':
            order.append('project')
            return httpx.Response(200, json=_PROJECT_JSON)
        order.append('git')
        return await seams.upstream(request)

    monkeypatch.setattr(gitlab_relay, '_upstream_client', _metadata_client(route))
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    assert response.content == b'001e# service=git-upload-pack\n0000'
    assert order == ['project', 'git']
    seams.token.assert_awaited_once()


@pytest.mark.parametrize(
    'project',
    [
        {**_PROJECT_JSON, 'path_with_namespace': 'group/sub/renamed'},
        {**_PROJECT_JSON, 'visibility': 'public'},
    ],
)
async def test_a_changed_project_forwards_no_push(seams, monkeypatch, project):
    monkeypatch.setattr(gitlab_relay, '_revalidate_project', _REAL_REVALIDATE)
    order = []

    async def route(request):
        if request.url.path == '/api/v4/projects/42':
            order.append('project')
            return httpx.Response(200, json=project)
        order.append('git')
        return await seams.upstream(request)

    monkeypatch.setattr(gitlab_relay, '_upstream_client', _metadata_client(route))
    async with _client() as client:
        response = await client.post(
            f'{PREFIX}/git-receive-pack',
            content=b'0000',
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )

    assert response.status_code == 403
    assert order == ['project']
    assert seams.upstream.requests == []


@pytest.mark.parametrize(
    ('failure', 'status'),
    [
        (RelayDenied(403, 'project_changed'), 403),
        (RelayDenied(503, 'project_lookup_unavailable'), 503),
        (RuntimeError('unexpected'), 503),
    ],
)
async def test_a_failed_revalidation_forwards_nothing(seams, failure, status):
    seams.revalidate.side_effect = failure
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == status
    assert seams.upstream.requests == []
    lease_arg, token_arg = seams.revalidate.await_args.args
    assert (lease_arg.project_id, token_arg) == (42, TOKEN)
