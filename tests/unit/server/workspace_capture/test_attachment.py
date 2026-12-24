import asyncio
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
    SandboxGroupingStrategy,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
    StoredAppConversationStartTask,
)
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxInfo, SandboxStatus
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.user.user_context import UserContext
from server.workspace_capture import handoff
from server.workspace_capture.contract import SOURCE_WINDOW

from .conftest import GRANTS_ENV, Candidate


@pytest.fixture
def make_launch(candidate: Candidate, async_session_maker, monkeypatch):
    monkeypatch.setattr(
        'storage.gitlab_relay_lease_store.a_session_maker', async_session_maker
    )
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    owner = str(candidate.grant.owner_id)
    user_context = Mock(spec=UserContext)
    user_context.get_user_id.return_value = owner
    user_context.get_effective_org_id = AsyncMock(return_value=candidate.grant.owner_id)
    user_context.get_agent_profile_sandbox_spec_id.return_value = None
    sandbox = SandboxInfo(
        id=candidate.sandbox.id,
        created_by_user_id=owner,
        credential_org_id=candidate.grant.owner_id,
        sandbox_spec_id=candidate.sandbox.sandbox_spec_id,
        status=SandboxStatus.RUNNING,
        session_api_key='test',
    )

    def build(session: AsyncSession, *, explicit: bool = True):
        remote = Mock(
            spec=RemoteSandboxService, user_context=user_context, db_session=session
        )
        remote.get_sandbox.return_value = sandbox
        service = LiveStatusAppConversationService(
            user_context=user_context,
            app_conversation_info_service=Mock(),
            app_conversation_start_task_service=SQLAppConversationStartTaskService(
                session, owner
            ),
            event_callback_service=Mock(),
            event_service=Mock(),
            sandbox_service=remote,
            sandbox_spec_service=Mock(),
            jwt_service=Mock(),
            pending_message_service=Mock(),
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=5,
            httpx_client=Mock(),
            web_url=None,
            openhands_provider_base_url=None,
            access_token_hard_timeout=None,
            init_git_in_empty_workspace=False,
            sandbox_grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
        )
        service._find_running_sandbox_for_user = AsyncMock(return_value=sandbox)
        task = AppConversationStartTask(
            created_by_user_id=owner,
            request=AppConversationStartRequest(
                sandbox_id=sandbox.id if explicit else None
            ),
        )
        return service, task

    return build


def _info(candidate: Candidate) -> AppConversationInfo:
    return AppConversationInfo(
        id=candidate.id,
        sandbox_id=candidate.sandbox.id,
        created_by_user_id=str(candidate.grant.owner_id),
    )


async def test_grouping_skips_pending_and_selected_sandboxes(
    candidate, make_launch, monkeypatch
):
    session = candidate.session
    service, _ = make_launch(session)
    sandbox = service.sandbox_service.get_sandbox.return_value
    other = sandbox.model_copy(update={'id': 'other-sandbox'})
    candidates = [sandbox, other]
    assert await handoff.available_for_grouping(session, candidates) == [other]
    assert await handoff.enqueue(session, service.sandbox_service, _info(candidate))
    monkeypatch.setenv(GRANTS_ENV, '{}')
    assert await handoff.available_for_grouping(session, candidates) == [other]
    row = await session.get(handoff.DeleteCapture, candidate.id)
    row.released = True
    await session.flush()
    assert await handoff.available_for_grouping(session, candidates) == candidates


@pytest.mark.parametrize('explicit', [True, False], ids=['explicit', 'grouped'])
async def test_attach_holds_sandbox_lock_until_reservation_is_committed(
    candidate, make_launch, async_session_maker, monkeypatch, explicit
):
    info = _info(candidate)
    async with async_session_maker() as session:
        service, task = make_launch(session, explicit=explicit)
        tasks = service.app_conversation_start_task_service
        save = tasks.save_app_conversation_start_task
        saving = asyncio.Event()
        proceed = asyncio.Event()

        async def hold_save(task):
            saving.set()
            await proceed.wait()
            return await save(task)

        monkeypatch.setattr(tasks, 'save_app_conversation_start_task', hold_save)
        async with aclosing(service._wait_for_sandbox_start(task)) as start:
            update = asyncio.create_task(anext(start))
            try:
                await asyncio.wait_for(saving.wait(), timeout=5)
                with pytest.raises(DBAPIError) as error:
                    async with candidate.session.begin_nested():
                        await candidate.session.execute(
                            select(StoredSandbox.id)
                            .where(StoredSandbox.id == info.sandbox_id)
                            .with_for_update(nowait=True)
                        )
                assert error.value.orig.sqlstate == '55P03'
                assert not await handoff.active_start(
                    candidate.session, info.sandbox_id
                )
            finally:
                proceed.set()
                reservation = await asyncio.wait_for(update, timeout=5)

            assert (
                reservation.status == AppConversationStartTaskStatus.WAITING_FOR_SANDBOX
            )
            assert await handoff.active_start(candidate.session, info.sandbox_id)
            with pytest.raises(handoff.CaptureConflict) as conflict:
                await asyncio.wait_for(
                    handoff.enqueue(candidate.session, service.sandbox_service, info),
                    timeout=5,
                )
            assert conflict.value.status_code == 409
            assert conflict.value.headers == {'Retry-After': '5'}
            assert not await handoff.has_handoff(
                candidate.session, info.id, info.sandbox_id
            )
            assert await candidate.session.get(handoff.DeleteCapture, info.id) is None
            service.sandbox_service.wait_for_sandbox_running.assert_not_awaited()


@pytest.mark.parametrize(
    ('capture_status', 'grants'),
    [(handoff.WAITING, 'selected'), (handoff.STAGED, '{}')],
)
async def test_attach_refused_until_capture_releases_sandbox(
    candidate, make_launch, monkeypatch, capture_status, grants
):
    session = candidate.session
    info = _info(candidate)
    service, task = make_launch(session)
    assert await handoff.enqueue(session, service.sandbox_service, info)
    capture = await session.get(handoff.DeleteCapture, info.id)
    capture.status = capture_status
    await session.commit()
    if grants == '{}':
        monkeypatch.setenv(GRANTS_ENV, grants)

    async with aclosing(service._wait_for_sandbox_start(task)) as start:
        with pytest.raises(
            SandboxError, match='Workspace capture pending|workspace capture pending'
        ):
            await anext(start)
    service.sandbox_service.resume_sandbox.assert_not_awaited()
    service.sandbox_service.wait_for_sandbox_running.assert_not_awaited()
    assert not await handoff.active_start(session, info.sandbox_id)

    capture.released = True
    await session.commit()
    async with aclosing(service._wait_for_sandbox_start(task)) as start:
        assert (await anext(start)).sandbox_id == info.sandbox_id


async def test_attach_refused_if_selected_sandbox_disappears(candidate, make_launch):
    session = candidate.session
    service, task = make_launch(session)
    await session.delete(candidate.sandbox)
    await session.commit()

    async with aclosing(service._wait_for_sandbox_start(task)) as start:
        with pytest.raises(SandboxError, match='Sandbox not found'):
            await anext(start)
    service.sandbox_service.wait_for_sandbox_running.assert_not_awaited()


async def test_only_fresh_unfinished_start_tasks_are_active(async_session_maker):
    now = datetime.now(UTC)
    stale = now - SOURCE_WINDOW - timedelta(seconds=1)
    cases = (
        (
            'new',
            AppConversationStartTaskStatus.WAITING_FOR_SANDBOX,
            now,
            None,
            None,
            True,
        ),
        (
            'progress',
            AppConversationStartTaskStatus.PREPARING_REPOSITORY,
            stale,
            now,
            None,
            True,
        ),
        (
            'stale',
            AppConversationStartTaskStatus.WAITING_FOR_SANDBOX,
            stale,
            None,
            None,
            False,
        ),
        (
            'stalled',
            AppConversationStartTaskStatus.PREPARING_REPOSITORY,
            stale,
            stale,
            None,
            False,
        ),
        ('ready', AppConversationStartTaskStatus.READY, now, None, None, False),
        ('error', AppConversationStartTaskStatus.ERROR, now, None, None, False),
        (
            'deleted',
            AppConversationStartTaskStatus.WAITING_FOR_SANDBOX,
            now,
            None,
            now,
            False,
        ),
    )
    async with async_session_maker() as session:
        session.add_all(
            StoredAppConversationStartTask(
                id=uuid4(),
                created_by_user_id=str(uuid4()),
                sandbox_id=sandbox_id,
                status=state,
                created_at=created,
                updated_at=updated,
                deleted_at=deleted,
                request=AppConversationStartRequest(),
            )
            for sandbox_id, state, created, updated, deleted, _ in cases
        )
        await session.commit()
        for sandbox_id, _, _, _, _, active in cases:
            assert await handoff.active_start(session, sandbox_id) == active, sandbox_id
        assert not await handoff.active_start(session, 'unrelated')
