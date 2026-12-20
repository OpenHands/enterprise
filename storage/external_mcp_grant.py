"""SQLAlchemy model for the external MCP grants of an organization's members."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class ExternalMcpGrant(Base):
    """One agent (Claude Code, Codex, ChatGPT) a member connected to an org.

    The OAuth tokens themselves live in Redis (``server.auth.external_mcp_oauth``)
    and expire there. This row lets an org admin list and revoke connections,
    which Redis cannot do: its keys are hashed and have no user or org index.
    """

    __tablename__ = 'external_mcp_grant'
    __table_args__ = (
        Index('ix_external_mcp_grant_org_created', 'org_id', 'created_at'),
        Index('ix_external_mcp_grant_user_id', 'user_id'),
    )

    grant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey('user.id', ondelete='CASCADE'), nullable=False
    )
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    client_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # When tokens were last issued: at connection and at each refresh, so it is
    # precise to one access-token lifetime, not to the last tool call.
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # When the refresh token lapses. Each refresh moves it forward.
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
