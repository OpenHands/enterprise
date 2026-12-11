from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Float, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class PromotionalCreditAdjustment(Base):
    """One change of the personal credit cap, saved before LiteLLM is called.

    A ``grant`` row is created when a cloud user accepts the promotional terms,
    and applied once the LiteLLM team budget reflects the new cap. The row is
    the retry ledger: a crash between the DB write and the LiteLLM write leaves
    a ``pending`` row that the budget maintenance job settles.
    """

    __tablename__ = 'promotional_credit_adjustment'

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    spend: Mapped[float] = mapped_column(Float, nullable=False)
    from_free_tier: Mapped[bool | None] = mapped_column(nullable=True)
    credits_used: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
