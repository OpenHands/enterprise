"""MCP server URLs the app server may connect to (OHE-4336).

The app server opens its own connection to an MCP server for the connection
test, the OAuth install flow and the call-tool route. Those connections go only
to URLs that match a row here, so a user cannot aim them at a host of their
choosing. Servers outside the list still work from sandboxes.

A row is a scheme, a host (exact, or one wildcard label such as
``*.mcp.example.com``), a port and a path prefix. ``server.services.
mcp_server_allowlist`` does the matching.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Identity,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class McpServerAllowlistEntry(Base):
    __tablename__ = 'mcp_server_allowlist'
    __table_args__ = (
        UniqueConstraint(
            'scheme',
            'host_pattern',
            'port',
            'path_prefix',
            name='uq_mcp_server_allowlist_target',
        ),
        CheckConstraint("scheme IN ('http', 'https')", name='ck_mcp_allowlist_scheme'),
        CheckConstraint('port BETWEEN 1 AND 65535', name='ck_mcp_allowlist_port'),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    scheme: Mapped[str] = mapped_column(String(5), nullable=False)
    host_pattern: Mapped[str] = mapped_column(String(253), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    path_prefix: Mapped[str] = mapped_column(String, nullable=False, default='/')
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
