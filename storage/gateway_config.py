"""Per-org LLM gateway configuration, with an optional deployment default (migration 242)."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base
from storage.encrypt_utils import EncryptedJSON


class StoredGatewayConfig(Base):
    __tablename__ = 'gateway_config'
    __table_args__ = (
        UniqueConstraint('org_id', name='uq_gateway_config_org_id'),
        # Postgres treats NULLs as distinct in the constraint above, so the single
        # deployment default row (org_id NULL) needs its own partial index.
        Index(
            'uq_gateway_config_deployment_default',
            text('(org_id IS NULL)'),
            unique=True,
            postgresql_where=text('org_id IS NULL'),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=True
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    # Carried by inference tokens; the relay refuses a token whose gateway_id differs.
    gateway_id: Mapped[str] = mapped_column(String, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=False)
    # Set only on an off-to-on change: sandboxes created before it are refused. Config
    # edits (updated_at) do not invalidate existing conversations.
    enabled_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_by: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
