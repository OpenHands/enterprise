from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base

PENDING = 'pending'
APPLIED = 'applied'
NOT_APPLIED = 'not_applied'
NEEDS_REVIEW = 'needs_review'


class PromotionalCreditGrant(Base):
    """One user's eligibility and grant state for one campaign.

    Eligibility can be seeded by email before the user account exists. The
    grant is applied lazily (on terms acceptance or next login): once
    ``granted_at`` is set the row is idempotent. ``user_id`` is filled at
    grant time from the email lookup. ``status``/``previous_cap``/``target_cap``
    let the budget maintenance job retry a grant whose LiteLLM call never
    landed.
    """

    __tablename__ = 'promotional_credit_grant'
    __table_args__ = (
        UniqueConstraint(
            'campaign_id', 'email', name='uq_promotional_grant_campaign_email'
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey('promotional_campaign.id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=PENDING)
    granted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    previous_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    spend_at_grant: Mapped[float | None] = mapped_column(Float, nullable=True)
    from_free_tier: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('user.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
