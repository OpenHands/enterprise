"""SQLAlchemy model for the audit log: who changed what, when and from where."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    Identity,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class AuditEvent(Base):
    """One audited change. Append-only: database triggers reject UPDATE, and
    DELETE unless it is the retention job's.

    No foreign keys: deleting a user or an organization must not touch audit
    rows, so ``org_name``, ``actor_email`` and ``target_name`` are copies taken
    when the event happened. ``changes`` never holds a secret value (see
    ``server/services/audit_service.py``).
    """

    __tablename__ = 'audit_event'
    __table_args__ = (
        UniqueConstraint('event_id', name='uq_audit_event_event_id'),
        Index('ix_audit_event_org_id_id', 'org_id', 'id'),
        # The retention purge finds the events past the cutoff by this.
        Index('ix_audit_event_occurred_at', 'occurred_at'),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[UUID] = mapped_column(nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # None for an instance-wide event.
    org_id: Mapped[UUID | None] = mapped_column(nullable=True)
    org_name: Mapped[str | None] = mapped_column(String, nullable=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    actor_email: Mapped[str | None] = mapped_column(String, nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    auth_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String, nullable=True)
    target_name: Mapped[str | None] = mapped_column(String, nullable=True)
    changes: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # ``metadata`` is reserved on declarative models, hence the attribute name.
    event_metadata: Mapped[dict] = mapped_column(
        'metadata', JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    ip: Mapped[str | None] = mapped_column(String, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    # None for an event recorded before the column existed.
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
