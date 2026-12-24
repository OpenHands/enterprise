from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.sandbox.sandbox_store import (
    REMOTE_BACKEND,
    get_stored_sandbox,
)
from openhands.app_server.user.specifiy_user_context import SpecifyUserContext
from server.workspace_capture import policy
from server.workspace_capture.contract import SOURCE_WINDOW, Capture
from storage.base import Base
from storage.stored_conversation_metadata import StoredConversationMetadata

WAITING = 'waiting'
PREPARED = 'prepared'
COPYING = 'copying'
STAGED = 'staged'
PUBLISHED = 'published'
ERASING = 'erasing'
ACQUIRING = (WAITING, PREPARED, COPYING)


class DeleteCapture(Base):
    __tablename__ = 'workspace_delete_capture'
    __table_args__ = (
        Index('ix_workspace_delete_due', 'next_attempt_at'),
        Index('ix_workspace_delete_sandbox', 'sandbox_id'),
    )
    conversation_id: Mapped[UUID] = mapped_column(primary_key=True)
    sandbox_id: Mapped[str] = mapped_column(String(63))
    owner_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('user.id', ondelete='SET NULL')
    )
    workspace_path: Mapped[str] = mapped_column(String(128))
    runtime_id: Mapped[str | None] = mapped_column(String(40))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    released: Mapped[bool]
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int]

    @property
    def capture(self) -> Capture:
        if not self.runtime_id:
            raise ValueError('Missing runtime identity')
        return Capture(
            key=Capture.key_for(self.conversation_id, self.sandbox_id),
            conversation_id=self.conversation_id,
            sandbox_id=self.sandbox_id,
            runtime_id=self.runtime_id,
            workspace_path=self.workspace_path,
            requested_at=self.requested_at,
            expires_at=self.expires_at,
        )


async def enqueue(
    session: AsyncSession, sandbox: SandboxService, info: AppConversationInfo
) -> bool:
    grant = policy.grant_for(info.id)
    if not grant or not info.sandbox_id:
        return False

    from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService

    if (
        not isinstance(sandbox, RemoteSandboxService)
        or isinstance(sandbox.user_context, SpecifyUserContext)
        or await sandbox.user_context.get_user_id() != str(grant.owner_id)
    ):
        return False
    if not await get_stored_sandbox(
        session, sandbox.user_context, REMOTE_BACKEND, info.sandbox_id, for_update=True
    ):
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
        return bool(await session.get(DeleteCapture, info.id))

    path = await policy.eligible(session, info.id, info.sandbox_id, grant)
    if not path:
        return False

    now = datetime.now(UTC)
    await session.execute(
        insert(DeleteCapture)
        .values(
            conversation_id=info.id,
            owner_id=grant.owner_id,
            sandbox_id=info.sandbox_id,
            workspace_path=path,
            requested_at=now,
            expires_at=grant.expires_at,
            status=WAITING,
            next_attempt_at=now,
            released=False,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[DeleteCapture.conversation_id])
    )
    return True


async def needs_source(session: AsyncSession, sandbox_id: str) -> bool:
    if not policy.enabled():
        return False
    now = datetime.now(UTC)
    return bool(
        await session.scalar(
            select(
                exists().where(
                    DeleteCapture.sandbox_id == sandbox_id,
                    DeleteCapture.status.in_(ACQUIRING),
                    DeleteCapture.requested_at > now - SOURCE_WINDOW,
                    DeleteCapture.expires_at > now,
                    DeleteCapture.owner_id.is_not(None),
                )
            )
        )
    )
