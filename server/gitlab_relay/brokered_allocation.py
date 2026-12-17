"""Reserve the exact sandbox before start and reclaim it after a terminal run."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.sandbox.sandbox_store import (
    REMOTE_BACKEND,
    SandboxGitLabAccess,
    StoredSandbox,
)
from server.gitlab_relay.automation_attempt import (
    lock_automation_owner,
    require_active_attempt,
)
from storage.brokered_sandbox_allocation import BrokeredSandboxAllocation
from storage.database import a_session_maker

# Give an in-flight Runtime request time to settle before attempting a stop.
_START_STALE_AFTER = timedelta(minutes=15)


class BrokeredAllocationRefused(ValueError):
    """The allocation is closed, already reserved, or owned by another principal."""


class BrokeredReclaimPending(RuntimeError):
    """The exact allocation is not ready to be reclaimed yet."""


async def _allocation(
    session: AsyncSession, run_id: UUID, user_id: UUID, org_id: UUID
) -> BrokeredSandboxAllocation | None:
    row = await session.scalar(
        select(BrokeredSandboxAllocation)
        .where(BrokeredSandboxAllocation.run_id == run_id)
        .with_for_update()
    )
    if row is not None and (row.user_id, row.org_id) != (user_id, org_id):
        raise BrokeredAllocationRefused()
    return row


async def begin_brokered_allocation(run_id: UUID, user_id: UUID, org_id: UUID) -> str:
    async with a_session_maker() as session, session.begin():
        await require_active_attempt(session, user_id, org_id, run_id)
        if await _allocation(session, run_id, user_id, org_id) is not None:
            raise BrokeredAllocationRefused()
        sandbox_id = uuid4().hex
        session.add(
            BrokeredSandboxAllocation(
                run_id=run_id,
                user_id=user_id,
                org_id=org_id,
                sandbox_id=sandbox_id,
                state='allocating',
                start_done=False,
            )
        )
        return sandbox_id


async def mark_brokered_runtime_dispatch(
    session: AsyncSession, run_id: UUID, user_id: UUID, org_id: UUID, sandbox_id: str
) -> None:
    """Fence the Runtime request and commit it together with the sandbox row."""
    try:
        await lock_automation_owner(session, user_id)
        row = await _allocation(session, run_id, user_id, org_id)
        if (
            row is None
            or row.state != 'allocating'
            or row.sandbox_id != sandbox_id
            or row.dispatch_committed
        ):
            raise BrokeredAllocationRefused()
        row.dispatch_committed = True
        await session.commit()
    except BaseException:
        # The start finalizer acquires the owner lock from a separate session.
        await session.rollback()
        raise


async def mark_brokered_runtime_not_allocated(
    session: AsyncSession,
    run_id: UUID,
    user_id: UUID,
    org_id: UUID,
    sandbox: StoredSandbox,
) -> None:
    # Remove the stored sandbox on a confirmed pre-allocation refusal.
    try:
        await lock_automation_owner(session, user_id)
        row = await _allocation(session, run_id, user_id, org_id)
        if row is None or row.sandbox_id != sandbox.id:
            raise BrokeredAllocationRefused()
        row.dispatch_committed = False
        await session.delete(sandbox)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


async def finish_brokered_allocation(
    run_id: UUID, user_id: UUID, org_id: UUID, *, started: bool
) -> bool:
    async with a_session_maker() as session, session.begin():
        await lock_automation_owner(session, user_id)
        row = await _allocation(session, run_id, user_id, org_id)
        if row is None:
            raise BrokeredAllocationRefused()
        if row.state == 'reclaimed':
            return False
        keep = started and row.state == 'allocating'
        row.start_done = True
        row.runtime_seen = row.runtime_seen or started
        row.state = 'live' if keep else 'reclaiming'
        return keep


async def reclaim_brokered_allocation(
    run_id: UUID, user_id: UUID, org_id: UUID
) -> None:
    async with a_session_maker() as session, session.begin():
        await lock_automation_owner(session, user_id)
        row = await _allocation(session, run_id, user_id, org_id)
        if row is None:
            session.add(
                BrokeredSandboxAllocation(
                    run_id=run_id,
                    user_id=user_id,
                    org_id=org_id,
                    sandbox_id=None,
                    state='reclaimed',
                    start_done=True,
                )
            )
            return
        if row.state == 'reclaimed':
            return
        if not row.dispatch_committed:
            # The same row lock fences a sender that reaches the Runtime call late.
            row.state = 'reclaimed'
            return
        row.state = 'reclaiming'
        now: datetime = (await session.execute(select(func.now()))).scalar_one()
        pending = not row.start_done and now - row.started_at < _START_STALE_AFTER
        sandbox_id = row.sandbox_id
        require_presence = not row.runtime_seen
    if pending:
        raise BrokeredReclaimPending()
    assert sandbox_id is not None

    async def mark_seen() -> None:
        async with a_session_maker() as session, session.begin():
            if row := await _allocation(session, run_id, user_id, org_id):
                row.runtime_seen = True

    await _delete_bound_sandbox(
        sandbox_id,
        user_id,
        org_id,
        require_presence=require_presence,
        mark_seen=mark_seen,
    )
    async with a_session_maker() as session, session.begin():
        row = await _allocation(session, run_id, user_id, org_id)
        if row is not None:
            row.state = 'reclaimed'


async def _delete_bound_sandbox(
    sandbox_id: str,
    user_id: UUID,
    org_id: UUID,
    *,
    require_presence: bool,
    mark_seen: Callable[[], Awaitable[None]],
) -> None:
    from server.gitlab_relay.runtime_identity import _with_remote_sandbox_service

    async def delete(service):
        sandbox = await service.db_session.get(StoredSandbox, sandbox_id)
        if sandbox is None:
            await _require_confirmed_absence(service, sandbox_id, require_presence)
            return
        if (
            sandbox.backend != REMOTE_BACKEND
            or sandbox.created_by_user_id != str(user_id)
            or sandbox.credential_org_id != org_id
            or sandbox.gitlab_access
            not in (
                SandboxGitLabAccess.BROKERED.value,
                SandboxGitLabAccess.BROKERED_GITHUB.value,
            )
        ):
            raise BrokeredAllocationRefused()
        if require_presence:
            try:
                await service.confirm_brokered_runtime_exists(sandbox_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    # A Runtime request that may have been sent can still allocate.
                    raise BrokeredReclaimPending() from None
                raise
            await mark_seen()
        if not await service.delete_sandbox(sandbox_id):
            await _require_confirmed_absence(service, sandbox_id, False)
        await service.db_session.commit()

    await _with_remote_sandbox_service(delete)


async def _require_confirmed_absence(service, sandbox_id: str, require_presence: bool):
    if require_presence:
        raise BrokeredReclaimPending()
    try:
        await service.confirm_brokered_runtime_exists(sandbox_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return
        raise
    # A missing Enterprise row does not authorize deleting a surviving Runtime.
    raise BrokeredReclaimPending()
