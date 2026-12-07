from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Identity, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from storage.base import Base

if TYPE_CHECKING:
    from storage.org import Org

# A row whose conversation is still starting, and one whose conversation has
# started. Revision 233 marked each existing thread that had one row active and
# left threads with several rows without a status; the server default makes
# rows written without a status (by code older than 233) active.
SLACK_CONVERSATION_PENDING = 'pending'
SLACK_CONVERSATION_ACTIVE = 'active'


class SlackConversation(Base):
    __tablename__ = 'slack_conversation'
    __table_args__ = (
        # One row per thread among rows with a status. Rows of threads that
        # already had several rows have none and are kept as they are.
        Index(
            'uq_slack_conversation_thread',
            'channel_id',
            'parent_id',
            unique=True,
            postgresql_where=text('status IS NOT NULL'),
        ),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    channel_id: Mapped[str] = mapped_column(String, nullable=False)
    keycloak_user_id: Mapped[str] = mapped_column(String, nullable=False)
    org_id: Mapped[UUID | None] = mapped_column(ForeignKey('org.id'), nullable=True)
    parent_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    v1_enabled: Mapped[bool | None] = mapped_column(nullable=True)
    status: Mapped[str | None] = mapped_column(
        String, nullable=True, server_default=SLACK_CONVERSATION_ACTIVE
    )
    start_task_id: Mapped[UUID | None] = mapped_column(nullable=True)
    # Set by the start holding a pending row (revision 234): when it last showed
    # it is alive, and when it was allowed to ask the agent server to create
    # the conversation. A pending row without create_started_at was never
    # allowed to, so no conversation can exist for it. Rows written before 234
    # have neither and are settled only from their start task.
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    create_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    org: Mapped['Org | None'] = relationship(
        'Org', back_populates='slack_conversations'
    )
