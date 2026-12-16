"""Durable sandbox allocation for an exact brokered Automation run."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class BrokeredSandboxAllocation(Base):
    __tablename__ = 'brokered_sandbox_allocations'

    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID]
    org_id: Mapped[UUID]
    sandbox_id: Mapped[str | None] = mapped_column(String, unique=True)
    state: Mapped[str] = mapped_column(String(16))
    start_done: Mapped[bool]
    dispatch_committed: Mapped[bool] = mapped_column(default=False)
    runtime_seen: Mapped[bool] = mapped_column(default=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
