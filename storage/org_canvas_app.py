"""Agent Canvas Apps approved for an organization, and who enabled them (OHE-3773).

An approved app is stored as the manifest and entrypoint of the exact commit
that was fetched, so members only ever load that code. A member row means that
member has the app enabled; removing the app removes those rows with it.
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
    # The entrypoint file. Deferred so listing the apps does not load it.
    bundle: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    # Served as the ETag, so revalidating does not load ``bundle``.
    bundle_sha256: Mapped[str] = mapped_column(String, nullable=False)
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
    """A key an app stored for a member, or for the org when ``user_id`` is NULL.

    No foreign key to the app: re-approving it from the same source keeps them.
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
        # The per-app total and org-wide deletes match rows of every owner,
        # which neither partial index covers.
        Index('ix_org_canvas_app_storage_org_name', 'org_id', 'name'),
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
    # Bytes of ``value``'s JSON as stored, counted against the quotas.
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    # ``canonical_source`` of the app that stored the key.
    source: Mapped[str] = mapped_column(String, nullable=False)
    repo_path: Mapped[str | None] = mapped_column(String, nullable=True)
