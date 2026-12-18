"""SQLAlchemy models for All Hands Mode: the follow-up queue and the audit log.

All Hands Mode lets the members of an org send follow-up messages to the
conversations of an automation that runs as a service account.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    delete,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base
from storage.database import a_session_maker

MESSAGE_QUEUED = 'queued'
MESSAGE_STARTED = 'started'
MESSAGE_FAILED = 'failed'

AUDIT_OPENED = 'opened'
AUDIT_MESSAGE_SENT = 'message_sent'
AUDIT_MESSAGE_STARTED = 'message_started'


class AllHandsMessage(Base):
    """A follow-up message a member sent to a service account's conversation.

    It waits as ``queued`` until the agent is free, then it is delivered and
    becomes ``started``; ``failed`` when its sandbox is gone. ``content`` is
    cleared on delivery: the conversation then holds the message, as the event
    ``event_id``. ``conversation_id`` and ``user_id`` have no foreign key, so
    the row outlives a deleted conversation or user.
    """

    __tablename__ = 'all_hands_message'
    __table_args__ = (
        Index(
            'ix_all_hands_message_conversation', 'conversation_id', 'created_at', 'id'
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    user_id: Mapped[UUID] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ConversationAuditEvent(Base):
    """Who opened a service account's conversation, and who sent what to it.

    Append-only: nothing updates a row. ``user_email`` is the user's email
    when the row was written. ``event_id`` is the conversation event a
    ``message_started`` row delivered.

    Like the main audit log (``storage.audit_event``), a row keeps the user's
    id and email after that user is deleted, and the Audit Log retention is
    what bounds how long: its job deletes the older rows with
    ``purge_conversation_audit_events_before``.
    """

    __tablename__ = 'conversation_audit_event'
    __table_args__ = (
        Index(
            'ix_conversation_audit_event_conversation',
            'conversation_id',
            'created_at',
            'id',
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[UUID] = mapped_column(nullable=False)
    user_email: Mapped[str | None] = mapped_column(String, nullable=True)
    message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    event_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


async def purge_conversation_audit_events_before(cutoff: datetime) -> int:
    """Delete the conversation audit events older than ``cutoff``; return how many."""
    async with a_session_maker() as session:
        result = await session.execute(
            delete(ConversationAuditEvent).where(
                ConversationAuditEvent.created_at < cutoff
            )
        )
        await session.commit()
        return result.rowcount
