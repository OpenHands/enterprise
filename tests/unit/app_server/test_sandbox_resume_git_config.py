import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi import HTTPException

from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    ExposedUrl,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_router import (
    Success,
    _restore_git_user_settings_after_resume,
    resume_sandbox,
)
from openhands.app_server.sandbox.sandbox_service import (
    SandboxResumeOutcome,
    SandboxService,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.settings.verification_requirement import (
    OrgVerificationRequirement,
)
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR


def _finished(coroutine) -> asyncio.Future[None]:
    """Stand-in for a restoration task that already finished."""
    coroutine.close()
    future = asyncio.get_running_loop().create_future()
    future.set_result(None)
    return future


@pytest.mark.asyncio
async def test_resume_schedules_git_identity_restore():
    events = []
    user_context = AsyncMock()
    user_context.get_user_info.return_value = MagicMock(
        git_user_name='Resume Test User',
        git_user_email='resume-test@example.com',
    )
    sandbox_service = AsyncMock()
    sandbox_service.resume_sandbox.return_value = True
    db_session = AsyncMock()

    async def commit():
        events.append('commit')

    def create_task(coroutine):
        events.append('schedule')
        return _finished(coroutine)

    db_session.commit.side_effect = commit
    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router._restore_git_user_settings_after_resume',
            new=AsyncMock(),
        ) as restore,
        patch(
            'openhands.app_server.sandbox.sandbox_router.asyncio.create_task',
            side_effect=create_task,
        ) as schedule,
    ):
        await resume_sandbox(
            'sandbox-1',
            user_context,
            sandbox_service,
            db_session,
        )

    assert events == ['commit', 'schedule']
    db_session.commit.assert_awaited_once_with()
    restore.assert_called_once_with(
        'sandbox-1', 'Resume Test User', 'resume-test@example.com'
    )
    schedule.assert_called_once()


@pytest.mark.asyncio
async def test_resume_without_saved_git_identity_still_restores_one():
    """The resumed sandbox's home is recreated; it gets the default identity."""
    user_context = AsyncMock()
    user_context.get_user_info.return_value = MagicMock(
        git_user_name=None,
        git_user_email=None,
    )
    sandbox_service = AsyncMock()
    sandbox_service.resume_sandbox.return_value = True
    db_session = AsyncMock()

    def create_task(coroutine):
        return _finished(coroutine)

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router._restore_git_user_settings_after_resume',
            new=AsyncMock(),
        ) as restore,
        patch(
            'openhands.app_server.sandbox.sandbox_router.asyncio.create_task',
            side_effect=create_task,
        ) as schedule,
    ):
        await resume_sandbox(
            'sandbox-1',
            user_context,
            sandbox_service,
            db_session,
        )

    db_session.commit.assert_awaited_once_with()
    restore.assert_called_once_with('sandbox-1', None, None)
    schedule.assert_called_once()


@pytest.mark.asyncio
async def test_resume_missing_sandbox_is_404_without_commit_or_restore():
    sandbox_service = AsyncMock()
    sandbox_service.resume_sandbox.return_value = False
    db_session = AsyncMock()

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router.asyncio.create_task'
        ) as schedule,
        pytest.raises(HTTPException) as exc_info,
    ):
        await resume_sandbox('sandbox-1', AsyncMock(), sandbox_service, db_session)

    assert exc_info.value.status_code == 404
    db_session.commit.assert_not_awaited()
    schedule.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status_code', 'detail'),
    [
        (
            409,
            {
                'code': 'runtime_not_resumable',
                'current_status': 'paused',
                'message': 'Runtime could not resume because status was paused',
            },
        ),
        (502, 'Runtime API resume failed for sandbox sandbox-1'),
    ],
)
async def test_resume_preserves_service_error_semantics(status_code, detail):
    sandbox_service = AsyncMock()
    sandbox_service.resume_sandbox.side_effect = SandboxError(
        status_code=status_code, detail=detail
    )
    db_session = AsyncMock()

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router.asyncio.create_task'
        ) as schedule,
        pytest.raises(SandboxError) as exc_info,
    ):
        await resume_sandbox('sandbox-1', AsyncMock(), sandbox_service, db_session)

    assert exc_info.value.status_code == status_code
    assert exc_info.value.detail == detail
    db_session.commit.assert_not_awaited()
    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_restore_git_identity_uses_resumed_sandbox():
    sandbox = SandboxInfo(
        id='sandbox-1',
        created_by_user_id='user-1',
        sandbox_spec_id='spec-1',
        status=SandboxStatus.RUNNING,
        session_api_key='new-session-key',
        exposed_urls=[
            ExposedUrl(name=AGENT_SERVER, url='https://agent.example', port=60000)
        ],
    )
    sandbox_service = AsyncMock()
    sandbox_service.wait_for_sandbox_running.return_value = sandbox
    sandbox_service._get_agent_server_url = MagicMock(
        return_value='https://agent.example'
    )
    sandbox_spec_service = AsyncMock()
    sandbox_spec_service.resolve_existing_sandbox_spec.return_value = SandboxSpecInfo(
        id='spec-1',
        command=None,
        working_dir='/workspace/project',
    )
    workspace = MagicMock()
    sandbox_service_context = AsyncMock()
    sandbox_service_context.__aenter__.return_value = sandbox_service
    sandbox_spec_service_context = AsyncMock()
    sandbox_spec_service_context.__aenter__.return_value = sandbox_spec_service
    httpx_client = AsyncMock()
    httpx_client_context = AsyncMock()
    httpx_client_context.__aenter__.return_value = httpx_client

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_service',
            return_value=sandbox_service_context,
        ) as get_sandbox_service,
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_spec_service',
            return_value=sandbox_spec_service_context,
        ) as get_sandbox_spec_service,
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_httpx_client',
            return_value=httpx_client_context,
        ) as get_httpx_client,
        patch(
            'openhands.app_server.sandbox.sandbox_router.AsyncRemoteWorkspace',
            return_value=workspace,
        ) as workspace_type,
        patch(
            'openhands.app_server.sandbox.sandbox_router.configure_git_user_settings',
            new=AsyncMock(),
        ) as configure,
    ):
        await _restore_git_user_settings_after_resume(
            'sandbox-1',
            'Resume Test User',
            'resume-test@example.com',
        )

    state = get_sandbox_service.call_args.args[0]
    get_sandbox_spec_service.assert_called_once_with(state)
    get_httpx_client.assert_called_once_with(state)
    sandbox_service.wait_for_sandbox_running.assert_awaited_once_with(
        'sandbox-1', httpx_client=httpx_client
    )
    workspace_type.assert_called_once_with(
        host='https://agent.example',
        api_key='new-session-key',
        working_dir='/workspace/project',
    )
    configure.assert_awaited_once_with(
        workspace,
        'Resume Test User',
        'resume-test@example.com',
    )


@pytest.mark.asyncio
async def test_restore_git_identity_in_sandbox_whose_image_is_no_longer_advertised():
    """A sandbox created before an agent-server image bump has no spec of its
    own; the identity must still be restored, in the default spec's working
    directory, instead of being skipped."""
    sandbox = SandboxInfo(
        id='sandbox-1',
        created_by_user_id='user-1',
        sandbox_spec_id='ghcr.io/openhands/agent-server:1.50.1-python',
        status=SandboxStatus.RUNNING,
        session_api_key='new-session-key',
        exposed_urls=[
            ExposedUrl(name=AGENT_SERVER, url='https://agent.example', port=60000)
        ],
    )
    sandbox_service = AsyncMock()
    sandbox_service.wait_for_sandbox_running.return_value = sandbox
    sandbox_service._get_agent_server_url = MagicMock(
        return_value='https://agent.example'
    )
    sandbox_spec_service = PresetSandboxSpecService(
        specs=[
            SandboxSpecInfo(
                id='ghcr.io/openhands/agent-server:1.57.0-python',
                command=None,
                working_dir='/workspace/project',
            )
        ]
    )
    workspace = MagicMock()
    sandbox_service_context = AsyncMock()
    sandbox_service_context.__aenter__.return_value = sandbox_service
    sandbox_spec_service_context = AsyncMock()
    sandbox_spec_service_context.__aenter__.return_value = sandbox_spec_service
    httpx_client_context = AsyncMock()
    httpx_client_context.__aenter__.return_value = AsyncMock()

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_service',
            return_value=sandbox_service_context,
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_spec_service',
            return_value=sandbox_spec_service_context,
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_httpx_client',
            return_value=httpx_client_context,
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.AsyncRemoteWorkspace',
            return_value=workspace,
        ) as workspace_type,
        patch(
            'openhands.app_server.sandbox.sandbox_router.configure_git_user_settings',
            new=AsyncMock(),
        ) as configure,
    ):
        await _restore_git_user_settings_after_resume(
            'sandbox-1',
            'Resume Test User',
            'resume-test@example.com',
        )

    assert workspace_type.call_args.kwargs['working_dir'] == '/workspace/project'
    configure.assert_awaited_once_with(
        workspace,
        'Resume Test User',
        'resume-test@example.com',
    )


REQUIRED_FLOOR = OrgVerificationRequirement(security_analyzer='llm')


def _record(events: list[str], name: str, mock: AsyncMock) -> AsyncMock:
    """Log ``name`` to ``events`` when ``mock`` is awaited, then run it."""
    original = mock.side_effect

    async def side_effect(*args, **kwargs):
        events.append(name)
        if isinstance(original, BaseException):
            raise original
        if callable(original):
            return await original(*args, **kwargs)
        return mock.return_value

    mock.side_effect = side_effect
    return mock


async def _run_post_resume_task(
    sandbox_web_url: str | None,
    *,
    restore_credentials: AsyncMock | None = None,
    configure: AsyncMock | None = None,
    owner_user_info: AsyncMock | None = None,
    restore_profiles: AsyncMock | None = None,
    pod_changed: bool = True,
    resumer_user_id: str | None = None,
    reseed_profiles: bool | None = None,
):
    """Run the post-resume task against a resumed sandbox.

    The orchestration and both owner-scoped steps (verification floor, git
    credentials) run for real; only their outer edges are mocked. Returns the
    sandbox, the httpx client handed to the task, the workspace it built, the
    mocks for the Codex rebinding, the verification re-apply, the git identity
    restore, the credential restore and the LLM profile restore, the
    conversation-service lookup, and ``events``: the order in which those steps
    ran.
    """
    events: list[str] = []
    sandbox = SandboxInfo(
        id='sandbox-1',
        created_by_user_id='user-1',
        sandbox_spec_id='spec-1',
        status=SandboxStatus.RUNNING,
        session_api_key='new-session-key',
        exposed_urls=[
            ExposedUrl(name=AGENT_SERVER, url='https://agent.example', port=60000)
        ],
    )
    sandbox_service = AsyncMock()
    sandbox_service.wait_for_sandbox_running.return_value = sandbox
    sandbox_service._get_agent_server_url = MagicMock(
        return_value='https://agent.example'
    )
    sandbox_spec_service = AsyncMock()
    sandbox_spec_service.resolve_existing_sandbox_spec.return_value = SandboxSpecInfo(
        id='spec-1',
        command=None,
        working_dir='/workspace/project',
    )
    httpx_client = AsyncMock()
    jwt_service = Mock()
    owner_auth = Mock()
    conversation_service = Mock(spec=LiveStatusAppConversationService)
    conversation_service.restore_git_credentials_after_resume = _record(
        events, 'git_credentials', restore_credentials or AsyncMock()
    )
    conversation_service.restore_llm_profiles_after_resume = _record(
        events, 'llm_profiles', restore_profiles or AsyncMock()
    )
    reapply = _record(events, 'verification_floor', AsyncMock(return_value=1))
    owner_user_info = owner_user_info or AsyncMock(
        return_value=SimpleNamespace(org_verification_requirement=REQUIRED_FLOOR)
    )
    contexts = []
    for service in (
        sandbox_service,
        sandbox_spec_service,
        httpx_client,
        jwt_service,
        conversation_service,
    ):
        context = AsyncMock()
        context.__aenter__.return_value = service
        contexts.append(context)

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_service',
            return_value=contexts[0],
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_sandbox_spec_service',
            return_value=contexts[1],
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_httpx_client',
            return_value=contexts[2],
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_jwt_service',
            return_value=contexts[3],
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_app_conversation_service',
            return_value=contexts[4],
        ) as get_conversation_service,
        patch(
            'openhands.app_server.sandbox.sandbox_router.AsyncRemoteWorkspace'
        ) as workspace_type,
        patch(
            'openhands.app_server.sandbox.sandbox_router.configure_git_user_settings',
            new=_record(events, 'git_identity', configure or AsyncMock()),
        ) as configure,
        patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.get_sandbox_web_url',
            return_value=sandbox_web_url,
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.reactivate_sandbox_codex_credential_bindings',
            new=_record(events, 'codex_bindings', AsyncMock()),
        ) as rebind,
        patch(
            'openhands.app_server.sandbox.sandbox_router.reapply_verification_requirement',
            new=reapply,
        ),
        patch.object(AuthUserContext, 'get_user_info', new=owner_user_info),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_user_auth_for_sandbox',
            new=AsyncMock(return_value=owner_auth),
        ) as get_owner_auth,
    ):
        await _restore_git_user_settings_after_resume(
            'sandbox-1',
            'Resume Test User',
            'resume-test@example.com',
            resumer_user_id=resumer_user_id,
            pod_changed=pod_changed,
            # By default as scheduled after a Remote Runtime API replacement.
            reseed_profiles=pod_changed if reseed_profiles is None else reseed_profiles,
        )
    return SimpleNamespace(
        sandbox=sandbox,
        httpx_client=httpx_client,
        jwt_service=jwt_service,
        workspace=workspace_type.return_value,
        rebind=rebind,
        reapply=reapply,
        configure=configure,
        events=events,
        restore_credentials=conversation_service.restore_git_credentials_after_resume,
        restore_profiles=conversation_service.restore_llm_profiles_after_resume,
        owner_auth=owner_auth,
        get_owner_auth=get_owner_auth,
        get_conversation_service=get_conversation_service,
    )


@pytest.mark.asyncio
async def test_post_resume_task_rebinds_codex_credentials_for_the_sandbox():
    """The resumed agent server refuses to hydrate a Codex conversation bound to
    the saved credential until the binding is re-sent for its new session key."""
    run = await _run_post_resume_task('https://app.example')

    run.rebind.assert_awaited_once_with(
        run.httpx_client,
        sandbox=run.sandbox,
        agent_server_url='https://agent.example',
        web_url='https://app.example',
        jwt_service=run.jwt_service,
    )
    run.configure.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_resume_task_skips_codex_rebinding_without_a_callback_url():
    """Without a URL the sandbox can call back to there is nothing to bind to;
    the git identity is still restored."""
    run = await _run_post_resume_task(None)

    run.rebind.assert_not_awaited()
    run.configure.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_resume_task_reinstalls_git_credentials_for_the_sandbox_owner():
    """The credential helpers live under the ephemeral home too. Without them
    the agent server cannot clone a private auto-load marketplace again after a
    resume, so they are re-delivered on the owner's behalf."""
    run = await _run_post_resume_task('https://app.example')

    state = run.get_conversation_service.call_args.args[0]
    user_context = getattr(state, USER_CONTEXT_ATTR)
    assert isinstance(user_context, AuthUserContext)
    assert user_context.user_auth is run.owner_auth
    # The verification floor, the LLM profiles and the git credentials each
    # build their own owner context, so a failure building one never affects
    # another.
    assert run.get_owner_auth.await_count == 3
    run.get_owner_auth.assert_awaited_with(run.sandbox)
    run.restore_credentials.assert_awaited_once_with(run.sandbox, run.workspace)


@pytest.mark.asyncio
async def test_post_resume_task_keeps_the_identity_when_restoring_credentials_fails(
    caplog: pytest.LogCaptureFixture,
):
    """A failed credential restore is logged and leaves the identity restore
    and the Codex rebinding in place."""
    with caplog.at_level(
        logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
    ):
        run = await _run_post_resume_task(
            'https://app.example',
            restore_credentials=AsyncMock(side_effect=RuntimeError('unreachable')),
        )

    run.configure.assert_awaited_once()
    run.rebind.assert_awaited_once()
    assert (
        'Failed to restore git credentials after resuming sandbox sandbox-1'
        in caplog.text
    )


@pytest.mark.asyncio
async def test_post_resume_task_reapplies_the_floor_right_after_codex_bindings():
    """Restore order: Codex bindings, then the owner's verification floor as its
    own step, then the git identity and credentials, then the LLM profiles."""
    run = await _run_post_resume_task('https://app.example')

    assert run.events == [
        'codex_bindings',
        'verification_floor',
        'git_identity',
        'git_credentials',
        'llm_profiles',
    ]
    run.reapply.assert_awaited_once_with(
        run.httpx_client,
        agent_server_url='https://agent.example',
        session_api_key='new-session-key',
        requirement=REQUIRED_FLOOR,
        sandbox_id='sandbox-1',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('failing_step', ['git_identity', 'git_credentials'])
async def test_post_resume_task_git_failure_still_reapplies_the_floor(
    failing_step: str, caplog: pytest.LogCaptureFixture
):
    """A failed git identity or credential restore never costs the floor, nor
    the LLM profiles seeded after it."""
    failure = AsyncMock(side_effect=RuntimeError('git unreachable'))
    with caplog.at_level(
        logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
    ):
        run = await _run_post_resume_task(
            'https://app.example',
            configure=failure if failing_step == 'git_identity' else None,
            restore_credentials=failure if failing_step == 'git_credentials' else None,
        )

    run.reapply.assert_awaited_once()
    assert run.reapply.await_args.kwargs['requirement'] == REQUIRED_FLOOR
    assert 'verification_floor' in run.events
    assert 'llm_profiles' in run.events
    assert failing_step in run.events
    assert 'Failed to re-apply verification requirement' not in caplog.text


@pytest.mark.asyncio
async def test_post_resume_task_floor_failure_still_restores_git(
    caplog: pytest.LogCaptureFixture,
):
    """A failed floor re-apply is logged on its own and the git identity and
    credentials are still restored."""
    with caplog.at_level(
        logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
    ):
        run = await _run_post_resume_task(
            'https://app.example',
            owner_user_info=AsyncMock(side_effect=RuntimeError('settings down')),
        )

    run.reapply.assert_not_awaited()
    assert run.events == [
        'codex_bindings',
        'git_identity',
        'git_credentials',
        'llm_profiles',
    ]
    run.configure.assert_awaited_once()
    run.restore_credentials.assert_awaited_once_with(run.sandbox, run.workspace)
    assert (
        'Failed to re-apply verification requirement on resume of sandbox-1'
        in caplog.text
    )
    assert 'Failed to restore git' not in caplog.text


@pytest.mark.asyncio
async def test_post_resume_task_restores_llm_profiles_as_the_owner():
    """The new pod's profile store is empty: the owner's saved profiles are
    seeded again, in the sandbox's credential org, against the resumed sandbox
    and its rotated session key, whoever resumed it."""
    run = await _run_post_resume_task(
        'https://app.example', resumer_user_id='another-member'
    )

    run.restore_profiles.assert_awaited_once_with(run.sandbox)
    assert run.sandbox.session_api_key == 'new-session-key'
    for call in run.get_conversation_service.call_args_list:
        user_context = getattr(call.args[0], USER_CONTEXT_ATTR)
        assert isinstance(user_context, AuthUserContext)
        assert user_context.user_auth is run.owner_auth
    # Every owner context comes from the sandbox's persisted owner and org.
    for call in run.get_owner_auth.await_args_list:
        assert call.args == (run.sandbox,)


@pytest.mark.asyncio
async def test_post_resume_task_finishes_seeding_before_it_completes():
    """Slack and the external MCP tools await this task before they deliver
    the message: the seeding is awaited inside it, not left running."""
    finished = []

    async def slow_seed(sandbox):
        for _ in range(5):
            await asyncio.sleep(0)
        finished.append(sandbox.id)

    run = await _run_post_resume_task(
        'https://app.example', restore_profiles=AsyncMock(side_effect=slow_seed)
    )

    assert finished == ['sandbox-1']
    assert run.events[-1] == 'llm_profiles'


@pytest.mark.asyncio
async def test_no_op_resume_leaves_the_profile_store_alone():
    """A resume that found the runtime already starting or running keeps its
    pod, its profiles and its key: nothing is seeded, so nothing is pruned
    again; the other steps run as before."""
    run = await _run_post_resume_task('https://app.example', pod_changed=False)

    run.restore_profiles.assert_not_awaited()
    assert run.events == [
        'codex_bindings',
        'verification_floor',
        'git_identity',
        'git_credentials',
    ]
    run.restore_credentials.assert_awaited_once_with(
        run.sandbox, run.workspace, pod_changed=False
    )


@pytest.mark.asyncio
async def test_post_resume_task_profile_failure_still_restores_git(
    caplog: pytest.LogCaptureFixture,
):
    """A failed profile restore is logged on its own; the floor and the git
    identity and credentials are unaffected."""
    with caplog.at_level(
        logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
    ):
        run = await _run_post_resume_task(
            'https://app.example',
            restore_profiles=AsyncMock(side_effect=RuntimeError('agent down')),
        )

    assert run.events == [
        'codex_bindings',
        'verification_floor',
        'git_identity',
        'git_credentials',
        'llm_profiles',
    ]
    run.restore_credentials.assert_awaited_once_with(run.sandbox, run.workspace)
    assert 'llm_profiles:resume_restore_failed' in caplog.text
    assert 'Failed to restore git' not in caplog.text


@pytest.mark.asyncio
async def test_post_resume_task_profile_owner_denial_is_isolated(
    caplog: pytest.LogCaptureFixture,
):
    """When the sandbox's owner can no longer be authorized in its org, no
    profile is seeded (and no other credential is sent in its place)."""
    owner_denied = AsyncMock(side_effect=HTTPException(403))
    with (
        caplog.at_level(
            logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router._get_user_context',
            new=owner_denied,
        ),
    ):
        run = await _run_post_resume_task('https://app.example')

    run.restore_profiles.assert_not_awaited()
    run.configure.assert_awaited_once()
    assert 'llm_profiles:resume_restore_failed' in caplog.text


@pytest.mark.asyncio
async def test_concurrent_resumes_schedule_one_profile_restore():
    """Two resumes race on a paused sandbox: only the one that moved the
    runtime marks the pod as changed, so the profiles are seeded once."""
    state = {'status': 'paused'}
    lock = asyncio.Lock()

    async def resume_with_outcome(sandbox_id):
        async with lock:
            if state['status'] == 'paused':
                state['status'] = 'starting'
                return SandboxResumeOutcome.RESUMED
            return SandboxResumeOutcome.ALREADY_ACTIVE

    sandbox_service = Mock(spec=SandboxService)
    sandbox_service.resume_sandbox_with_outcome = resume_with_outcome
    user_context = AsyncMock()
    user_context.get_user_info.return_value = MagicMock(
        git_user_name=None, git_user_email=None
    )
    scheduled = []

    def create_task(coroutine):
        return _finished(coroutine)

    def restore(*args, **kwargs):
        scheduled.append(kwargs.get('pod_changed', True))
        return AsyncMock()()

    with (
        patch(
            'openhands.app_server.sandbox.sandbox_router._restore_git_user_settings_after_resume',
            new=Mock(side_effect=restore),
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router._revoke_gitlab_relay_lease',
            new=AsyncMock(),
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router._gitlab_relay_enabled',
            return_value=False,
        ),
        patch(
            'openhands.app_server.sandbox.sandbox_router.asyncio.create_task',
            side_effect=create_task,
        ),
    ):
        await asyncio.gather(
            *(
                resume_sandbox('sandbox-1', user_context, sandbox_service, AsyncMock())
                for _ in range(2)
            )
        )

    assert sorted(scheduled) == [False, True]


class _BlockedRestore:
    """A real post-resume task whose step ``blocked`` waits on ``release``.

    Everything around the steps is mocked; the route, the scheduling and the
    restoration task are real.
    """

    def __init__(
        self,
        blocked: str,
        outcome: SandboxResumeOutcome,
        backend: type[SandboxService] = RemoteSandboxService,
    ):
        self.release = asyncio.Event()
        self.log: list[str] = []
        self.blocked = blocked
        self.outcome = outcome
        self.backend = backend

    def _step(self, name: str) -> AsyncMock:
        async def step(*args, **kwargs):
            self.log.append(f'{name}:start')
            if name == self.blocked:
                await self.release.wait()
            self.log.append(f'{name}:done')

        return AsyncMock(side_effect=step)

    def __enter__(self):
        sandbox = SandboxInfo(
            id='sandbox-1',
            created_by_user_id='user-1',
            sandbox_spec_id='spec-1',
            status=SandboxStatus.RUNNING,
            session_api_key='new-session-key',
            exposed_urls=[
                ExposedUrl(name=AGENT_SERVER, url='https://agent.example', port=60000)
            ],
        )
        admin_sandboxes = AsyncMock()
        admin_sandboxes.wait_for_sandbox_running.return_value = sandbox
        admin_sandboxes._get_agent_server_url = MagicMock(
            return_value='https://agent.example'
        )
        specs = AsyncMock()
        specs.resolve_existing_sandbox_spec.return_value = SandboxSpecInfo(
            id='spec-1', command=None, working_dir='/workspace/project'
        )
        contexts = []
        for service in (admin_sandboxes, specs, AsyncMock()):
            context = AsyncMock()
            context.__aenter__.return_value = service
            contexts.append(context)
        router = 'openhands.app_server.sandbox.sandbox_router.'
        self._patches = [
            patch(router + 'get_sandbox_service', return_value=contexts[0]),
            patch(router + 'get_sandbox_spec_service', return_value=contexts[1]),
            patch(router + 'get_httpx_client', return_value=contexts[2]),
            patch(router + 'AsyncRemoteWorkspace'),
            patch(router + '_revoke_gitlab_relay_lease', new=AsyncMock()),
            patch(router + '_gitlab_relay_enabled', return_value=False),
            patch(
                router + '_reactivate_codex_credential_bindings',
                new=self._step('codex_bindings'),
            ),
            patch(
                router + '_reapply_verification_requirement',
                new=self._step('verification_floor'),
            ),
            patch(
                router + 'configure_git_user_settings',
                new=self._step('git_identity'),
            ),
            patch(
                router + '_restore_git_credentials', new=self._step('git_credentials')
            ),
            patch(router + '_restore_llm_profiles', new=self._step('llm_profiles')),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()

    def resume(self) -> asyncio.Task:
        sandbox_service = Mock(spec=self.backend)
        sandbox_service.resume_sandbox_with_outcome = AsyncMock(
            return_value=self.outcome
        )
        user_context = AsyncMock()
        user_context.get_user_info.return_value = MagicMock(
            git_user_name=None, git_user_email=None
        )
        return asyncio.create_task(
            resume_sandbox('sandbox-1', user_context, sandbox_service, AsyncMock())
        )

    async def until(self, entry: str) -> None:
        for _ in range(200):
            if entry in self.log:
                return
            await asyncio.sleep(0)
        raise AssertionError(f'{entry} never reached: {self.log}')


@pytest.mark.asyncio
async def test_changed_pod_resume_answers_after_the_profile_seed():
    """The request that moved the runtime is acknowledged only once the
    owner's profiles are back, so a client that sends its first message after
    the 200 finds them."""
    with _BlockedRestore('llm_profiles', SandboxResumeOutcome.RESUMED) as run:
        request = run.resume()
        await run.until('llm_profiles:start')
        for _ in range(20):
            await asyncio.sleep(0)
        assert not request.done()

        run.release.set()
        assert isinstance(await request, Success)

    assert run.log[-1] == 'llm_profiles:done'
    # Broker, Codex and verification restoration still come first.
    assert run.log.index('git_credentials:done') < run.log.index('llm_profiles:start')


@pytest.mark.asyncio
async def test_no_op_resume_answers_without_waiting_for_restoration():
    """A resume that found the runtime already active keeps today's fast 200."""
    with _BlockedRestore('git_credentials', SandboxResumeOutcome.ALREADY_ACTIVE) as run:
        request = run.resume()
        assert isinstance(await request, Success)
        await run.until('git_credentials:start')
        assert 'git_credentials:done' not in run.log

        run.release.set()
        await run.until('git_credentials:done')

    assert 'llm_profiles:start' not in run.log


@pytest.mark.asyncio
async def test_changed_pod_resume_wait_is_bounded_and_restoration_goes_on(
    caplog: pytest.LogCaptureFixture,
):
    """A seed that outlasts the bound gets the 200 resume always gave; the
    restoration is not cancelled and finishes afterwards."""
    with (
        _BlockedRestore('llm_profiles', SandboxResumeOutcome.RESUMED) as run,
        patch(
            'openhands.app_server.sandbox.sandbox_router._RESUME_RESTORE_WAIT_SECONDS',
            0.01,
        ),
        caplog.at_level(
            logging.WARNING, logger='openhands.app_server.sandbox.sandbox_router'
        ),
    ):
        assert isinstance(await run.resume(), Success)
        assert 'llm_profiles:done' not in run.log

        run.release.set()
        await run.until('llm_profiles:done')

    assert 'sandbox_resume:restore_still_running' in caplog.text


@pytest.mark.asyncio
async def test_cancelled_resume_request_leaves_restoration_running():
    """A client that disconnects while waiting cancels only its wait."""
    with _BlockedRestore('llm_profiles', SandboxResumeOutcome.RESUMED) as run:
        request = run.resume()
        await run.until('llm_profiles:start')
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        run.release.set()
        await run.until('llm_profiles:done')


@pytest.mark.asyncio
async def test_legacy_resumed_outcome_keeps_the_old_resume_behaviour():
    """Managed Docker, E2B, K8s Agent Sandbox and process backends report any
    success as RESUMED without knowing whether a pod changed: the request
    answers at once, no profile is reseeded, and the rest of the restoration
    runs as a pod change, as before."""
    with _BlockedRestore(
        'git_credentials', SandboxResumeOutcome.RESUMED, backend=SandboxService
    ) as run:
        assert isinstance(await run.resume(), Success)
        await run.until('git_credentials:start')
        assert 'git_credentials:done' not in run.log

        run.release.set()
        await run.until('git_credentials:done')

    assert 'llm_profiles:start' not in run.log


@pytest.mark.asyncio
async def test_only_a_remote_pod_replacement_schedules_the_profile_reseed():
    """The reseed is opted into only by a RESUMED from the Remote Runtime API
    backend; every other outcome schedules the restore exactly as before."""
    scheduled = []

    def restore(*args, **kwargs):
        scheduled.append(kwargs)
        return AsyncMock()()

    user_context = AsyncMock()
    user_context.get_user_info.return_value = MagicMock(
        git_user_name=None, git_user_email=None
    )
    router = 'openhands.app_server.sandbox.sandbox_router.'
    with (
        patch(router + '_restore_git_user_settings_after_resume', new=restore),
        patch(router + '_revoke_gitlab_relay_lease', new=AsyncMock()),
        patch(router + '_gitlab_relay_enabled', return_value=False),
        patch(router + 'asyncio.create_task', side_effect=_finished),
    ):
        for backend, outcome in (
            (RemoteSandboxService, SandboxResumeOutcome.RESUMED),
            (RemoteSandboxService, SandboxResumeOutcome.ALREADY_ACTIVE),
            (SandboxService, SandboxResumeOutcome.RESUMED),
            (SandboxService, SandboxResumeOutcome.ALREADY_ACTIVE),
        ):
            sandbox_service = Mock(spec=backend)
            sandbox_service.resume_sandbox_with_outcome = AsyncMock(
                return_value=outcome
            )
            await resume_sandbox(
                'sandbox-1', user_context, sandbox_service, AsyncMock()
            )

    assert scheduled == [
        {'reseed_profiles': True},
        {'pod_changed': False},
        {},
        {'pod_changed': False},
    ]


@pytest.mark.asyncio
async def test_post_resume_task_without_the_reseed_opt_in_seeds_nothing():
    """A pod change the backend cannot verify restores everything else as
    before and seeds no profile."""
    run = await _run_post_resume_task('https://app.example', reseed_profiles=False)

    run.restore_profiles.assert_not_awaited()
    assert run.events == [
        'codex_bindings',
        'verification_floor',
        'git_identity',
        'git_credentials',
    ]
    run.restore_credentials.assert_awaited_once_with(run.sandbox, run.workspace)
