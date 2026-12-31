from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
    StoredWorkspaceAssignment,
)
from openhands.app_server.sandbox.sandbox_store import StoredSandbox


@pytest.mark.asyncio
async def test_assignment_survives_task_purge_and_follows_sandbox(
    async_session_maker, monkeypatch
):
    monkeypatch.setenv('RUNTIME_DIRECT_CAPTURE_ENABLED', '1')
    started_at = datetime(2026, 12, 12, 12, tzinfo=timezone(timedelta(hours=2)))
    sandbox_id = uuid4().hex
    task = AppConversationStartTask(
        created_by_user_id=str(uuid4()),
        request=AppConversationStartRequest(sandbox_id=sandbox_id),
        created_at=started_at,
    )

    async with async_session_maker() as session:
        sandbox = StoredSandbox(id=sandbox_id, sandbox_spec_id='test')
        session.add(sandbox)
        service = SQLAppConversationStartTaskService(session=session)
        await service.save_app_conversation_start_task(task)
        assert await session.scalar(select(StoredWorkspaceAssignment)) is None

        task.sandbox_id = sandbox_id
        task.sandbox_from_warm_pool = False
        task.status = AppConversationStartTaskStatus.WAITING_FOR_SANDBOX
        await service.save_app_conversation_start_task(task)
        async with async_session_maker() as reader:
            assigned = await reader.get(
                StoredWorkspaceAssignment, (sandbox_id, task.id)
            )
            assert assigned is not None
            assert assigned.created_at == datetime(2026, 12, 12, 10)
            assert assigned.allocated is True
            assert assigned.app_conversation_id is None

        task.status = AppConversationStartTaskStatus.ERROR
        await service.save_app_conversation_start_task(task)
        assert (
            await service.delete_start_tasks_older_than(
                datetime(2026, 12, 13, tzinfo=UTC), batch_size=1
            )
            == 1
        )
        assert await service.get_app_conversation_start_task(task.id) is None
        assert (
            await session.scalar(select(StoredWorkspaceAssignment.start_id)) == task.id
        )

        await session.delete(sandbox)
        await session.commit()
        assert await session.scalar(select(StoredWorkspaceAssignment.start_id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('from_warm_pool', [None, True])
async def test_completed_assignment_keeps_original_identity(
    async_session_maker, monkeypatch, from_warm_pool
):
    monkeypatch.setenv('RUNTIME_DIRECT_CAPTURE_ENABLED', 'true')
    sandbox_id = uuid4().hex
    original_id = uuid4()
    started_at = datetime(2026, 12, 12, 12, tzinfo=UTC)
    task = AppConversationStartTask(
        created_by_user_id=str(uuid4()),
        request=AppConversationStartRequest(),
        created_at=started_at,
        sandbox_id=sandbox_id,
        sandbox_from_warm_pool=from_warm_pool,
        status=AppConversationStartTaskStatus.STARTING_CONVERSATION,
        app_conversation_id=original_id,
    )

    async with async_session_maker() as session:
        session.add(StoredSandbox(id=sandbox_id, sandbox_spec_id='test'))
        service = SQLAppConversationStartTaskService(session=session)
        await service.save_app_conversation_start_task(task)
        pending = await session.get(StoredWorkspaceAssignment, (sandbox_id, task.id))
        assert pending is not None
        assert pending.app_conversation_id is None

        task.status = AppConversationStartTaskStatus.READY
        await service.save_app_conversation_start_task(task)
        assert (
            await service.delete_start_tasks_older_than(
                datetime(2026, 12, 13, tzinfo=UTC)
            )
            == 1
        )

        task.app_conversation_id = uuid4()
        task.sandbox_from_warm_pool = False if from_warm_pool is None else None
        task.created_at += timedelta(minutes=1)
        await service.save_app_conversation_start_task(task)
        await session.refresh(pending)
        assert pending.app_conversation_id == original_id
        assert pending.created_at == started_at.replace(tzinfo=None)
        assert pending.allocated is (from_warm_pool is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('flag', 'backend'), [('true', 'docker'), ('false', 'remote'), ('true', None)]
)
async def test_record_assignment_only_for_enabled_remote_sandboxes(
    async_session_maker, monkeypatch, flag, backend
):
    monkeypatch.setenv('RUNTIME_DIRECT_CAPTURE_ENABLED', flag)
    sandbox_id = uuid4().hex
    task = AppConversationStartTask(
        created_by_user_id=str(uuid4()),
        request=AppConversationStartRequest(),
        sandbox_id=sandbox_id,
        status=AppConversationStartTaskStatus.WAITING_FOR_SANDBOX,
    )

    async with async_session_maker() as session:
        if backend is not None:
            session.add(
                StoredSandbox(id=sandbox_id, sandbox_spec_id='test', backend=backend)
            )
        service = SQLAppConversationStartTaskService(session=session)
        await service.save_app_conversation_start_task(task)
        assert await session.scalar(select(StoredWorkspaceAssignment)) is None
