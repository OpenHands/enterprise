"""GitHub App broker boundaries exercised with synthetic credentials and HTTP."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest

from server.github_broker.token_adapter import (
    GitHubBrokerRefusal,
    mint_repository_token,
)
from server.routes import gitlab_relay


def _grant(**overrides: Any) -> dict[str, Any]:
    return {
        'token': 'synthetic-installation-token',
        'expires_at': (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
        'permissions': {'contents': 'read', 'metadata': 'read'},
        'repository_selection': 'selected',
        'repositories': [{'id': 33, 'full_name': 'test-owner/widgets'}],
        **overrides,
    }


async def _mint(client: httpx.AsyncClient):
    with patch(
        'server.github_broker.token_adapter.Auth.AppAuth.create_jwt',
        return_value='synthetic-app-jwt',
    ):
        return await mint_repository_token(
            client,
            app_id=11,
            installation_id=22,
            private_key='synthetic-key',
            repository_id=33,
            repository='test-owner/widgets',
            access='read',
        )


async def test_mint_requests_only_one_repository_and_contents():
    def response(request: httpx.Request) -> httpx.Response:
        assert (
            str(request.url)
            == 'https://api.github.com/app/installations/22/access_tokens'
        )
        assert request.headers['authorization'] == 'Bearer synthetic-app-jwt'
        assert json.loads(request.content) == {
            'repository_ids': [33],
            'permissions': {'contents': 'read'},
        }
        return httpx.Response(201, json=_grant())

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        token = await _mint(client)
    assert token.get_secret_value() == 'synthetic-installation-token'
    assert 'synthetic-installation-token' not in repr(token)


@pytest.mark.parametrize(
    ('status', 'body', 'reason'),
    [
        (201, _grant(permissions={'contents': 'write'}), 'permissions_widened'),
        (201, _grant(repository_selection='all'), 'repository_scope'),
        (
            201,
            _grant(repositories=[{'id': 34, 'full_name': 'test-owner/widgets'}]),
            'repository_scope',
        ),
        (
            201,
            _grant(repositories=[{'id': 33, 'full_name': 'test-owner/renamed'}]),
            'repository_scope',
        ),
        (404, {}, 'mint_status_404'),
        (502, {}, 'mint_status_502'),
    ],
)
async def test_github_refuses_changed_or_invalid_grants(status, body, reason):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(GitHubBrokerRefusal) as exc:
            await _mint(client)
    assert exc.value.reason == reason


def _revocation_recorder(grant: dict[str, Any], revoke: Any):
    calls: list[tuple[str, str, str | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(
            (request.method, str(request.url), request.headers.get('authorization'))
        )
        if request.method == 'POST':
            return httpx.Response(201, json=grant)
        assert request.method == 'DELETE'
        assert str(request.url) == 'https://api.github.com/installation/token'
        if isinstance(revoke, Exception):
            raise revoke
        return httpx.Response(revoke)

    return calls, respond


@pytest.mark.parametrize(
    ('grant', 'reason'),
    [
        (_grant(permissions={'contents': 'write'}), 'permissions_widened'),
        (
            _grant(permissions={'contents': 'read', 'administration': 'write'}),
            'permissions_widened',
        ),
        (_grant(repository_selection='all'), 'repository_scope'),
        (
            _grant(
                repositories=[
                    {'id': 33, 'full_name': 'test-owner/widgets'},
                    {'id': 34, 'full_name': 'test-owner/other'},
                ]
            ),
            'repository_scope',
        ),
        (
            _grant(repositories=[{'id': 34, 'full_name': 'test-owner/other'}]),
            'repository_scope',
        ),
        (_grant(expires_at='not-a-time'), 'mint_malformed'),
    ],
)
@pytest.mark.parametrize(
    'revoke',
    [204, 500, httpx.ConnectError('synthetic outage'), RuntimeError('unexpected')],
    ids=['revoked', 'revoke-500', 'revoke-unreachable', 'revoke-raises'],
)
async def test_a_refused_grant_is_revoked_and_stays_refused(
    grant, reason, revoke, caplog
):
    calls, respond = _revocation_recorder(grant, revoke)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(GitHubBrokerRefusal) as exc:
            await _mint(client)

    assert exc.value.reason == reason
    assert exc.value.transient is False
    assert calls == [
        (
            'POST',
            'https://api.github.com/app/installations/22/access_tokens',
            'Bearer synthetic-app-jwt',
        ),
        (
            'DELETE',
            'https://api.github.com/installation/token',
            'Bearer synthetic-installation-token',
        ),
    ]
    assert 'synthetic-installation-token' not in str(exc.value)
    assert 'synthetic-installation-token' not in repr(exc.value)
    assert exc.value.__cause__ is None
    assert 'synthetic-installation-token' not in caplog.text


@pytest.mark.parametrize(
    'body',
    [
        _grant(token=''),
        _grant(token=None),
        {key: value for key, value in _grant().items() if key != 'token'},
        ['not', 'an', 'object'],
    ],
)
async def test_a_grant_without_a_usable_token_is_refused_without_revocation(body):
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(201, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(GitHubBrokerRefusal) as exc:
            await _mint(client)
    assert exc.value.reason == 'mint_malformed'
    assert calls == ['POST']


async def test_an_accepted_grant_is_not_revoked_by_the_mint():
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(201, json=_grant())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        token = await _mint(client)
    assert token.get_secret_value() == 'synthetic-installation-token'
    assert calls == ['POST']


async def test_relay_refusal_after_mint_is_denied_after_revocation(monkeypatch):
    version = datetime.now(UTC)
    lease = SimpleNamespace(
        org_id=uuid4(),
        user_id=uuid4(),
        gitlab_host='github.com',
        github_app_id=11,
        github_installation_id=22,
        github_connection_version=version,
        project_id=33,
        project_path='test-owner/widgets',
        access='read',
    )
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(lease.org_id))
    monkeypatch.setattr(
        'server.services.secret_lookup_service.is_active_org_member',
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        gitlab_relay,
        'load_github_connection',
        AsyncMock(
            return_value=SimpleNamespace(
                updated_at=version, credentials={'private_key': 'synthetic-key'}
            )
        ),
    )
    calls, respond = _revocation_recorder(_grant(repository_selection='all'), 503)
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(gitlab_relay, '_get_upstream_client', lambda: client)

    with patch(
        'server.github_broker.token_adapter.Auth.AppAuth.create_jwt',
        return_value='synthetic-app-jwt',
    ):
        with pytest.raises(gitlab_relay.RelayDenied) as exc:
            await gitlab_relay._resolve_github_token(lease)
    await client.aclose()

    assert exc.value.reason == 'github_repository_scope'
    assert exc.value.status_code == 403
    assert [method for method, _, _ in calls] == ['POST', 'DELETE']


async def test_changed_connection_version_refuses_lease_before_mint(monkeypatch):
    version = datetime.now(UTC)
    lease = SimpleNamespace(
        org_id=uuid4(),
        user_id=uuid4(),
        gitlab_host='github.com',
        github_app_id=11,
        github_installation_id=22,
        github_connection_version=version,
        project_id=33,
        project_path='test-owner/widgets',
        access='read',
    )
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(lease.org_id))
    monkeypatch.setattr(
        'server.services.secret_lookup_service.is_active_org_member',
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        gitlab_relay,
        'load_github_connection',
        AsyncMock(
            return_value=SimpleNamespace(updated_at=version + timedelta(seconds=1))
        ),
    )
    mint = AsyncMock()
    monkeypatch.setattr(gitlab_relay, 'mint_repository_token', mint)

    with pytest.raises(gitlab_relay.RelayDenied) as exc:
        await gitlab_relay._resolve_github_token(lease)

    assert exc.value.reason == 'github_connection_changed'
    mint.assert_not_awaited()


async def test_launch_intent_must_match_requested_repository_and_access(monkeypatch):
    from openhands.app_server.app_conversation.app_conversation_models import (
        AppConversationStartRequest,
        BrokeredAutomationStart,
        ConversationTrigger,
        GitHubBrokerRequest,
    )
    from openhands.app_server.integrations.service_types import ProviderType
    from server.github_broker import launch
    from server.gitlab_relay.launch import GitLabBrokerError

    org_id = uuid4()
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(org_id))
    monkeypatch.setenv('GITLAB_RELAY_BASE_URL', 'https://relay.example.test')
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setattr(
        launch, 'runtime_declares_pod_identity', AsyncMock(return_value=True)
    )
    connection = AsyncMock()
    monkeypatch.setattr(launch, 'load_github_connection', connection)
    intent = BrokeredAutomationStart(
        run_id=uuid4(),
        project_id=33,
        host='github.com',
        provider='github',
        app_id=11,
        installation_id=22,
        github_repository='test-owner/widgets',
        github_access='read',
    )
    request = AppConversationStartRequest(
        trigger=ConversationTrigger.AUTOMATION,
        git_provider=ProviderType.GITHUB,
        selected_repository='test-owner/widgets',
        github_broker=GitHubBrokerRequest(
            repository='test-owner/widgets', access='read_write'
        ),
    )
    with pytest.raises(GitLabBrokerError) as exc:
        await launch.plan_github_brokered_automation(
            request, AsyncMock(), org_id, intent
        )
    assert exc.value.code == 'github_broker_scope'
    connection.assert_not_awaited()


def _launch_inputs():
    from openhands.app_server.app_conversation.app_conversation_models import (
        AppConversationStartRequest,
        BrokeredAutomationStart,
        ConversationTrigger,
        GitHubBrokerRequest,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    intent = BrokeredAutomationStart(
        run_id=uuid4(),
        project_id=33,
        host='github.com',
        provider='github',
        app_id=11,
        installation_id=22,
        github_repository='test-owner/widgets',
        github_access='read',
    )
    request = AppConversationStartRequest(
        trigger=ConversationTrigger.AUTOMATION,
        git_provider=ProviderType.GITHUB,
        selected_repository='test-owner/widgets',
        github_broker=GitHubBrokerRequest(
            repository='test-owner/widgets', access='read'
        ),
    )
    return request, intent


@pytest.fixture
def launch_ready(monkeypatch):
    from server.github_broker import launch

    org_id = uuid4()
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(org_id))
    monkeypatch.setenv('GITLAB_RELAY_BASE_URL', 'https://relay.example.test')
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setattr(
        launch, 'runtime_declares_pod_identity', AsyncMock(return_value=True)
    )
    connection = AsyncMock(
        return_value=SimpleNamespace(
            updated_at=datetime.now(UTC), credentials={'private_key': 'synthetic-key'}
        )
    )
    monkeypatch.setattr(launch, 'load_github_connection', connection)
    return SimpleNamespace(launch=launch, org_id=org_id, connection=connection)


def _patch_launch_client(monkeypatch, launch, respond):
    real = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs == {'timeout': 10, 'follow_redirects': False}
        return real(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(launch.httpx, 'AsyncClient', client)


@pytest.mark.parametrize('revoke', [204, 500, httpx.ConnectError('synthetic outage')])
async def test_launch_preflight_refuses_a_widened_grant_after_revoking_it(
    monkeypatch, launch_ready, revoke
):
    from server.gitlab_relay.launch import GitLabBrokerError

    calls, respond = _revocation_recorder(
        _grant(permissions={'contents': 'write', 'metadata': 'read'}), revoke
    )
    _patch_launch_client(monkeypatch, launch_ready.launch, respond)
    context = AsyncMock()
    context.get_user_id.return_value = str(uuid4())
    request, intent = _launch_inputs()

    with patch(
        'server.github_broker.token_adapter.Auth.AppAuth.create_jwt',
        return_value='synthetic-app-jwt',
    ):
        with pytest.raises(GitLabBrokerError) as exc:
            await launch_ready.launch.plan_github_brokered_automation(
                request, context, launch_ready.org_id, intent
            )

    assert exc.value.status_code == 409
    assert exc.value.code == 'github_broker_permissions_widened'
    assert 'synthetic-installation-token' not in exc.value.message
    assert [method for method, _, _ in calls] == ['POST', 'DELETE']


async def test_launch_preflight_success_revokes_the_probe_once(
    monkeypatch, launch_ready
):
    calls, respond = _revocation_recorder(_grant(), 204)
    _patch_launch_client(monkeypatch, launch_ready.launch, respond)
    context = AsyncMock()
    context.get_user_id.return_value = str(uuid4())
    request, intent = _launch_inputs()

    with patch(
        'server.github_broker.token_adapter.Auth.AppAuth.create_jwt',
        return_value='synthetic-app-jwt',
    ):
        scope = await launch_ready.launch.plan_github_brokered_automation(
            request, context, launch_ready.org_id, intent
        )

    assert [method for method, _, _ in calls] == ['POST', 'DELETE']
    assert calls[1][2] == 'Bearer synthetic-installation-token'
    assert scope.project_path == 'test-owner/widgets'
    assert scope.project_id == 33
    assert scope.access == 'read'
    assert 'synthetic-installation-token' not in repr(scope)


@pytest.mark.parametrize('setting', ['off', 'unset', 'other-org', 'empty-list'])
async def test_launch_is_refused_unless_enabled_for_this_org(
    monkeypatch, launch_ready, setting
):
    from server.gitlab_relay.launch import GitLabBrokerError

    if setting == 'off':
        monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'false')
    elif setting == 'unset':
        monkeypatch.delenv('GITHUB_BROKER_ENABLED')
    elif setting == 'other-org':
        monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(uuid4()))
    else:
        monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', '')
    request, intent = _launch_inputs()

    with pytest.raises(GitLabBrokerError) as exc:
        await launch_ready.launch.plan_github_brokered_automation(
            request, AsyncMock(), launch_ready.org_id, intent
        )
    assert exc.value.status_code == 503
    assert exc.value.code == 'github_broker_unavailable'
    launch_ready.connection.assert_not_awaited()


@pytest.mark.parametrize('enabled', ['true', '1'])
def test_broker_toggle_accepts_true_and_one(monkeypatch, enabled):
    from server.github_broker.config import (
        github_broker_allowed_for_org,
        is_github_broker_enabled,
    )

    org_id = uuid4()
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', enabled)
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', f' {uuid4()} , {org_id} ')
    assert is_github_broker_enabled()
    assert github_broker_allowed_for_org(org_id)
    assert not github_broker_allowed_for_org(None)


@pytest.mark.parametrize('setting', ['off', 'other-org'])
async def test_relay_refuses_before_mint_unless_enabled_for_the_org(
    monkeypatch, setting
):
    lease = SimpleNamespace(org_id=uuid4())
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'false' if setting == 'off' else '1')
    monkeypatch.setenv(
        'GITHUB_BROKER_ORG_IDS',
        str(lease.org_id) if setting == 'off' else str(uuid4()),
    )
    mint = AsyncMock()
    monkeypatch.setattr(gitlab_relay, 'mint_repository_token', mint)

    with pytest.raises(gitlab_relay.RelayDenied) as exc:
        await gitlab_relay._resolve_github_token(lease)  # type: ignore[arg-type]
    assert exc.value.reason == 'org_not_enabled'
    mint.assert_not_awaited()


async def test_github_broker_withholds_custom_secrets_with_any_name(monkeypatch):
    from server.gitlab_relay import policy

    names = {'SAVED_FOR_JOB', 'GITHUB_TOKEN2', 'GITLAB_TOKEN'}
    monkeypatch.setattr(
        policy, 'github_suppressed_for_sandbox', AsyncMock(return_value=True)
    )
    assert (
        await policy.withheld_sandbox_secret_names('synthetic-sandbox', names) == names
    )


async def test_custom_secrets_fail_closed_if_required_sandbox_row_is_missing(
    monkeypatch,
):
    from server.gitlab_relay import policy

    monkeypatch.setattr(
        gitlab_relay.GitLabRelayLeaseStore,
        'get_sandbox_record',
        AsyncMock(return_value=None),
    )
    assert await policy.withheld_sandbox_secret_names(
        'synthetic-sandbox', {'SAVED_FOR_JOB'}, require_record=True
    ) == {'SAVED_FOR_JOB'}
