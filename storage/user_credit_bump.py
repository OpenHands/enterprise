from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import DateTime, Float, ForeignKey, Identity, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class UserCreditBump(Base):
    __tablename__ = 'user_credit_bump'

    STATUS_PENDING = 'pending'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_PARTIAL_FAILED = 'partial_failed'

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    target_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('user.id', ondelete='SET NULL'), nullable=True, index=True
    )
    target_user_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    requested_by_user_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True
    )
    budget_increment: Mapped[float] = mapped_column(Float, nullable=False)
    previous_budget: Mapped[float | None] = mapped_column(Float, nullable=True)
    new_budget: Mapped[float | None] = mapped_column(Float, nullable=True)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    resolution_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=STATUS_PENDING,
        server_default=STATUS_PENDING,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
