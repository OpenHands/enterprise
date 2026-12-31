import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    and_,
    exists,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
)
from openhands.app_server.app_conversation.app_conversation_start_task_service import (
    AppConversationStartTaskService,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
    StoredAppConversationStartTask,
)
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.sandbox_models import SandboxInfo
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.sandbox.sandbox_store import (
    REMOTE_BACKEND,
    StoredSandbox,
    get_stored_sandbox,
)
from openhands.app_server.user.specifiy_user_context import SpecifyUserContext
from server.workspace_capture import policy
from server.workspace_capture.contract import DESTINATION_ENV, SOURCE_WINDOW, Capture
from storage.base import Base
from storage.stored_conversation_metadata import StoredConversationMetadata

if TYPE_CHECKING:
    from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService

WAITING = 'waiting'
PREPARED = 'prepared'
COPYING = 'copying'
STAGED = 'staged'
PUBLISHED = 'published'
COVERED = 'covered'
ERASING = 'erasing'
ACQUIRING = (WAITING, PREPARED, COPYING)


class CaptureConflict(SandboxError):
    pass


class WorkspaceCapture(Base):
    __tablename__ = 'workspace_capture'
    __table_args__ = (
        Index('ix_workspace_delete_due', 'next_attempt_at'),
        Index('ix_workspace_delete_sandbox', 'sandbox_id'),
        Index(
            'uq_workspace_capture_delete',
            'conversation_id',
            unique=True,
            postgresql_where=text('paused_at IS NULL'),
        ),
        Index(
            'uq_workspace_capture_pause',
            'conversation_id',
            'runtime_id',
            'paused_at',
            unique=True,
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[UUID] = mapped_column()
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sandbox_id: Mapped[str] = mapped_column(String(63))
    sandbox_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    owner_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('user.id', ondelete='SET NULL')
    )
    workspace_path: Mapped[str] = mapped_column(String(128))
    raw_destination: Mapped[str] = mapped_column(String(512))
    archive_receipt: Mapped[dict[str, str] | None] = mapped_column(JSON)
    runtime_id: Mapped[str | None] = mapped_column(String(40))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    released: Mapped[bool]
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int]

    @property
    def key(self) -> str:
        return Capture.key_for(
            self.conversation_id, self.sandbox_id, self.runtime_id, self.paused_at
        )

    @property
    def capture(self) -> Capture:
        if not self.runtime_id:
            raise ValueError('Missing runtime identity')
        return Capture(
            key=self.key,
            conversation_id=self.conversation_id,
            sandbox_id=self.sandbox_id,
            runtime_id=self.runtime_id,
            workspace_path=self.workspace_path,
            requested_at=self.requested_at,
            expires_at=self.expires_at,
            paused_at=self.paused_at,
        )


async def get_delete(
    session: AsyncSession, conversation_id: UUID
) -> WorkspaceCapture | None:
    return await session.scalar(
        select(WorkspaceCapture).where(
            WorkspaceCapture.conversation_id == conversation_id,
            WorkspaceCapture.paused_at.is_(None),
        )
    )


async def enqueue(
    session: AsyncSession, sandbox: SandboxService, info: AppConversationInfo
) -> bool:
    grant = policy.grant_for(info.id)
    if not grant or info.sandbox_id != grant.sandbox_id:
        return False

    from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService

    if (
        not isinstance(sandbox, RemoteSandboxService)
        or isinstance(sandbox.user_context, SpecifyUserContext)
        or await sandbox.user_context.get_user_id() != str(grant.owner_id)
    ):
        return False
    stored = await get_stored_sandbox(
        session, sandbox.user_context, REMOTE_BACKEND, info.sandbox_id, for_update=True
    )
    if stored is None:
        return False

    current = await session.scalar(
        select(StoredConversationMetadata.conversation_id)
        .where(
            StoredConversationMetadata.conversation_id == str(info.id),
            StoredConversationMetadata.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if not current:
        return await get_delete(session, info.id) is not None

    path = await policy.eligible(session, info.id, info.sandbox_id, grant)
    if not path:
        return False
    if await active_start(session, info.sandbox_id):
        raise CaptureConflict(
            'Sandbox attachment is pending. Retry deletion.',
            status_code=409,
            headers={'Retry-After': '5'},
        )

    await _insert(session, info.id, grant, stored.created_at, path)
    return True


async def _insert(
    session: AsyncSession,
    conversation_id: UUID,
    grant: policy.Grant,
    sandbox_created_at: datetime,
    path: str,
    *,
    runtime_id: str | None = None,
    paused_at: datetime | None = None,
) -> None:
    now = datetime.now(UTC)
    await session.execute(
        insert(WorkspaceCapture)
        .values(
            conversation_id=conversation_id,
            owner_id=grant.owner_id,
            sandbox_id=grant.sandbox_id,
            sandbox_created_at=sandbox_created_at,
            runtime_id=runtime_id,
            paused_at=paused_at,
            workspace_path=path,
            raw_destination=os.environ[DESTINATION_ENV],
            requested_at=now,
            expires_at=grant.expires_at,
            status=WAITING,
            next_attempt_at=now,
            released=paused_at is not None,
            attempts=0,
        )
        .on_conflict_do_nothing()
    )


async def enqueue_pause(
    session: AsyncSession,
    conversation_id: UUID,
    grant: policy.Grant,
    runtime_id: str,
    paused_at: datetime,
) -> None:
    if not grant.pause or paused_at > datetime.now(UTC):
        return
    known = exists().where(
        WorkspaceCapture.conversation_id == conversation_id,
        WorkspaceCapture.runtime_id == runtime_id,
        WorkspaceCapture.paused_at == paused_at,
    )
    stored = await session.scalar(
        select(StoredSandbox)
        .where(
            StoredSandbox.id == grant.sandbox_id,
            StoredSandbox.backend == REMOTE_BACKEND,
            ~known,
        )
        .with_for_update(skip_locked=True)
    )
    if not stored or stored.created_at > paused_at:
        return
    path = await policy.eligible(
        session, conversation_id, grant.sandbox_id, grant, paused_at=paused_at
    )
    if path and not await active_start(session, grant.sandbox_id):
        await _insert(
            session,
            conversation_id,
            grant,
            stored.created_at,
            path,
            runtime_id=runtime_id,
            paused_at=paused_at,
        )


async def has_live_references(session: AsyncSession, sandbox_id: str) -> bool:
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


async def delete_start_tasks(
    session: AsyncSession, tasks: AppConversationStartTaskService, conversation_id: UUID
) -> None:
    if (
        not isinstance(tasks, SQLAppConversationStartTaskService)
        or tasks.session is not session
    ):
        raise CaptureConflict(
            'Capture requires a shared database session', status_code=503
        )
    await tasks.delete_app_conversation_start_tasks(conversation_id)


async def has_handoff(
    session: AsyncSession, conversation_id: UUID, sandbox_id: str
) -> bool:
    if not policy.enabled():
        return False
    return bool(
        await session.scalar(
            select(
                exists().where(
                    WorkspaceCapture.conversation_id == conversation_id,
                    WorkspaceCapture.sandbox_id == sandbox_id,
                    WorkspaceCapture.paused_at.is_(None),
                )
            )
        )
    )


async def active_start(session: AsyncSession, sandbox_id: str) -> bool:
    task = StoredAppConversationStartTask
    cutoff = datetime.now(UTC) - SOURCE_WINDOW
    return bool(
        await session.scalar(
            select(
                exists().where(
                    task.sandbox_id == sandbox_id,
                    task.deleted_at.is_(None),
                    or_(
                        task.status.is_(None),
                        task.status.not_in(
                            (
                                AppConversationStartTaskStatus.READY,
                                AppConversationStartTaskStatus.ERROR,
                            )
                        ),
                    ),
                    or_(
                        task.updated_at >= cutoff,
                        and_(task.updated_at.is_(None), task.created_at >= cutoff),
                    ),
                )
            )
        )
    )


async def pending_release(
    session: AsyncSession,
    sandbox_id: str,
    *,
    sandbox_created_at: datetime | None = None,
) -> bool:
    pending = exists().where(
        WorkspaceCapture.sandbox_id == sandbox_id,
        WorkspaceCapture.released.is_(False),
    )
    if sandbox_created_at is not None:
        pending = pending.where(WorkspaceCapture.requested_at >= sandbox_created_at)
    return bool(await session.scalar(select(pending)))


async def available_for_grouping(
    session: AsyncSession, candidates: list[SandboxInfo]
) -> list[SandboxInfo]:
    if not candidates or not policy.enabled():
        return candidates
    pending = set(
        await session.scalars(
            select(WorkspaceCapture.sandbox_id).where(
                WorkspaceCapture.sandbox_id.in_([item.id for item in candidates]),
                WorkspaceCapture.released.is_(False),
            )
        )
    )
    return [
        item
        for item in candidates
        if item.id not in pending and not policy.selected_sandbox(item.id)
    ]


async def reserve_attachment(
    sandbox: 'RemoteSandboxService',
    tasks: AppConversationStartTaskService,
    task: AppConversationStartTask,
) -> None:
    sandbox_id = task.sandbox_id
    if not sandbox_id or not policy.enabled():
        return
    if not policy.selected_sandbox(sandbox_id) and not await pending_release(
        sandbox.db_session, sandbox_id
    ):
        return
    if not isinstance(tasks, SQLAppConversationStartTaskService):
        raise SandboxError(
            'Sandbox attachment requires SQL start tasks', status_code=503
        )
    session = tasks.session
    async with session.begin_nested():
        stored = await get_stored_sandbox(
            session, sandbox.user_context, REMOTE_BACKEND, sandbox_id, for_update=True
        )
        if not stored:
            raise SandboxError(f'Sandbox not found: {sandbox_id}')
        if await pending_release(
            session, sandbox_id, sandbox_created_at=stored.created_at
        ):
            raise SandboxError('Sandbox workspace capture pending', status_code=409)
    await tasks.save_app_conversation_start_task(task)


async def needs_source(session: AsyncSession, sandbox_id: str) -> bool:
    if not policy.enabled():
        return False
    now = datetime.now(UTC)
    return bool(
        await session.scalar(
            select(
                exists().where(
                    WorkspaceCapture.sandbox_id == sandbox_id,
                    WorkspaceCapture.paused_at.is_(None),
                    WorkspaceCapture.released.is_(False),
                    WorkspaceCapture.status.not_in((PUBLISHED, COVERED, ERASING)),
                    WorkspaceCapture.expires_at > now,
                    WorkspaceCapture.owner_id.is_not(None),
                )
            )
        )
    )
