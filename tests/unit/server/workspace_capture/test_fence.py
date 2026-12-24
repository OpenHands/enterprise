import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import Request

from openhands.app_server.app_conversation import app_conversation_router
from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversationInfo,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    AppConversationService,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox import remote_sandbox_service, sandbox_router
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import (
    AgentProfileSandboxStartRequest,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import SandboxResumeOutcome
from openhands.app_server.sandbox.sandbox_spec_service import SandboxSpecService
from openhands.app_server.sandbox.sandbox_store import (
    REMOTE_BACKEND,
    StoredSandbox,
    get_stored_sandbox,
)
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user.user_models import UserInfo
from server.workspace_capture import handoff
from storage.stored_conversation_metadata import StoredConversationMetadata

from .conftest import GRANTS_ENV, Candidate


@pytest.fixture
def remote(candidate: Candidate, monkeypatch: pytest.MonkeyPatch):
    context = Mock(spec=UserContext)
    context.get_user_id.return_value = str(candidate.grant.owner_id)
    service = RemoteSandboxService(
        sandbox_spec_service=Mock(spec=SandboxSpecService),
        api_url='http://runtime.test',
        api_key='test',
        web_url=None,
        resource_factor=1,
        runtime_class=None,
        start_sandbox_timeout=30,
        max_num_sandboxes=1,
        user_context=context,
        httpx_client=AsyncMock(spec=httpx.AsyncClient),
        db_session=candidate.session,
    )
    monkeypatch.setattr(
        service,
        '_get_runtime',
        AsyncMock(return_value={'runtime_id': 'runtime', 'status': 'paused'}),
    )
    monkeypatch.setattr(
        service,
        '_send_runtime_api_request',
        AsyncMock(
            return_value=httpx.Response(
                200, request=httpx.Request('POST', 'http://runtime.test/stop')
            )
        ),
    )
    return service


def _signal_lock(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    attempted = asyncio.Event()

    async def get_sandbox(*args, **kwargs):
        if kwargs.get('for_update'):
            attempted.set()
        return await get_stored_sandbox(*args, **kwargs)

    monkeypatch.setattr(remote_sandbox_service, 'get_stored_sandbox', get_sandbox)
    return attempted


async def _enqueue(candidate: Candidate, remote: RemoteSandboxService) -> None:
    assert await handoff.enqueue(
        candidate.session,
        remote,
        AppConversationInfo(
            id=candidate.id,
            sandbox_id=candidate.sandbox.id,
            created_by_user_id=str(candidate.grant.owner_id),
        ),
    )
    candidate.conversation.deleted_at = datetime.now(UTC)


async def test_finalizer_reads_live_references_after_waiting_for_sandbox_lock(
    candidate, remote, async_session_maker, monkeypatch
):
    session = candidate.session
    sandbox_id = candidate.sandbox.id
    candidate.conversation.deleted_at = datetime.now(UTC)
    await session.commit()
    assert await get_stored_sandbox(
        session, remote.user_context, REMOTE_BACKEND, sandbox_id, for_update=True
    )
    attempted = _signal_lock(monkeypatch)
    info_service = Mock(spec=AppConversationInfoService)
    info_service.count_conversations_by_sandbox_id.return_value = 0

    async with async_session_maker() as finalizer_session:
        remote.db_session = finalizer_session
        monkeypatch.setattr(
            remote, 'archive_conversation_workspace', AsyncMock(return_value=True)
        )
        finalizer = asyncio.create_task(
            app_conversation_router._finalize_sandbox_delete(
                remote,
                info_service,
                sandbox_id,
                finalizer_session,
                remote.httpx_client,
                conversation_id=uuid4(),
            )
        )
        try:
            await asyncio.wait_for(attempted.wait(), timeout=5)
            assert not finalizer.done()
            session.add(
                StoredConversationMetadata(
                    conversation_id=str(uuid4()),
                    conversation_version='V1',
                    sandbox_id=sandbox_id,
                )
            )
            await session.commit()
        finally:
            await session.rollback()
            await asyncio.wait_for(finalizer, timeout=5)

    remote._get_runtime.assert_not_awaited()
    assert await session.get(StoredSandbox, sandbox_id) is not None


async def test_explicit_delete_can_remove_a_referenced_sandbox(candidate, remote):
    assert await remote.delete_sandbox(candidate.sandbox.id)
    await candidate.session.commit()
    remote._send_runtime_api_request.assert_awaited_once_with(
        'POST', '/stop', json={'runtime_id': 'runtime'}
    )
    assert await candidate.session.get(StoredSandbox, candidate.sandbox.id) is None


async def test_resume_waits_for_capture_enqueue_and_requires_release(
    candidate, remote, async_session_maker, monkeypatch
):
    await _enqueue(candidate, remote)
    monkeypatch.setenv(GRANTS_ENV, '{}')
    attempted = _signal_lock(monkeypatch)
    sandbox_id = candidate.sandbox.id

    async with async_session_maker() as resume_session:
        remote.db_session = resume_session
        resume = asyncio.create_task(remote.resume_sandbox_with_outcome(sandbox_id))
        try:
            await asyncio.wait_for(attempted.wait(), timeout=5)
            assert not resume.done()
        finally:
            await candidate.session.commit()

        with pytest.raises(SandboxError, match='capture pending') as error:
            await asyncio.wait_for(resume, timeout=5)
        assert error.value.status_code == 409
        remote._get_runtime.assert_not_awaited()
        remote._send_runtime_api_request.assert_not_awaited()
        await resume_session.rollback()

        capture = await candidate.session.get(handoff.DeleteCapture, candidate.id)
        capture.released = True
        capture.status = handoff.STAGED
        await candidate.session.commit()
        remote._get_runtime.return_value = {'status': 'running'}
        assert (
            await remote.resume_sandbox_with_outcome(sandbox_id)
            == SandboxResumeOutcome.ALREADY_ACTIVE
        )


@pytest.mark.parametrize('trial', ['selected', 'pending', 'unselected'])
async def test_sdk_sandbox_start_skips_trial_sandboxes(
    candidate, remote, monkeypatch, trial
):
    if trial == 'pending':
        await _enqueue(candidate, remote)
        await candidate.session.commit()
    if trial != 'selected':
        monkeypatch.setenv(GRANTS_ENV, '{}')

    sandbox = SandboxInfo(
        id=candidate.sandbox.id,
        created_by_user_id=str(candidate.grant.owner_id),
        status=SandboxStatus.RUNNING,
        sandbox_spec_id=candidate.sandbox.sandbox_spec_id,
        session_api_key='existing-key',
        created_at=candidate.sandbox.created_at,
    )
    service = Mock(spec=LiveStatusAppConversationService, sandbox_service=remote)
    service.find_sandbox_to_share.return_value = sandbox
    remote.sandbox_spec_service.get_sandbox_spec.return_value = Mock()
    monkeypatch.setattr(
        remote,
        'start_sandbox',
        AsyncMock(return_value=sandbox.model_copy(update={'id': 'new-sandbox'})),
    )
    remote.user_context.get_user_info.return_value = UserInfo(
        active_agent_profile_id='profile',
        active_agent_profile_sandbox_spec_id=sandbox.sandbox_spec_id,
        active_agent_profile_sandbox_grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
    )

    @asynccontextmanager
    async def conversation_service(*_):
        yield service

    monkeypatch.setattr(
        sandbox_router, 'get_app_conversation_service', conversation_service
    )
    monkeypatch.setattr(
        'server.licensing.limits.require_can_start_conversation', AsyncMock()
    )

    result = await sandbox_router.start_sandbox_with_agent_profile(
        AgentProfileSandboxStartRequest(
            agent_profile_id='profile', allow_shared_sandbox=True
        ),
        Request({'type': 'http'}),
        remote.user_context,
        remote,
        remote.sandbox_spec_service,
        sandbox_credentials_allowed=True,
    )

    assert result.shared
    if trial == 'unselected':
        assert result.reused
        assert result.id == sandbox.id
        remote.start_sandbox.assert_not_awaited()
    else:
        assert not result.reused
        assert result.id == 'new-sandbox'
        remote.start_sandbox.assert_awaited_once()


async def test_delete_still_archives_an_unselected_sibling_during_capture(
    candidate, remote, monkeypatch
):
    await _enqueue(candidate, remote)
    await candidate.session.commit()
    sibling_id = uuid4()
    sandbox_id = candidate.sandbox.id
    path = f'/workspace/project/{sibling_id.hex}'
    info_service = Mock(spec=AppConversationInfoService)
    info_service.get_app_conversation_info.return_value = AppConversationInfo(
        id=sibling_id,
        sandbox_id=sandbox_id,
        created_by_user_id=None,
        tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: path},
    )
    info_service.count_conversations_by_sandbox_id.return_value = 1
    service = Mock(spec=AppConversationService)
    service.delete_app_conversation.return_value = True
    monkeypatch.setattr(
        remote, 'archive_conversation_workspace', AsyncMock(return_value=True)
    )
    finished = asyncio.Event()
    finalize = app_conversation_router._finalize_sandbox_delete

    async def signal_finalizer(*args, **kwargs):
        try:
            await finalize(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(
        app_conversation_router, '_finalize_sandbox_delete', signal_finalizer
    )

    await app_conversation_router.delete_app_conversation(
        Request({'type': 'http'}),
        str(sibling_id),
        service,
        info_service,
        remote,
        candidate.session,
        remote.httpx_client,
    )

    await asyncio.wait_for(finished.wait(), timeout=5)
    remote.archive_conversation_workspace.assert_awaited_once_with(
        sandbox_id, conversation_id=sibling_id.hex, workspace_path=path
    )
    remote._get_runtime.assert_not_awaited()
