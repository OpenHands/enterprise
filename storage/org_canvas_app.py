"""Agent Canvas Apps approved for an organization, and who enabled them (OHE-3773).

An approved app is stored as the manifest and entrypoint of the exact commit
that was fetched, so members only ever load that code. Each entrypoint, and
the icon if the app has one, is stored once, keyed by its SHA-256, and shared
by every organization that approved the same file. A member row means that
member has the app enabled; removing the app removes those rows with it.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    LargeBinary,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class StoredCanvasAppBundle(Base):
    """An app entrypoint, stored once whichever organizations approved it.

    Removing an app removes its entrypoint once no other app uses it. Deleting
    an organization cascades past that, so its entrypoints stay behind.
    """

    __tablename__ = 'canvas_app_bundle'

    # Lowercase hex SHA-256 of ``content``; also the bundle's ETag.
    sha256: Mapped[str] = mapped_column(String, primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class StoredCanvasAppIcon(Base):
    """An app's SVG icon, stored once like :class:`StoredCanvasAppBundle`."""

    __tablename__ = 'canvas_app_icon'

    # Lowercase hex SHA-256 of ``content``; also the icon's ETag.
    sha256: Mapped[str] = mapped_column(String, primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class StoredOrgCanvasApp(Base):
    __tablename__ = 'org_canvas_app'

    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), primary_key=True
    )
    name: Mapped[str] = mapped_column(String, primary_key=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    requested_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_ref: Mapped[str] = mapped_column(String, nullable=False)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # The entrypoint file.
    bundle_sha256: Mapped[str] = mapped_column(
        ForeignKey('canvas_app_bundle.sha256'), nullable=False, index=True
    )
    # The icon file; None when the app declares none or it could not be read.
    icon_sha256: Mapped[str | None] = mapped_column(
        ForeignKey('canvas_app_icon.sha256'), nullable=True, index=True
    )
    installed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class StoredOrgMemberCanvasApp(Base):
    __tablename__ = 'org_member_canvas_app'
    __table_args__ = (
        ForeignKeyConstraint(
            ['org_id', 'name'],
            ['org_canvas_app.org_id', 'org_canvas_app.name'],
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['org_id', 'user_id'],
            ['org_member.org_id', 'org_member.user_id'],
            ondelete='CASCADE',
        ),
    )

    org_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String, primary_key=True)
