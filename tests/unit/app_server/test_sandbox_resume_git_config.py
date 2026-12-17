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
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    ExposedUrl,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_router import (
    _restore_git_user_settings_after_resume,
    resume_sandbox,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.settings.verification_requirement import (
    OrgVerificationRequirement,
)
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR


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
        coroutine.close()
        return MagicMock()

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
        coroutine.close()
        return MagicMock()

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
):
    """Run the post-resume task against a resumed sandbox.

    The orchestration and both owner-scoped steps (verification floor, git
    credentials) run for real; only their outer edges are mocked. Returns the
    sandbox, the httpx client handed to the task, the workspace it built, the
    mocks for the Codex rebinding, the verification re-apply, the git identity
    restore and the credential restore, the conversation-service lookup, and
    ``events``: the order in which those steps ran.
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
    # The verification floor and the git credentials each build their own
    # owner context, so a failure building one never affects the other.
    assert run.get_owner_auth.await_count == 2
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
    own step, then the git identity and credentials."""
    run = await _run_post_resume_task('https://app.example')

    assert run.events == [
        'codex_bindings',
        'verification_floor',
        'git_identity',
        'git_credentials',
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
    """A failed git identity or credential restore never costs the floor."""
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
    assert run.events == ['codex_bindings', 'git_identity', 'git_credentials']
    run.configure.assert_awaited_once()
    run.restore_credentials.assert_awaited_once_with(run.sandbox, run.workspace)
    assert (
        'Failed to re-apply verification requirement on resume of sandbox-1'
        in caplog.text
    )
    assert 'Failed to restore git' not in caplog.text
