"""The relay for an interactive member's brokered GitHub.com lease (beta).

Driven through the dedicated relay listener with a fixed socket peer, as in
``test_gitlab_relay.py``. The lease store and the Runtime API pod lookup are
replaced at the relay's seams, the member's link and token at the broker's.
GitHub, its API and Git Smart HTTP, is the synthetic
``tests.unit.fake_github_app``.
"""

import base64
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from server.github_broker import interactive
from server.github_broker.interactive import GitHubUserAccessRefusal, LinkedGitHubUser
from server.gitlab_relay.asgi import create_app
from server.gitlab_relay.runtime_identity import PodIdentity
from server.routes import gitlab_relay
from storage.gitlab_relay_lease import GitLabRelayLease
from tests.unit.fake_github_app import (
    APP_ID,
    CLIENT_ID,
    CLIENT_SECRET,
    GITHUB_USER_ID,
    INSTALLATION_ID,
    REPOSITORY,
    REPOSITORY_ID,
    USER_TOKEN,
    FakeGitHub,
)

LEASE = 'opaque-lease-value'
POD_IP = '10.20.30.40'
PREFIX = f'/api/git-relay/gitlab/p/{REPOSITORY_ID}/{REPOSITORY}.git'
OWNER = uuid.uuid4()
ORG = uuid.uuid4()
PROVIDER_ID = 31
LINK_VERSION = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _lease(access='read_write', **overrides):
    values = dict(
        id=uuid.uuid4(),
        lease_digest='d' * 64,
        user_id=OWNER,
        org_id=ORG,
        conversation_id=uuid.uuid4(),
        sandbox_id='sb-1',
        git_provider_id=PROVIDER_ID,
        gitlab_host='github.com',
        project_id=REPOSITORY_ID,
        project_path=REPOSITORY,
        access=access,
        provider='github_user',
        github_app_id=APP_ID,
        github_installation_id=INSTALLATION_ID,
        github_connection_version=LINK_VERSION,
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
        gitlab_access=SandboxGitLabAccess.BROKERED_GITHUB.value,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _basic(password=LEASE, user='openhands-relay'):
    raw = base64.b64encode(f'{user}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


@pytest.fixture
def interactive_beta_on(monkeypatch):
    for name in ('GITLAB_RELAY_ENABLED', 'GITHUB_BROKER_ENABLED'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', str(ORG))
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_APP_ID', str(APP_ID))
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_PROVIDER_ID', str(PROVIDER_ID))


@pytest.fixture
def seams(interactive_beta_on, monkeypatch):
    store = SimpleNamespace(
        get_active=AsyncMock(return_value=_lease()),
        get_sandbox_record=AsyncMock(return_value=_record()),
    )
    pod = AsyncMock(
        return_value=PodIdentity(sandbox_id='sb-1', pod_uid='pod-uid-1', pod_ip=POD_IP)
    )
    github = FakeGitHub()
    monkeypatch.setattr(gitlab_relay, 'GitLabRelayLeaseStore', store)
    monkeypatch.setattr(gitlab_relay, 'lookup_pod_identity', pod)
    monkeypatch.setattr(
        gitlab_relay,
        '_upstream_client',
        httpx.AsyncClient(transport=github.transport()),
    )
    load = AsyncMock(
        return_value=LinkedGitHubUser(
            provider=SimpleNamespace(id=PROVIDER_ID),
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            github_user_id=GITHUB_USER_ID,
            link_version=LINK_VERSION,
        )
    )
    token = AsyncMock(return_value=USER_TOKEN)
    member = AsyncMock(return_value=True)
    monkeypatch.setattr(interactive, 'load_linked_github_user', load)
    monkeypatch.setattr(interactive, 'current_user_token', token)
    monkeypatch.setattr(
        'server.services.secret_lookup_service.is_active_org_member', member
    )
    # Neither other provider's credential is ever resolved for this lease.
    monkeypatch.setattr(
        gitlab_relay,
        '_resolve_gitlab_token',
        AsyncMock(side_effect=AssertionError('GitLab token')),
    )
    monkeypatch.setattr(
        gitlab_relay,
        '_resolve_github_token',
        AsyncMock(side_effect=AssertionError('installation token')),
    )
    return SimpleNamespace(
        store=store, pod=pod, github=github, load=load, token=token, member=member
    )


def _client(peer=POD_IP):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(), client=(peer, 51000)),
        base_url='https://relay.internal',
    )


async def _discover(service='git-upload-pack'):
    async with _client() as client:
        return await client.get(
            f'{PREFIX}/info/refs', params={'service': service}, headers=_basic()
        )


async def _push(body=b'0000'):
    async with _client() as client:
        return await client.post(
            f'{PREFIX}/git-receive-pack',
            content=body,
            headers={
                **_basic(),
                'content-type': 'application/x-git-receive-pack-request',
            },
        )


def _expected_basic() -> str:
    raw = base64.b64encode(f'x-access-token:{USER_TOKEN}'.encode()).decode()
    return f'Basic {raw}'


# --- read and write -----------------------------------------------------------


async def test_a_read_reaches_github_com_with_the_members_token(seams):
    response = await _discover()

    assert response.status_code == 200
    assert response.content == b'001e# service=git-upload-pack\n0000'
    assert 'set-cookie' not in response.headers
    [git] = seams.github.git_requests()
    assert str(git.url) == (
        f'https://github.com/{REPOSITORY}.git/info/refs?service=git-upload-pack'
    )
    assert git.headers['authorization'] == _expected_basic()
    assert LEASE not in str(git.headers)
    # Checked against GitHub's API before forwarding: token, repository by
    # id, the App installation. Nothing else is contacted.
    assert {r.url.host for r in seams.github.requests} == {
        'api.github.com',
        'github.com',
    }
    paths = [r.url.path for r in seams.github.api_requests()]
    assert paths == [
        f'/applications/{CLIENT_ID}/token',
        f'/repositories/{REPOSITORY_ID}',
        '/user/installations',
    ]
    seams.member.assert_awaited_once_with(str(OWNER), ORG)
    seams.pod.assert_awaited_once_with('sb-1')


async def test_a_write_is_streamed_to_github_com(seams):
    body = b'0077' + b'a' * 40 + b' ' + b'b' * 40 + b' refs/heads/main\x00\n0000PACK'

    response = await _push(body)

    assert response.status_code == 200
    [git] = seams.github.git_requests()
    assert str(git.url) == f'https://github.com/{REPOSITORY}.git/git-receive-pack'
    assert git.headers['authorization'] == _expected_basic()
    assert seams.github.bodies[-1] == body


async def test_every_request_is_decided_again(seams):
    assert (await _discover()).status_code == 200
    seams.github.push = False

    assert (await _discover('git-receive-pack')).status_code == 403
    assert (await _discover()).status_code == 200
    assert len(seams.github.git_requests()) == 2


# --- read-only ------------------------------------------------------------------


@pytest.mark.parametrize('operation', ['discover', 'push'])
async def test_a_read_only_lease_cannot_push(seams, operation):
    seams.store.get_active.return_value = _lease(access='read')

    if operation == 'discover':
        response = await _discover('git-receive-pack')
    else:
        response = await _push()

    assert response.status_code == 403
    assert seams.github.requests == []
    seams.token.assert_not_awaited()


@pytest.mark.parametrize(
    'github_state',
    [{'push': False}, {'installation_contents': 'read'}],
)
async def test_a_push_github_no_longer_allows_is_refused(seams, github_state):
    for name, value in github_state.items():
        setattr(seams.github, name, value)

    response = await _push()

    assert response.status_code == 403
    assert seams.github.git_requests() == []


# --- missing or revoked access -----------------------------------------------------


@pytest.mark.parametrize(
    ('refusal', 'status'),
    [
        (GitHubUserAccessRefusal('not_linked'), 403),
        (GitHubUserAccessRefusal('no_token'), 403),
        (GitHubUserAccessRefusal('reconnect'), 403),
        (GitHubUserAccessRefusal('token_refresh', transient=True), 503),
    ],
)
async def test_an_unlinked_or_disconnected_member_is_refused(seams, refusal, status):
    seams.token.side_effect = refusal

    response = await _discover()

    assert response.status_code == status
    assert seams.github.requests == []


async def test_a_token_revoked_on_github_is_refused(seams):
    seams.github.token = 'ghu_issued_after_revocation'

    response = await _discover()

    assert response.status_code == 403
    assert seams.github.git_requests() == []


@pytest.mark.parametrize(
    'github_state',
    [
        {'repository_status': 404},
        {'private': False},
        {'full_name': 'synthetic-org/renamed'},
        {'token_user_id': GITHUB_USER_ID + 1},
        {'installation_app_id': APP_ID + 9},
        {'installation_suspended': True},
    ],
)
async def test_lost_repository_or_app_access_is_refused(seams, github_state):
    for name, value in github_state.items():
        setattr(seams.github, name, value)

    response = await _discover()

    assert response.status_code == 403
    assert seams.github.git_requests() == []


async def test_a_relinked_github_account_is_refused(seams):
    seams.store.get_active.return_value = _lease(
        github_connection_version=LINK_VERSION - timedelta(days=2)
    )

    assert (await _discover()).status_code == 403
    seams.token.assert_not_awaited()


async def test_a_member_who_left_the_org_is_refused(seams):
    seams.member.return_value = False

    assert (await _discover()).status_code == 403
    seams.token.assert_not_awaited()
    assert seams.github.requests == []


async def test_github_unavailable_is_503_and_nothing_is_forwarded(seams):
    seams.github.api_status = 502

    assert (await _discover()).status_code == 503
    assert seams.github.git_requests() == []


# --- cancellation and retirement --------------------------------------------------


async def test_a_revoked_or_expired_lease_is_refused(seams):
    # A cancelled or deleted conversation's sandbox, or one whose pod changed,
    # has no active lease: the store answers none.
    seams.store.get_active.return_value = None

    assert (await _discover()).status_code == 403
    seams.load.assert_not_awaited()
    assert seams.github.requests == []


@pytest.mark.parametrize(
    'record',
    [
        None,
        _record(gitlab_access=SandboxGitLabAccess.BROKERED.value),
        _record(gitlab_access=SandboxGitLabAccess.DIRECT.value),
        _record(created_by_user_id=str(uuid.uuid4())),
        _record(credential_org_id=uuid.uuid4()),
    ],
)
async def test_a_retired_or_foreign_sandbox_is_refused(seams, record):
    seams.store.get_sandbox_record.return_value = record

    assert (await _discover()).status_code == 403
    assert seams.github.requests == []


async def test_a_resumed_sandbox_pod_is_refused(seams):
    seams.pod.return_value = PodIdentity(
        sandbox_id='sb-1', pod_uid='pod-uid-2', pod_ip=POD_IP
    )

    assert (await _discover()).status_code == 403
    assert seams.github.requests == []


async def test_another_peer_is_refused(seams):
    async with _client(peer='10.20.30.41') as client:
        response = await client.get(
            f'{PREFIX}/info/refs',
            params={'service': 'git-upload-pack'},
            headers=_basic(),
        )

    assert response.status_code == 403
    assert seams.github.requests == []


# --- beta off ---------------------------------------------------------------------


async def test_with_every_broker_off_the_relay_serves_nothing(seams, monkeypatch):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', 'false')

    assert (await _discover()).status_code == 404
    seams.store.get_active.assert_not_awaited()


@pytest.mark.parametrize(
    'env',
    [
        # The interactive switch off while another broker keeps the relay up.
        {'GITHUB_INTERACTIVE_BROKER_ENABLED': '0', 'GITLAB_RELAY_ENABLED': '1'},
        {'GITHUB_INTERACTIVE_BROKER_ENABLED': '0', 'GITHUB_BROKER_ENABLED': '1'},
        {'GITHUB_INTERACTIVE_BROKER_ORG_IDS': str(uuid.uuid4())},
        {'GITHUB_INTERACTIVE_BROKER_PROVIDER_ID': str(PROVIDER_ID + 1)},
        {'GITHUB_INTERACTIVE_BROKER_APP_ID': str(APP_ID + 1)},
    ],
)
async def test_an_interactive_lease_needs_the_interactive_beta(seams, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert (await _discover()).status_code == 403
    assert seams.github.requests == []


# --- automation leases are unchanged ------------------------------------------------


async def test_an_automation_lease_still_uses_its_installation_token(
    seams, monkeypatch
):
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    installation_token = AsyncMock(return_value='ghs_synthetic_installation')
    monkeypatch.setattr(gitlab_relay, '_resolve_github_token', installation_token)
    seams.store.get_active.return_value = _lease(
        provider='github', git_provider_id=None
    )

    response = await _discover()

    assert response.status_code == 200
    installation_token.assert_awaited_once()
    seams.load.assert_not_awaited()
    [git] = seams.github.git_requests()
    raw = base64.b64encode(b'x-access-token:ghs_synthetic_installation').decode()
    assert git.headers['authorization'] == f'Basic {raw}'
