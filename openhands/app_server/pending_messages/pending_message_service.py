"""Service for managing pending messages in SQL database."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncGenerator
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import TypeAdapter
from sqlalchemy import (
    JSON,
    Boolean,
    ColumnElement,
    String,
    and_,
    delete,
    false,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.agent_server.models import ImageContent, TextContent
from openhands.app_server.pending_messages.pending_message_models import (
    PendingMessage,
    PendingMessageDeliveryStatus,
    PendingMessageResponse,
)
from openhands.app_server.services.injector import Injector, InjectorState
from openhands.app_server.utils.sql_utils import Base, UtcDateTime
from openhands.sdk.utils.models import DiscriminatedUnionMixin

# Type adapter for deserializing content from JSON
_content_type_adapter: TypeAdapter[list[TextContent | ImageContent]] = TypeAdapter(
    list[TextContent | ImageContent]
)

PENDING_MESSAGE_LIMIT = 10
_QUEUE_LOCK_NAMESPACE = 0x4F485051


class PendingMessageQueueFull(Exception):
    pass


class StoredPendingMessage(Base):
    """SQLAlchemy model for pending messages."""

    __tablename__ = 'pending_messages'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default='user')
    content: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now(), index=True
    )
    delivery_status: Mapped[str | None] = mapped_column(String(20))
    owner_retry_only: Mapped[bool] = mapped_column(Boolean, server_default=false())


class PendingMessageService(ABC):
    """Abstract service for managing pending messages."""

    @abstractmethod
    async def add_message(
        self,
        conversation_id: str,
        content: list[TextContent | ImageContent],
        role: str = 'user',
        *,
        message_id: UUID | None = None,
        record_request: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> PendingMessageResponse:
        """Queue a message for delivery when conversation becomes ready."""

    @abstractmethod
    async def get_pending_messages(
        self, conversation_id: str, *, active_only: bool = False
    ) -> list[PendingMessage]:
        """Get pending messages in delivery order."""

    @abstractmethod
    async def count_pending_messages(self, conversation_id: str) -> int:
        """Count messages awaiting automatic delivery."""

    @abstractmethod
    async def delete_message(self, conversation_id: str, message_id: str) -> None: ...

    @abstractmethod
    async def claim_message_delivery(
        self, conversation_id: str, message_id: str, *, owner_retry: bool = False
    ) -> bool: ...

    @abstractmethod
    async def allow_message_retry(
        self, conversation_id: str, message_id: str
    ) -> None: ...

    @abstractmethod
    async def resolve_message(self, conversation_id: str, message_id: str) -> bool: ...

    @abstractmethod
    async def delete_messages_for_conversation(self, conversation_id: str) -> int:
        """Delete all pending messages for a conversation, returning count deleted."""

    @abstractmethod
    async def update_conversation_id(
        self, old_conversation_id: str, new_conversation_id: str
    ) -> int:
        """Update conversation_id when task-id transitions to real conversation-id.

        Returns the number of messages updated.
        """


@dataclass
class SQLPendingMessageService(PendingMessageService):
    """SQL implementation of PendingMessageService."""

    db_session: AsyncSession

    @staticmethod
    def _claimable_delivery(owner_retry: bool = False) -> ColumnElement[bool]:
        retryable: ColumnElement[bool] = (
            StoredPendingMessage.delivery_status
            == PendingMessageDeliveryStatus.RETRYABLE
        )
        if not owner_retry:
            retryable = and_(
                retryable, StoredPendingMessage.owner_retry_only.is_(False)
            )
        return or_(StoredPendingMessage.delivery_status.is_(None), retryable)

    async def _lock_queue(self, conversation_id: str) -> None:
        await self.db_session.execute(
            text('SELECT pg_advisory_xact_lock(:namespace, hashtext(:queue_id))'),
            {'namespace': _QUEUE_LOCK_NAMESPACE, 'queue_id': conversation_id},
        )

    async def add_message(
        self,
        conversation_id: str,
        content: list[TextContent | ImageContent],
        role: str = 'user',
        *,
        message_id: UUID | None = None,
        record_request: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> PendingMessageResponse:
        """Queue a message for delivery when conversation becomes ready."""
        # Create the pending message
        pending_message = PendingMessage(
            id=str(message_id or uuid4()),
            conversation_id=conversation_id,
            role=role,
            content=content,
        )

        await self._lock_queue(conversation_id)
        position = await self._count_active_messages(conversation_id)
        existing = (
            await self.db_session.get(StoredPendingMessage, pending_message.id)
            if message_id is not None
            else None
        )
        if position >= PENDING_MESSAGE_LIMIT:
            if existing is None or existing.conversation_id != conversation_id:
                await self.db_session.rollback()
                raise PendingMessageQueueFull

        if record_request is not None:
            try:
                await record_request(self.db_session)
            except Exception:
                await self.db_session.rollback()
                raise

        # Serialize content to JSON-compatible format for storage
        content_json = [item.model_dump() for item in content]

        # Store in database
        stored_message = StoredPendingMessage(
            id=str(pending_message.id),
            conversation_id=conversation_id,
            role=role,
            content=content_json,
            created_at=pending_message.created_at,
        )
        if message_id is not None and existing is None:
            inserted = await self.db_session.scalar(
                insert(StoredPendingMessage)
                .values(
                    id=stored_message.id,
                    conversation_id=conversation_id,
                    role=role,
                    content=content_json,
                    created_at=stored_message.created_at,
                )
                .on_conflict_do_nothing(index_elements=[StoredPendingMessage.id])
                .returning(StoredPendingMessage.id)
            )
            if inserted is None:
                existing = await self.db_session.get(
                    StoredPendingMessage, stored_message.id
                )
                if existing is None:
                    await self.db_session.rollback()
                    raise ValueError('Pending message identity conflicts')
        elif message_id is None:
            self.db_session.add(stored_message)
        if existing is not None:
            if (
                existing.conversation_id != conversation_id
                or existing.role != role
                or existing.content != content_json
            ):
                await self.db_session.rollback()
                raise ValueError('Pending message identity conflicts')
            position = max(0, position - 1)
        await self.db_session.commit()

        return PendingMessageResponse(
            id=pending_message.id,
            queued=True,
            position=position + 1,
        )

    async def get_pending_messages(
        self, conversation_id: str, *, active_only: bool = False
    ) -> list[PendingMessage]:
        """Get pending messages in delivery order."""
        delivery = (
            self._claimable_delivery()
            if active_only
            else StoredPendingMessage.delivery_status.is_distinct_from(
                PendingMessageDeliveryStatus.RESOLVED
            )
        )
        stmt = (
            select(StoredPendingMessage)
            .where(StoredPendingMessage.conversation_id == conversation_id, delivery)
            .order_by(StoredPendingMessage.created_at.asc())
        )
        result = await self.db_session.execute(stmt)
        stored_messages = result.scalars().all()

        return [
            PendingMessage(
                id=msg.id,
                conversation_id=msg.conversation_id,
                role=msg.role,
                content=_content_type_adapter.validate_python(msg.content),
                created_at=msg.created_at,
                delivery_status=(
                    PendingMessageDeliveryStatus(msg.delivery_status)
                    if msg.delivery_status is not None
                    else None
                ),
            )
            for msg in stored_messages
        ]

    async def count_pending_messages(self, conversation_id: str) -> int:
        """Count messages awaiting automatic delivery."""
        return await self._count_active_messages(conversation_id)

    async def _count_active_messages(self, conversation_id: str) -> int:
        stmt = select(func.count()).where(
            StoredPendingMessage.conversation_id == conversation_id,
            self._claimable_delivery(),
        )
        return await self.db_session.scalar(stmt) or 0

    async def delete_message(self, conversation_id: str, message_id: str) -> None:
        await self.db_session.execute(
            delete(StoredPendingMessage).where(
                StoredPendingMessage.conversation_id == conversation_id,
                StoredPendingMessage.id == message_id,
            )
        )
        await self.db_session.commit()

    async def resolve_message(self, conversation_id: str, message_id: str) -> bool:
        resolved = await self.db_session.scalar(
            update(StoredPendingMessage)
            .where(
                StoredPendingMessage.conversation_id == conversation_id,
                StoredPendingMessage.id == message_id,
                StoredPendingMessage.delivery_status.in_(
                    (
                        PendingMessageDeliveryStatus.UNCONFIRMED,
                        PendingMessageDeliveryStatus.RETRYABLE,
                        PendingMessageDeliveryStatus.RESOLVED,
                    )
                ),
            )
            .values(delivery_status=PendingMessageDeliveryStatus.RESOLVED)
            .returning(StoredPendingMessage.id)
        )
        await self.db_session.commit()
        return resolved is not None

    async def claim_message_delivery(
        self, conversation_id: str, message_id: str, *, owner_retry: bool = False
    ) -> bool:
        claimed = await self.db_session.scalar(
            update(StoredPendingMessage)
            .where(
                StoredPendingMessage.conversation_id == conversation_id,
                StoredPendingMessage.id == message_id,
                self._claimable_delivery(owner_retry=owner_retry),
            )
            .values(
                delivery_status=PendingMessageDeliveryStatus.UNCONFIRMED,
                owner_retry_only=False,
            )
            .returning(StoredPendingMessage.id)
        )
        await self.db_session.commit()
        return claimed is not None

    async def allow_message_retry(self, conversation_id: str, message_id: str) -> None:
        await self._lock_queue(conversation_id)
        active = await self._count_active_messages(conversation_id)
        await self.db_session.execute(
            update(StoredPendingMessage)
            .where(
                StoredPendingMessage.conversation_id == conversation_id,
                StoredPendingMessage.id == message_id,
                StoredPendingMessage.delivery_status
                == PendingMessageDeliveryStatus.UNCONFIRMED,
            )
            .values(
                delivery_status=PendingMessageDeliveryStatus.RETRYABLE,
                owner_retry_only=active >= PENDING_MESSAGE_LIMIT,
            )
        )
        await self.db_session.commit()

    async def delete_messages_for_conversation(self, conversation_id: str) -> int:
        """Delete all pending messages for a conversation, returning count deleted."""
        stmt = select(StoredPendingMessage).where(
            StoredPendingMessage.conversation_id == conversation_id
        )
        result = await self.db_session.execute(stmt)
        stored_messages = result.scalars().all()

        count = len(stored_messages)
        for msg in stored_messages:
            await self.db_session.delete(msg)

        if count > 0:
            await self.db_session.commit()

        return count

    async def update_conversation_id(
        self, old_conversation_id: str, new_conversation_id: str
    ) -> int:
        """Update conversation_id when task-id transitions to real conversation-id."""
        stmt = select(StoredPendingMessage).where(
            StoredPendingMessage.conversation_id == old_conversation_id
        )
        result = await self.db_session.execute(stmt)
        stored_messages = result.scalars().all()

        count = len(stored_messages)
        for msg in stored_messages:
            msg.conversation_id = new_conversation_id

        if count > 0:
            await self.db_session.commit()

        return count


class PendingMessageServiceInjector(
    DiscriminatedUnionMixin, Injector[PendingMessageService], ABC
):
    """Abstract injector for PendingMessageService."""

    pass


class SQLPendingMessageServiceInjector(PendingMessageServiceInjector):
    """SQL-based injector for PendingMessageService."""

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[PendingMessageService, None]:
        from openhands.app_server.config import get_db_session

        async with get_db_session(state) as db_session:
            yield SQLPendingMessageService(db_session=db_session)
