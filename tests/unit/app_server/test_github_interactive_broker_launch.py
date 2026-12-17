"""Launching a fresh interactive conversation with brokered GitHub.com access
(beta), through the start route and the service's start flow.

The member's link and token are replaced at the broker's seams and GitHub is
the synthetic ``tests.unit.fake_github_app``. The start flow is followed up to
the first step after planning (resolving the member's settings), so a refusal
is shown to happen before any sandbox is allocated.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from openhands.app_server.app_conversation.app_conversation_models import (
    AdditionalRepositoryRequest,
    AppConversationStartRequest,
    AppConversationStartTask,
    ConversationTrigger,
    GitHubBrokerRequest,
    GitLabBrokerRequest,
    SandboxWorkspace,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    start_app_conversation,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
    LiveStatusAppConversationService,
)
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from openhands.app_server.user.user_context import UserContext
from server.github_broker import interactive
from server.github_broker.interactive import (
    GitHubUserAccessRefusal,
    GitHubUserScope,
    LinkedGitHubUser,
)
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

ORG = uuid.uuid4()
USER = uuid.uuid4()
PROVIDER_ID = 31
LINK_VERSION = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
RELAY_BASE = 'https://relay.internal/api/git-relay/gitlab'
_SERVICE_MODULE = (
    'openhands.app_server.app_conversation.live_status_app_conversation_service'
)


class _PlanningDone(Exception):
    """Raised by the first step after planning: nothing was allocated yet."""


@pytest.fixture
def beta_on(monkeypatch):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', str(ORG))
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_APP_ID', str(APP_ID))
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_PROVIDER_ID', str(PROVIDER_ID))
    monkeypatch.setenv('GITLAB_RELAY_BASE_URL', RELAY_BASE)
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setattr(
        interactive, 'runtime_declares_pod_identity', AsyncMock(return_value=True)
    )


@pytest.fixture
def beta_off(monkeypatch):
    for name in (
        'GITHUB_INTERACTIVE_BROKER_ENABLED',
        'GITHUB_INTERACTIVE_BROKER_ORG_IDS',
        'GITHUB_BROKER_ENABLED',
        'GITLAB_RELAY_ENABLED',
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(
        interactive,
        '_launch_client',
        lambda: httpx.AsyncClient(transport=fake.transport()),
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
    monkeypatch.setattr(interactive, 'load_linked_github_user', load)
    monkeypatch.setattr(
        interactive, 'current_user_token', AsyncMock(return_value=USER_TOKEN)
    )
    return SimpleNamespace(fake=fake, load=load)


@pytest.fixture
def planned(monkeypatch):
    """Record what interactive planning returned."""
    results: list[GitHubUserScope] = []
    real = interactive.plan_interactive_github_launch

    async def _spy(*args, **kwargs):
        results.append(await real(*args, **kwargs))
        return results[-1]

    monkeypatch.setattr(interactive, 'plan_interactive_github_launch', _spy)
    return results


def _brokered_request(**overrides) -> AppConversationStartRequest:
    values = dict(
        selected_repository=REPOSITORY,
        github_broker=GitHubBrokerRequest(repository=REPOSITORY, access='read_write'),
    )
    values.update(overrides)
    return AppConversationStartRequest(**values)


def _service() -> LiveStatusAppConversationService:
    user_context = Mock(spec=UserContext)
    user_context.user_auth = Mock()
    user_context.get_user_id = AsyncMock(return_value=str(USER))
    user_context.get_user_info = AsyncMock(side_effect=_PlanningDone())
    user_context.suppress_github_broker_credentials = Mock()
    sandbox_service = Mock()
    sandbox_service.start_sandbox = AsyncMock(side_effect=AssertionError('started'))
    service = LiveStatusAppConversationService(
        init_git_in_empty_workspace=True,
        user_context=user_context,
        app_conversation_info_service=Mock(),
        app_conversation_start_task_service=Mock(),
        event_callback_service=Mock(),
        event_service=Mock(),
        sandbox_service=sandbox_service,
        sandbox_spec_service=Mock(),
        jwt_service=Mock(),
        pending_message_service=Mock(),
        sandbox_startup_timeout=30,
        sandbox_startup_poll_frequency=1,
        max_num_conversations_per_sandbox=20,
        httpx_client=Mock(),
        web_url='https://test.example.com',
        openhands_provider_base_url='https://provider.example.com',
        access_token_hard_timeout=None,
        app_mode='test',
    )
    service._select_git_providers = AsyncMock()
    service._plan_gitlab_access = AsyncMock(side_effect=AssertionError('GitLab'))
    return service


async def _start(service, request):
    with (
        patch('server.licensing.limits.require_can_start_conversation', AsyncMock()),
        patch(
            f'{_SERVICE_MODULE}.get_credential_org_id',
            AsyncMock(return_value=ORG),
        ),
    ):
        async for _ in service._start_app_conversation(request):
            pass


# --- the service's start flow ----------------------------------------------------


async def test_a_fresh_interactive_start_is_planned_before_anything_is_allocated(
    beta_on, github, planned
):
    service = _service()
    request = _brokered_request()

    with pytest.raises(_PlanningDone):
        await _start(service, request)

    [scope] = planned
    assert scope.provider == 'github_user'
    assert (scope.project_id, scope.project_path) == (REPOSITORY_ID, REPOSITORY)
    assert scope.access == 'read_write'
    assert scope.git_provider_id == PROVIDER_ID
    assert scope.github_installation_id == INSTALLATION_ID
    assert request.trigger == ConversationTrigger.GUI
    assert request.git_provider == ProviderType.GITHUB
    service.user_context.suppress_github_broker_credentials.assert_called_once_with()
    # The member's own provider selection and the GitLab planning are skipped.
    service._select_git_providers.assert_not_awaited()
    service._plan_gitlab_access.assert_not_awaited()
    service.sandbox_service.start_sandbox.assert_not_awaited()


async def test_a_read_start_needs_only_read_access(beta_on, github, planned):
    github.fake.push = False
    github.fake.installation_contents = 'read'
    request = _brokered_request(
        github_broker=GitHubBrokerRequest(repository=REPOSITORY, access='read')
    )

    with pytest.raises(_PlanningDone):
        await _start(_service(), request)

    assert planned[0].access == 'read'


async def test_with_the_beta_off_a_brokered_start_is_refused(beta_off, github):
    service = _service()

    with pytest.raises(HTTPException) as refused:
        await _start(service, _brokered_request())

    assert refused.value.status_code == 503
    assert refused.value.detail['code'] == 'github_broker_unavailable'
    github.load.assert_not_awaited()
    service.user_context.suppress_github_broker_credentials.assert_not_called()
    service.user_context.get_user_info.assert_not_awaited()


async def test_with_the_beta_off_an_ordinary_start_is_unchanged(beta_off, github):
    service = _service()
    service._plan_gitlab_access = AsyncMock(return_value=None)

    with pytest.raises(_PlanningDone):
        await _start(
            service,
            AppConversationStartRequest(
                selected_repository=REPOSITORY, git_provider=ProviderType.GITHUB
            ),
        )

    service._select_git_providers.assert_awaited_once()
    github.load.assert_not_awaited()
    service.user_context.suppress_github_broker_credentials.assert_not_called()


async def test_with_the_beta_on_an_ordinary_start_is_unchanged(beta_on, github):
    service = _service()
    service._plan_gitlab_access = AsyncMock(return_value=None)

    with pytest.raises(_PlanningDone):
        await _start(service, AppConversationStartRequest())

    service._select_git_providers.assert_awaited_once()
    github.load.assert_not_awaited()


@pytest.mark.parametrize(
    'overrides',
    [
        {'sandbox_id': 'sb-existing'},
        {
            'additional_repositories': [
                AdditionalRepositoryRequest(
                    repository='synthetic-org/second',
                    git_provider=ProviderType.GITHUB,
                )
            ]
        },
        {'trigger': ConversationTrigger.RESOLVER},
        {'selected_repository': 'synthetic-org/other'},
        {'git_provider': ProviderType.GITLAB},
    ],
)
async def test_reuse_and_extra_repositories_are_refused(beta_on, github, overrides):
    service = _service()

    with pytest.raises(HTTPException) as refused:
        await _start(service, _brokered_request(**overrides))

    assert refused.value.status_code == 400
    assert refused.value.detail['code'] == 'github_broker_scope'
    github.load.assert_not_awaited()


async def test_a_start_from_an_existing_conversation_is_refused(beta_on, github):
    service = _service()
    service.app_conversation_info_service.get_app_conversation_info = AsyncMock(
        return_value=SimpleNamespace(
            sandbox_id='sb-of-the-source',
            selected_repository=REPOSITORY,
            selected_branch=None,
            git_provider=ProviderType.GITHUB,
            git_provider_id=None,
            additional_repositories=[],
        )
    )

    with pytest.raises(HTTPException) as refused:
        await _start(
            service,
            _brokered_request(
                source_conversation_id=uuid.uuid4(),
                sandbox_workspace=SandboxWorkspace.SAME,
            ),
        )

    assert refused.value.status_code == 400
    assert refused.value.detail['code'] == 'github_broker_scope'
    github.load.assert_not_awaited()


@pytest.mark.parametrize(
    ('refusal', 'status', 'code'),
    [
        (GitHubUserAccessRefusal('not_linked'), 403, 'github_broker_not_linked'),
        (GitHubUserAccessRefusal('no_token'), 403, 'github_broker_no_token'),
        (GitHubUserAccessRefusal('reconnect'), 403, 'github_broker_reconnect'),
    ],
)
async def test_a_missing_or_revoked_link_is_refused(
    beta_on, github, refusal, status, code
):
    github.load.side_effect = refusal
    service = _service()

    with pytest.raises(HTTPException) as refused:
        await _start(service, _brokered_request())

    assert refused.value.status_code == status
    assert refused.value.detail['code'] == code
    service.user_context.suppress_github_broker_credentials.assert_not_called()
    service.user_context.get_user_info.assert_not_awaited()


async def test_a_read_write_start_without_push_is_refused(beta_on, github):
    github.fake.push = False

    with pytest.raises(HTTPException) as refused:
        await _start(_service(), _brokered_request())

    assert refused.value.status_code == 403
    assert refused.value.detail['code'] == 'github_broker_read_only'


# --- the new sandbox's mode -------------------------------------------------------


async def _started_sandbox_access(request: AppConversationStartRequest):
    """The GitLab/GitHub access mode a brokered start creates its sandbox with."""
    sandbox_service = Mock(spec=RemoteSandboxService)
    sandbox_service.start_sandbox = AsyncMock(
        return_value=SimpleNamespace(
            id='sb-new', from_warm_pool=False, status=SandboxStatus.STARTING
        )
    )
    service = SimpleNamespace(
        sandbox_service=sandbox_service,
        _find_running_sandbox_for_user=AsyncMock(
            side_effect=AssertionError('never reuses')
        ),
    )
    task = AppConversationStartTask(created_by_user_id=str(USER), request=request)

    stream = LiveStatusAppConversationService._wait_for_sandbox_start(
        service, task, gitlab_brokered=True
    )
    await stream.__anext__()
    await stream.aclose()

    assert task.sandbox_id == 'sb-new'
    return sandbox_service.start_sandbox.await_args.kwargs['gitlab_access']


async def test_an_interactive_github_start_creates_a_brokered_github_sandbox():
    access = await _started_sandbox_access(_brokered_request())

    assert access == SandboxGitLabAccess.BROKERED_GITHUB


async def test_a_brokered_gitlab_start_still_creates_a_brokered_sandbox():
    access = await _started_sandbox_access(
        AppConversationStartRequest(
            gitlab_broker=GitLabBrokerRequest(project='group/project')
        )
    )

    assert access == SandboxGitLabAccess.BROKERED


# --- the lease for the new sandbox -------------------------------------------------


def _scope(access='read_write') -> GitHubUserScope:
    return GitHubUserScope(
        user_id=USER,
        org_id=ORG,
        git_provider_id=PROVIDER_ID,
        gitlab_host='github.com',
        project_id=REPOSITORY_ID,
        project_path=REPOSITORY,
        access=access,
        github_app_id=APP_ID,
        github_installation_id=INSTALLATION_ID,
        github_connection_version=LINK_VERSION,
    )


async def test_the_interactive_lease_routes_the_repository_through_the_relay(
    beta_on,
):
    conversation_id = uuid.uuid4()
    task = AppConversationStartTask(
        created_by_user_id=str(USER), request=_brokered_request()
    )
    lease_id = uuid.uuid4()
    mint = AsyncMock(return_value=('opaque-lease', SimpleNamespace(id=lease_id)))

    with patch('server.gitlab_relay.launch.mint_lease_for_current_pod', mint):
        issued = await LiveStatusAppConversationService._issue_gitlab_relay_lease(
            SimpleNamespace(), task, _scope(), 'sb-new', conversation_id
        )

    mint.assert_awaited_once_with(_scope(), 'sb-new', conversation_id)
    assert issued == lease_id
    assert task._gitlab_relay_lease == 'opaque-lease'
    assert task._gitlab_relay_url == f'{RELAY_BASE}/p/{REPOSITORY_ID}/{REPOSITORY}.git'
    assert task._gitlab_relay_clone_url == f'https://github.com/{REPOSITORY}.git'


async def test_the_minted_lease_carries_the_interactive_binding():
    from server.gitlab_relay import launch
    from server.gitlab_relay.runtime_identity import PodIdentity
    from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

    conversation_id = uuid.uuid4()
    store_mint = AsyncMock(
        return_value=('opaque-lease', SimpleNamespace(id=uuid.uuid4()))
    )
    with (
        patch.object(
            launch,
            'lookup_pod_identity',
            AsyncMock(
                return_value=PodIdentity(
                    sandbox_id='sb-new', pod_uid='pod-uid-9', pod_ip='10.0.0.9'
                )
            ),
        ),
        patch.object(GitLabRelayLeaseStore, 'mint', store_mint),
    ):
        await launch.mint_lease_for_current_pod(_scope(), 'sb-new', conversation_id)

    scope = store_mint.await_args.args[0]
    assert scope.provider == 'github_user'
    assert scope.git_provider_id == PROVIDER_ID
    assert scope.gitlab_host == 'github.com'
    assert (scope.project_id, scope.project_path) == (REPOSITORY_ID, REPOSITORY)
    assert scope.github_app_id == APP_ID
    assert scope.github_installation_id == INSTALLATION_ID
    assert scope.github_connection_version == LINK_VERSION
    assert store_mint.await_args.kwargs['pod_uid'] == 'pod-uid-9'
    assert store_mint.await_args.kwargs['automation_attempt'] is False


# --- the start route ----------------------------------------------------------------


def _http_request(path='/api/v1/app-conversations'):
    return SimpleNamespace(
        state=SimpleNamespace(), url=SimpleNamespace(path=path), headers={}
    )


async def _route(start_request, service):
    with (
        patch(
            'openhands.app_server.app_conversation.app_conversation_router._validate_acp_start',
            new_callable=AsyncMock,
        ),
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.set_db_session_keep_open'
        ),
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.set_httpx_client_keep_open'
        ),
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.asyncio.create_task'
        ) as create_task,
    ):
        user_context = MagicMock()
        user_context.get_user_id = AsyncMock(return_value=None)
        try:
            return await start_app_conversation(
                _http_request(),
                start_request,
                user_context,
                MagicMock(),
                AsyncMock(),
                AsyncMock(),
                service,
            )
        finally:
            if create_task.call_args:
                create_task.call_args.args[0].close()


async def test_the_route_hands_an_interactive_brokered_start_to_the_service():
    start_request = _brokered_request()
    task = AppConversationStartTask(created_by_user_id=str(USER), request=start_request)

    async def tasks():
        yield task

    service = MagicMock()
    service.start_app_conversation = MagicMock(return_value=tasks())

    assert await _route(start_request, service) is task
    service.start_app_conversation.assert_called_once_with(start_request)


async def test_the_route_returns_a_launch_refusal():
    async def tasks():
        raise HTTPException(
            503,
            {
                'code': 'github_broker_unavailable',
                'message': 'Brokered GitHub access is not available.',
            },
        )
        yield

    service = MagicMock()
    service.start_app_conversation = MagicMock(return_value=tasks())

    with pytest.raises(HTTPException) as refused:
        await _route(_brokered_request(), service)

    assert refused.value.status_code == 503


async def test_an_automation_must_use_the_brokered_automation_route():
    service = MagicMock()
    service.start_app_conversation = MagicMock(
        side_effect=AssertionError('reached the service')
    )

    with pytest.raises(HTTPException) as refused:
        await _route(_brokered_request(trigger=ConversationTrigger.AUTOMATION), service)

    assert refused.value.status_code == 400
