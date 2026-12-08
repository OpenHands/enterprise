"""Agent Canvas Apps approved for an organization, and who enabled them (OHE-3773).

An approved app is stored as the manifest and entrypoint of the exact commit
that was fetched, so members only ever load that code. Each entrypoint, and
the icon if the app has one, is stored once, keyed by its SHA-256, and shared
by every organization that approved the same file. A member row means that
member has the app enabled; removing the app removes those rows with it.
What an app stores for a member or for the organization stays when the app
is removed, so approving it again from the same source (how an app is
updated) keeps it; an app approved under that name from another source
starts empty.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    text,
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


class StoredOrgCanvasAppStorage(Base):
    """One key an app stored, for a member or for the whole organization.

    ``user_id`` is the member the key belongs to, or ``NULL`` for a key shared
    with the organization. There is no foreign key to the app: removing and
    approving an app again from the same ``source`` and ``repo_path`` (how an
    app is updated) keeps its keys, and approving another app under that name
    removes them. Deleting the organization removes them, and removing a
    member removes theirs.
    """

    __tablename__ = 'org_canvas_app_storage'
    __table_args__ = (
        ForeignKeyConstraint(
            ['org_id', 'user_id'],
            ['org_member.org_id', 'org_member.user_id'],
            ondelete='CASCADE',
        ),
        Index(
            'uq_org_canvas_app_storage_user_key',
            'org_id',
            'name',
            'user_id',
            'key',
            unique=True,
            postgresql_where=text('user_id IS NOT NULL'),
        ),
        Index(
            'uq_org_canvas_app_storage_org_key',
            'org_id',
            'name',
            'key',
            unique=True,
            postgresql_where=text('user_id IS NULL'),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    # The app's name.
    name: Mapped[str] = mapped_column(String, nullable=False)
    user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    key: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)
    # Bytes of ``value`` as compact UTF-8 JSON, counted against the quotas.
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    # Where the app that stored the key came from.
    source: Mapped[str] = mapped_column(String, nullable=False)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
