import asyncio
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from google.cloud.storage.client import Client as StorageClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.config import get_sandbox_service
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_store import (
    REMOTE_BACKEND,
    StoredSandbox,
    get_stored_sandbox,
)
from openhands.app_server.services.db_session import get_db_session
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import (
    USER_CONTEXT_ATTR,
    SpecifyUserContext,
)
from server.workspace_capture import policy
from server.workspace_capture.contract import (
    DESTINATION_ENV,
    SOURCE_WINDOW,
    destination,
)
from server.workspace_capture.handoff import (
    ACQUIRING,
    COPYING,
    COVERED,
    ERASING,
    PREPARED,
    PUBLISHED,
    STAGED,
    WAITING,
    WorkspaceCapture,
    active_start,
    enqueue_pause,
    get_delete,
    has_live_references,
    needs_source,
)
from server.workspace_capture.inbox import Inbox
from server.workspace_capture.objects import RawStore, archive_receipt
from storage.user import User

_logger = logging.getLogger(__name__)
FAILED = 'failed'
SWEEP = 'sweep'
LEASE = timedelta(minutes=5)
# A collector can already be uploading when the inbox entry is revoked.
UPLOAD_GRACE = timedelta(minutes=12)
PAUSE_BATCH = 32


def _detached(runtime: dict[str, Any]) -> bool:
    return not runtime.get('degraded') and runtime.get('pod_status') in (
        'not found',
        'Not Found',
    )


def _pause_time(runtime: dict[str, Any], sandbox_id: str) -> datetime | None:
    runtime_id = runtime.get('runtime_id')
    if (
        runtime.get('session_id') != sandbox_id
        or runtime.get('status') != 'paused'
        or not _detached(runtime)
        or runtime.get('use_fuse_mount') is not False
        or not isinstance(runtime_id, str)
        or not re.fullmatch(r'[a-z0-9]{8,40}', runtime_id)
    ):
        return None
    try:
        paused = datetime.fromisoformat(runtime['last_state_change'])
        created = datetime.fromisoformat(runtime['created_at'])
        if created <= paused <= datetime.now(UTC):
            return paused
    except (ValueError, KeyError, TypeError):
        pass
    return None


async def discover_pauses(
    service: RemoteSandboxService, grants: dict[UUID, policy.Grant]
) -> None:
    ids = list(dict.fromkeys(grant.sandbox_id for grant in grants.values()))
    runtimes = await service._get_runtimes_batch(ids)
    for cid, grant in grants.items():
        runtime = runtimes.get(grant.sandbox_id, {})
        paused = _pause_time(runtime, grant.sandbox_id)
        if paused is not None:
            await enqueue_pause(
                service.db_session, cid, grant, runtime['runtime_id'], paused
            )
            await service.db_session.commit()


async def _scan_pauses() -> None:
    owners: dict[UUID, list[tuple[UUID, policy.Grant]]] = {}
    for cid, grant in policy.pause_grants().items():
        owners.setdefault(grant.owner_id, []).append((cid, grant))
    for owner, grants in owners.items():
        for start in range(0, len(grants), PAUSE_BATCH):
            state = InjectorState()
            batch = grants[start : start + PAUSE_BATCH]
            setattr(state, USER_CONTEXT_ATTR, SpecifyUserContext(str(owner)))
            try:
                async with asyncio.timeout(15), get_sandbox_service(state) as service:
                    if not isinstance(service, RemoteSandboxService):
                        raise RuntimeError('Expected remote backend')
                    await discover_pauses(service, dict(batch))
            except Exception as exc:
                _logger.warning(
                    'workspace_capture.pause_scan_failed error=%s', type(exc).__name__
                )


async def _monitor_pauses() -> None:
    while True:
        await _scan_pauses()
        await asyncio.sleep(10)


async def _current_pause(row: WorkspaceCapture, service: RemoteSandboxService) -> bool:
    try:
        runtime = await service._get_runtime(row.sandbox_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return False
        raise
    if runtime.get('degraded'):
        raise RuntimeError('Runtime status unavailable')
    return (
        runtime.get('runtime_id') == row.runtime_id
        and _pause_time(runtime, row.sandbox_id) == row.paused_at
    )


async def claim(session: AsyncSession) -> WorkspaceCapture | None:
    now = datetime.now(UTC)
    row = await session.scalar(
        select(WorkspaceCapture)
        .where(WorkspaceCapture.next_attempt_at <= now)
        .order_by(WorkspaceCapture.next_attempt_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row:
        row.next_attempt_at = now + LEASE
    await session.commit()
    return row


async def _join_pause(
    row: WorkspaceCapture,
    paused: datetime,
    service: RemoteSandboxService,
    store: RawStore,
) -> bool:
    session = service.db_session
    checkpoint = await session.scalar(
        select(WorkspaceCapture).where(
            WorkspaceCapture.conversation_id == row.conversation_id,
            WorkspaceCapture.sandbox_id == row.sandbox_id,
            WorkspaceCapture.sandbox_created_at == row.sandbox_created_at,
            WorkspaceCapture.runtime_id == row.runtime_id,
            WorkspaceCapture.paused_at == paused,
            WorkspaceCapture.owner_id == row.owner_id,
            WorkspaceCapture.workspace_path == row.workspace_path,
            WorkspaceCapture.raw_destination == row.raw_destination,
            WorkspaceCapture.expires_at == row.expires_at,
        )
    )
    if not checkpoint or not await _allowed(session, checkpoint):
        return False
    join_until = min(
        checkpoint.requested_at + SOURCE_WINDOW,
        row.requested_at + SOURCE_WINDOW - UPLOAD_GRACE,
    )
    if checkpoint.status in (*ACQUIRING, STAGED) and datetime.now(UTC) < join_until:
        _schedule(row, 10)
        return True
    if (
        checkpoint.status != PUBLISHED
        or checkpoint.archive_receipt is None
        or not await asyncio.to_thread(
            store.verified, checkpoint.capture, checkpoint.archive_receipt
        )
    ):
        return False
    if await _current_pause(checkpoint, service) and await _allowed(
        session, checkpoint
    ):
        row.status = COVERED
        await session.commit()
    else:
        _schedule(row, 1)
    return True


async def _prepare(
    row: WorkspaceCapture, service: RemoteSandboxService, store: RawStore
) -> None:
    session = service.db_session
    if row.paused_at is not None:
        row.status = PREPARED
        return
    runtime = await service._get_runtime(row.sandbox_id)
    if (
        runtime['session_id'] != row.sandbox_id
        or runtime.get('degraded')
        or (runtime['status'] == 'paused' and not _detached(runtime))
        or (row.runtime_id is not None and runtime['runtime_id'] != row.runtime_id)
        or datetime.fromisoformat(runtime['created_at']) > row.requested_at
        or runtime['status'] not in ('running', 'paused')
        or runtime.get('use_fuse_mount') is not False
    ):
        raise ValueError('Unsupported capture source')
    row.runtime_id = runtime['runtime_id']
    capture = row.capture
    paused = _pause_time(runtime, row.sandbox_id)
    if paused is not None and await _join_pause(row, paused, service, store):
        return
    if runtime['status'] == 'running':
        if await has_live_references(session, row.sandbox_id):
            await session.commit()
            response = await service.httpx_client.post(
                f'{runtime["url"].rstrip("/")}/api/conversations/{row.conversation_id}/interrupt',
                headers={'X-Session-API-Key': runtime['session_api_key']},
                timeout=10,
            )
            response.raise_for_status()
        elif not await service.pause_sandbox(
            row.sandbox_id, expected_runtime_id=capture.runtime_id
        ):
            raise RuntimeError('Pause failed')
    row.status = PREPARED
    await session.commit()


async def _cleanup_user(row: WorkspaceCapture, session: AsyncSession) -> str:
    if row.owner_id:
        return str(row.owner_id)
    stored = await session.get(StoredSandbox, row.sandbox_id)
    if (
        stored
        and stored.backend == REMOTE_BACKEND
        and stored.created_at <= row.requested_at
        and stored.credential_org_id
        and stored.created_by_user_id == str(stored.credential_org_id)
        and await session.get(User, stored.credential_org_id) is None
    ):
        return stored.created_by_user_id
    row.released = True
    return ''


async def _release(row: WorkspaceCapture, service: RemoteSandboxService) -> None:
    if row.paused_at is not None or row.status not in (
        PUBLISHED,
        COVERED,
        ERASING,
        SWEEP,
    ):
        return
    session = service.db_session
    stored = await get_stored_sandbox(
        session, service.user_context, REMOTE_BACKEND, row.sandbox_id, for_update=True
    )
    if (
        stored
        and not await has_live_references(session, row.sandbox_id)
        and not await active_start(session, row.sandbox_id)
        and not await needs_source(session, row.sandbox_id)
    ):
        await service.delete_sandbox(
            row.sandbox_id,
            expected_runtime_id=row.runtime_id,
            capture_requested_at=row.requested_at,
        )
    row.released = True
    await session.commit()


async def _allowed(session: AsyncSession, row: WorkspaceCapture) -> bool:
    grant = policy.grant_for(row.conversation_id)
    deleted = (
        row.paused_at is None
        or await get_delete(session, row.conversation_id) is not None
    )
    if (
        not grant
        or (row.paused_at is not None and not grant.pause)
        or grant.owner_id != row.owner_id
        or grant.sandbox_id != row.sandbox_id
        or grant.expires_at != row.expires_at
        or not await policy.retained(
            session,
            row.conversation_id,
            grant,
            sandbox_created_at=row.sandbox_created_at,
            deleted=deleted,
        )
    ):
        return False
    if row.status in ACQUIRING:
        path = await policy.eligible(
            session,
            row.conversation_id,
            row.sandbox_id,
            grant,
            deleted=deleted,
            paused_at=row.paused_at,
        )
        return path == row.workspace_path
    return True


def _schedule(row: WorkspaceCapture, seconds: int) -> None:
    row.attempts = 0
    row.next_attempt_at = min(
        datetime.now(UTC) + timedelta(seconds=seconds), row.expires_at
    )


class Worker:
    def __init__(self, inbox: Inbox, store: RawStore):
        self.inbox = inbox
        self.store = store

    async def advance(
        self, row: WorkspaceCapture, service: RemoteSandboxService
    ) -> None:
        session = service.db_session
        deadline = row.requested_at + SOURCE_WINDOW
        if row.status not in (ERASING, SWEEP) and not await _allowed(session, row):
            row.status = ERASING
        if row.status in ACQUIRING and datetime.now(UTC) >= deadline:
            row.status = FAILED
            _logger.error(
                'workspace_capture.source_expired key=%s',
                row.key,
            )
        await session.commit()

        if not row.released and row.status in (ERASING, SWEEP):
            async with asyncio.timeout(60):
                await _release(row, service)
        if row.raw_destination != os.environ.get(DESTINATION_ENV):
            raise ValueError('Capture destination changed')

        if row.status == WAITING:
            async with asyncio.timeout(45):
                await _prepare(row, service, self.store)
            if row.status == WAITING:
                return

        if row.paused_at is not None and row.status in (PREPARED, COPYING, FAILED):
            if not await _current_pause(row, service):
                _logger.warning('workspace_capture.pause_changed key=%s', row.key)
                row.status = ERASING
                await session.commit()

        if row.status == PREPARED:
            await asyncio.to_thread(self.inbox.submit, row.capture)
            row.status = COPYING
            _schedule(row, 10)
            return

        if row.status in (COPYING, FAILED):
            if row.status == FAILED and row.runtime_id:
                await asyncio.to_thread(self.inbox.remove, row.capture)
            if not row.runtime_id or not await asyncio.to_thread(
                self.store.staged, row.capture
            ):
                _schedule(row, 10 if row.status == COPYING else 300)
                return
            if row.paused_at is not None and not await _current_pause(row, service):
                row.status = ERASING
            else:
                row.status = STAGED
            await session.commit()

        if row.status == STAGED:
            await asyncio.to_thread(self.inbox.remove, row.capture)
            if await _allowed(session, row):
                record = await asyncio.to_thread(self.store.publish, row.capture)
                row.archive_receipt = archive_receipt(record)
                row.status = PUBLISHED
            else:
                row.status = ERASING
            await session.commit()

        if row.status in (ERASING, SWEEP):
            if row.runtime_id:
                try:
                    await asyncio.to_thread(self.inbox.remove, row.capture)
                finally:
                    await asyncio.to_thread(
                        self.store.erase, row.capture, row.archive_receipt
                    )
        if not row.released:
            async with asyncio.timeout(60):
                await _release(row, service)

        if row.status == ERASING and row.runtime_id:
            row.status = SWEEP
            row.next_attempt_at = datetime.now(UTC) + UPLOAD_GRACE
        elif row.status in (ERASING, SWEEP):
            await session.delete(row)
        else:
            _schedule(row, 300)

    async def once(self) -> bool:
        state = InjectorState()
        async with get_db_session(state) as session:
            row = await claim(session)
            if row is None:
                return False
            capture_id = row.id
            key = row.key
            before = row.status
            try:
                user = await _cleanup_user(row, session)
                setattr(state, USER_CONTEXT_ATTR, SpecifyUserContext(user))
                async with get_sandbox_service(state) as service:
                    if not isinstance(service, RemoteSandboxService):
                        raise RuntimeError('Expected remote backend')
                    await self.advance(row, service)
                await session.commit()
                if row.status != before or before == SWEEP:
                    _logger.info(
                        'workspace_capture.progress key=%s from=%s to=%s',
                        key,
                        before,
                        row.status if row in session else 'erased',
                    )
            except Exception as exc:
                await session.rollback()
                pending = await session.get(WorkspaceCapture, capture_id)
                if pending:
                    pending.attempts += 1
                    delay = min(60, 2 ** min(6, pending.attempts))
                    pending.next_attempt_at = datetime.now(UTC) + timedelta(
                        seconds=delay
                    )
                    _logger.warning(
                        'workspace_capture.retry key=%s status=%s attempts=%d error=%s',
                        key,
                        pending.status,
                        pending.attempts,
                        type(exc).__name__,
                    )
                    await session.commit()
            return True


async def run() -> None:
    if not policy.enabled():
        raise RuntimeError('Workspace capture is disabled')
    bucket = StorageClient(project=destination().project).bucket(destination().bucket)
    worker = Worker(Inbox(bucket), RawStore(bucket))
    _logger.info('workspace_capture.started')
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(_monitor_pauses())
        while True:
            try:
                if not await worker.once():
                    await asyncio.sleep(5)
            except Exception as exc:
                _logger.error(
                    'workspace_capture.worker_failed error=%s', type(exc).__name__
                )
                await asyncio.sleep(10)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
