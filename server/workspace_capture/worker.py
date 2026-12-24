import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

from google.cloud.storage.client import Client as StorageClient
from sqlalchemy import exists, select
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
    Capture,
    destination,
)
from server.workspace_capture.handoff import (
    ACQUIRING,
    COPYING,
    ERASING,
    PREPARED,
    PUBLISHED,
    STAGED,
    WAITING,
    DeleteCapture,
    active_start,
    needs_source,
)
from server.workspace_capture.inbox import Inbox
from server.workspace_capture.objects import RawStore
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.user import User

_logger = logging.getLogger(__name__)
FAILED = 'failed'
SWEEP = 'sweep'
LEASE = timedelta(minutes=5)
# A collector can already be uploading when the inbox entry is revoked.
UPLOAD_GRACE = timedelta(minutes=12)


async def claim(session: AsyncSession) -> DeleteCapture | None:
    now = datetime.now(UTC)
    row = await session.scalar(
        select(DeleteCapture)
        .where(DeleteCapture.next_attempt_at <= now)
        .order_by(DeleteCapture.next_attempt_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row:
        row.next_attempt_at = now + LEASE
    await session.commit()
    return row


async def _shared(session: AsyncSession, sandbox_id: str) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    StoredConversationMetadata.sandbox_id == sandbox_id,
                    StoredConversationMetadata.deleted_at.is_(None),
                )
            )
        )
    )


async def _prepare(row: DeleteCapture, service: RemoteSandboxService) -> None:
    session = service.db_session
    runtime = await service._get_runtime(row.sandbox_id)
    if (
        runtime['session_id'] != row.sandbox_id
        or (row.runtime_id is not None and runtime['runtime_id'] != row.runtime_id)
        or datetime.fromisoformat(runtime['created_at']) > row.requested_at
        or runtime['status'] not in ('running', 'paused')
        or runtime.get('use_fuse_mount')
    ):
        raise ValueError('Unsupported capture source')
    row.runtime_id = runtime['runtime_id']
    capture = row.capture
    if runtime['status'] == 'running':
        if await _shared(session, row.sandbox_id):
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


async def _cleanup_user(row: DeleteCapture, session: AsyncSession) -> str:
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


async def _release(row: DeleteCapture, service: RemoteSandboxService) -> None:
    session = service.db_session
    stored = await get_stored_sandbox(
        session, service.user_context, REMOTE_BACKEND, row.sandbox_id, for_update=True
    )
    if (
        stored
        and not await _shared(session, row.sandbox_id)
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


async def _allowed(session: AsyncSession, row: DeleteCapture) -> bool:
    grant = policy.grant_for(row.conversation_id)
    if (
        not grant
        or grant.owner_id != row.owner_id
        or grant.sandbox_id != row.sandbox_id
        or grant.expires_at != row.expires_at
        or not await policy.retained(session, row.conversation_id, grant)
    ):
        return False
    if row.status in ACQUIRING and not row.released:
        path = await policy.eligible(
            session, row.conversation_id, row.sandbox_id, grant, deleted=True
        )
        return path == row.workspace_path
    return True


def _schedule(row: DeleteCapture, seconds: int) -> None:
    row.attempts = 0
    row.next_attempt_at = min(
        datetime.now(UTC) + timedelta(seconds=seconds), row.expires_at
    )


class Worker:
    def __init__(self, inbox: Inbox, store: RawStore):
        self.inbox = inbox
        self.store = store

    async def advance(self, row: DeleteCapture, service: RemoteSandboxService) -> None:
        session = service.db_session
        if row.raw_destination != os.environ.get(DESTINATION_ENV):
            raise ValueError('Capture destination changed')
        if row.status not in (ERASING, SWEEP) and not await _allowed(session, row):
            row.status = ERASING
        deadline = row.requested_at + SOURCE_WINDOW
        if row.status in ACQUIRING and datetime.now(UTC) >= deadline:
            row.status = FAILED
            _logger.error(
                'workspace_capture.source_expired key=%s',
                Capture.key_for(row.conversation_id, row.sandbox_id),
            )
        await session.commit()

        if row.status == WAITING:
            async with asyncio.timeout(45):
                await _prepare(row, service)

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
                if (
                    row.status == FAILED
                    and not row.released
                    and datetime.now(UTC) >= deadline + UPLOAD_GRACE
                ):
                    async with asyncio.timeout(60):
                        await _release(row, service)
                _schedule(row, 10 if row.status == COPYING else 300)
                return
            row.status = STAGED
            await session.commit()

        try:
            if row.status in (ERASING, SWEEP):
                if row.runtime_id:
                    await asyncio.to_thread(self.inbox.remove, row.capture)
                    await asyncio.to_thread(self.store.erase, row.capture)
            elif row.status == STAGED:
                await asyncio.to_thread(self.inbox.remove, row.capture)
                await asyncio.to_thread(self.store.publish, row.capture)
                row.status = PUBLISHED
                await session.commit()
        finally:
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
            cid = row.conversation_id
            key = Capture.key_for(cid, row.sandbox_id)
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
                pending = await session.get(DeleteCapture, cid)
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
