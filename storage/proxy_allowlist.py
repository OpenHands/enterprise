"""URLs the app server may connect to on a user's behalf (OHE-4336).

Wherever the app server proxies a request to a URL a user supplied, it connects
only if the URL matches an enabled row here for that feature's ``purpose``, so
a user cannot aim the connection at a host of their choosing. ``mcp`` is the
first purpose: the MCP connection test, OAuth install flow and call-tool route
(MCP servers outside the list still work from sandboxes). A host approved for
one purpose is not approved for another.

A row is a purpose, a scheme, a host (exact, or one wildcard label such as
``*.mcp.example.com``), a port and a path prefix. ``server.services.
proxy_allowlist`` does the matching and knows the purposes.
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


class ProxyAllowlistEntry(Base):
    __tablename__ = 'proxy_allowlist'
    __table_args__ = (
        UniqueConstraint(
            'purpose',
            'scheme',
            'host_pattern',
            'port',
            'path_prefix',
            name='uq_proxy_allowlist_target',
        ),
        CheckConstraint(
            "purpose ~ '^[a-z][a-z0-9_]*$'", name='ck_proxy_allowlist_purpose'
        ),
        CheckConstraint(
            "scheme IN ('http', 'https')", name='ck_proxy_allowlist_scheme'
        ),
        CheckConstraint('port BETWEEN 1 AND 65535', name='ck_proxy_allowlist_port'),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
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
