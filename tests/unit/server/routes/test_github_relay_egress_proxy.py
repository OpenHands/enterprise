"""GitHub App installation (``github``) and GitHub App user (``github_user``)
leases on the relay's explicit egress path (``GIT_EGRESS_PROXY_URL``).

The relay's own checks (listener, lease, sandbox, pod, repository and
operation) run unchanged; the GitHub token is minted by the broker seams,
replaced here. Only the final Git forward to exactly ``github.com`` may go
through the egress proxy; provider API calls keep the upstream client.
"""

import base64
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.routes import gitlab_relay
from server.routes.gitlab_relay import RelayDenied
from tests.unit.server.routes import test_gitlab_relay as base
from tests.unit.server.routes import test_gitlab_relay_egress_proxy as egress_base
from tests.unit.server.routes.test_gitlab_relay import (
    LEASE,
    _basic,
    _client,
    _lease,
    _record,
)

# The relay and egress seams of the base suites, shared as fixtures.
org_gate = base.org_gate
relay_env = base.relay_env
seams = base.seams
pki = egress_base.pki
egress = egress_base.egress
_no_egress_by_default = egress_base._no_egress_by_default

GITHUB_HOST = 'github.com'
REPOSITORY = 'octo-org/octo-repo'
REPOSITORY_ID = 4242
PREFIX = f'/api/git-relay/gitlab/p/{REPOSITORY_ID}/{REPOSITORY}.git'
CONNECTION_VERSION = datetime(2026, 1, 1, 12, 0, 0)
TOKENS = {
    'github': 'ghs_installation-token-value',
    'github_user': 'ghu_user-token-value',
}
FLAVORS = pytest.mark.parametrize('provider', ['github', 'github_user'])


def _github_lease(provider: str, host: str = GITHUB_HOST, **overrides):
    lease = _lease(
        project_id=REPOSITORY_ID,
        project_path=REPOSITORY,
        gitlab_host=host,
        **overrides,
    )
    lease.provider = provider
    lease.github_app_id = 101
    lease.github_installation_id = 202
    lease.github_connection_version = CONNECTION_VERSION
    return lease


@pytest.fixture
def github(seams, monkeypatch):
    """Arms one GitHub flavor: the lease, its sandbox and the broker seams."""
    import server.github_broker.interactive as interactive
    import server.services.secret_lookup_service as secret_lookup

    broker = SimpleNamespace(
        connection=AsyncMock(
            return_value=SimpleNamespace(
                updated_at=CONNECTION_VERSION,
                credentials={'private_key': 'test-app-key'},
            )
        ),
        mint=AsyncMock(
            return_value=SimpleNamespace(get_secret_value=lambda: TOKENS['github'])
        ),
        user_token=AsyncMock(return_value=TOKENS['github_user']),
    )
    monkeypatch.setattr(gitlab_relay, 'is_github_broker_enabled', lambda: True)
    monkeypatch.setattr(
        gitlab_relay, 'github_broker_allowed_for_org', lambda org_id: True
    )
    monkeypatch.setattr(gitlab_relay, 'load_github_connection', broker.connection)
    monkeypatch.setattr(gitlab_relay, 'mint_repository_token', broker.mint)
    monkeypatch.setattr(
        gitlab_relay, '_github_interactive_broker_enabled', lambda: True
    )
    monkeypatch.setattr(interactive, 'resolve_relay_user_token', broker.user_token)
    monkeypatch.setattr(
        secret_lookup, 'is_active_org_member', AsyncMock(return_value=True)
    )
    seams.store.get_sandbox_record.return_value = _record(
        gitlab_access=gitlab_relay.SandboxGitLabAccess.BROKERED_GITHUB.value
    )

    def arm(provider: str, host: str = GITHUB_HOST, **overrides):
        seams.store.get_active.return_value = _github_lease(provider, host, **overrides)
        return broker

    return arm


def _minted_with(broker, provider: str):
    """The client the broker was handed to reach the GitHub API."""
    if provider == 'github':
        return broker.mint.call_args.args[0]
    return broker.user_token.call_args.kwargs['client']


def _git_auth(provider: str) -> str:
    raw = base64.b64encode(f'x-access-token:{TOKENS[provider]}'.encode()).decode()
    return f'Basic {raw}'


async def _discover(client, service='git-upload-pack'):
    return await client.get(
        f'{PREFIX}/info/refs', params={'service': service}, headers=_basic()
    )


async def _push(client, body=b'0000'):
    return await client.post(
        f'{PREFIX}/git-receive-pack',
        content=body,
        headers={
            **_basic(),
            'content-type': 'application/x-git-receive-pack-request',
        },
    )


# --- unconfigured: unchanged ------------------------------------------------


@FLAVORS
async def test_without_a_setting_github_forwards_as_before(seams, github, provider):
    broker = github(provider)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    [upstream] = seams.upstream.requests
    assert str(upstream.url) == (
        f'https://{GITHUB_HOST}/{REPOSITORY}.git/info/refs?service=git-upload-pack'
    )
    assert upstream.headers['authorization'] == _git_auth(provider)
    assert _minted_with(broker, provider) is gitlab_relay._upstream_client
    assert not egress_base.git_egress_proxy._clients


@FLAVORS
def test_without_a_setting_no_host_rule_is_added(seams, provider):
    client = gitlab_relay._get_forward_client(provider, 'api.github.com')
    assert client is gitlab_relay._upstream_client


# --- configured: the explicit tunnel ----------------------------------------


@FLAVORS
async def test_github_discovery_goes_through_connect(
    seams, github, egress, pki, provider, caplog
):
    caplog.set_level(logging.DEBUG)
    broker = github(provider)
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    assert response.content == b'001e# service=git-upload-pack\n0000'
    [connect] = proxy.connects
    assert connect.line == f'CONNECT {GITHUB_HOST}:443 HTTP/1.1'
    assert 'authorization' not in connect.headers
    assert 'proxy-authorization' not in connect.headers
    [inner] = proxy.provider.requests
    assert inner.line == (
        f'GET /{REPOSITORY}.git/info/refs?service=git-upload-pack HTTP/1.1'
    )
    assert inner.headers['host'] == GITHUB_HOST
    assert inner.headers['authorization'] == _git_auth(provider)
    # No direct or ambient-proxy path, and nothing of the sandbox's lease.
    assert seams.upstream.requests == []
    for secret in (TOKENS[provider], LEASE):
        assert secret not in str(connect.headers)
        assert secret not in caplog.text
    assert LEASE not in str(inner.headers)
    assert '127.0.0.1' not in caplog.text
    assert _minted_with(broker, provider) is gitlab_relay._upstream_client


@FLAVORS
async def test_the_token_is_minted_on_the_api_client_not_the_tunnel(
    seams, github, egress, pki, provider
):
    broker = github(provider)
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 200
    minted_with = _minted_with(broker, provider)
    forward_client = egress_base.git_egress_client(egress_base.TIMEOUT)
    assert minted_with is gitlab_relay._upstream_client
    assert minted_with is not forward_client
    # Only the Git request crossed the tunnel.
    assert [r.line.split(' ')[1] for r in proxy.provider.requests] == [
        f'/{REPOSITORY}.git/info/refs?service=git-upload-pack'
    ]


@FLAVORS
async def test_a_github_push_streams_through_the_tunnel(
    seams, github, egress, pki, provider
):
    github(provider)
    proxy = await egress(cert_files=pki.github, body=b'000eunpack ok\n0000')
    body = b'0000PACK' + bytes(range(256)) * 8192
    async with _client() as client:
        response = await _push(client, body)

    assert response.status_code == 200
    assert response.content == b'000eunpack ok\n0000'
    [inner] = proxy.provider.requests
    assert inner.line == f'POST /{REPOSITORY}.git/git-receive-pack HTTP/1.1'
    assert inner.body == body
    assert seams.upstream.requests == []


@FLAVORS
async def test_an_upstream_auth_failure_never_prompts_the_sandbox(
    seams, github, egress, pki, provider
):
    github(provider)
    await egress(cert_files=pki.github, status='401 Unauthorized', body=b'')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert 'www-authenticate' not in response.headers


# --- configured: fail closed, no fallback ------------------------------------


@FLAVORS
async def test_a_misconfigured_egress_proxy_refuses_github(
    seams, github, monkeypatch, provider
):
    broker = github(provider)
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', '')
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 503
    broker.connection.assert_not_awaited()
    broker.mint.assert_not_awaited()
    broker.user_token.assert_not_awaited()
    assert seams.upstream.requests == []


@FLAVORS
async def test_an_unreachable_egress_proxy_fails_closed_for_github(
    seams, github, monkeypatch, provider
):
    import asyncio

    github(provider)
    listener = await asyncio.start_server(lambda r, w: None, '127.0.0.1', 0)
    port = listener.sockets[0].getsockname()[1]
    listener.close()
    await listener.wait_closed()
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', f'http://127.0.0.1:{port}')
    try:
        async with _client() as client:
            response = await _push(client)
    finally:
        await egress_base.git_egress_proxy.aclose_git_egress_clients()

    assert response.status_code == 502
    assert seams.upstream.requests == []


@FLAVORS
async def test_a_refused_tunnel_fails_closed_for_github(
    seams, github, egress, pki, provider
):
    github(provider)
    proxy = await egress(cert_files=pki.github, refuse=True)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 502
    assert len(proxy.connects) == 1
    assert seams.upstream.requests == []


@FLAVORS
async def test_a_github_certificate_outside_the_bundle_is_refused(
    seams, github, egress, pki, provider
):
    github(provider)
    proxy = await egress(cert_files=pki.untrusted)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 502
    assert proxy.provider.requests == []
    assert seams.upstream.requests == []


@FLAVORS
@pytest.mark.parametrize(
    'host',
    ['api.github.com', 'gist.github.com', 'GitHub.com', 'github.com.', 'github.co'],
)
def test_through_the_egress_proxy_github_reaches_exactly_github_com(
    seams, monkeypatch, provider, host
):
    monkeypatch.setenv('GIT_EGRESS_PROXY_URL', 'http://iron.lab.invalid:8080')
    with pytest.raises(RelayDenied) as denied:
        gitlab_relay._get_forward_client(provider, host)
    assert (denied.value.status_code, denied.value.reason) == (403, 'egress_host')


async def test_a_user_lease_for_another_github_host_never_reaches_the_tunnel(
    seams, github, egress, pki
):
    github('github_user', host='api.github.com')
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert proxy.connects == []
    assert seams.upstream.requests == []


# --- the relay's checks still decide first -------------------------------------


@FLAVORS
@pytest.mark.parametrize(
    ('peer', 'pod_uid'), [('10.99.99.99', 'pod-uid-1'), (base.POD_IP, 'other-pod')]
)
async def test_the_live_pod_is_checked_before_any_token_or_tunnel(
    seams, github, egress, pki, provider, peer, pod_uid
):
    broker = github(provider, pod_uid=pod_uid)
    proxy = await egress(cert_files=pki.github)
    async with _client(peer=peer) as client:
        response = await _discover(client)

    assert response.status_code == 403
    broker.mint.assert_not_awaited()
    broker.user_token.assert_not_awaited()
    assert proxy.connects == []


@FLAVORS
async def test_a_read_lease_cannot_push_through_the_tunnel(
    seams, github, egress, pki, provider
):
    broker = github(provider, access='read')
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await _push(client)

    assert response.status_code == 403
    broker.mint.assert_not_awaited()
    broker.user_token.assert_not_awaited()
    assert proxy.connects == []


@FLAVORS
async def test_a_lease_reaches_only_its_repository(
    seams, github, egress, pki, provider
):
    broker = github(provider)
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await client.get(
            f'/api/git-relay/gitlab/p/{REPOSITORY_ID}/octo-org/other.git/info/refs',
            params={'service': 'git-upload-pack'},
            headers=_basic(),
        )

    assert response.status_code == 403
    broker.mint.assert_not_awaited()
    assert proxy.connects == []


async def test_a_refused_mint_never_reaches_the_tunnel(seams, github, egress, pki):
    broker = github('github')
    # Built without its constructor, whose signature the relay does not use.
    refusal = Exception.__new__(gitlab_relay.GitHubBrokerRefusal)
    refusal.reason = 'repository_access'
    refusal.transient = False
    broker.mint.side_effect = refusal
    proxy = await egress(cert_files=pki.github)
    async with _client() as client:
        response = await _discover(client)

    assert response.status_code == 403
    assert proxy.connects == []
    assert seams.upstream.requests == []
