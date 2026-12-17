"""Leases of the brokered GitLab relay (OHE-4328).

A lease lets one brokered sandbox's git reach one GitLab project through the
relay. The opaque value lives only in the sandbox's memory; this table keeps
its SHA-256 digest and the scope the relay checks on every request.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base

LEASE_ACCESS_READ = 'read'
LEASE_ACCESS_READ_WRITE = 'read_write'
LEASE_ACCESS_VALUES = (LEASE_ACCESS_READ, LEASE_ACCESS_READ_WRITE)


class GitLabRelayLease(Base):
    """One lease, scoped to the owner, org, conversation, sandbox, GitLab
    instance, numeric project, access mode and the pod UID the Runtime API
    pinned for the sandbox when the lease was minted.

    At most one lease per sandbox is active (``revoked_at`` NULL). Minting a
    new one revokes the previous. Rows are never reactivated.
    """

    __tablename__ = 'gitlab_relay_leases'
    __table_args__ = (
        CheckConstraint(
            "access IN ('read', 'read_write')", name='ck_gitlab_relay_leases_access'
        ),
        Index(
            'uq_gitlab_relay_leases_one_active_per_sandbox',
            'sandbox_id',
            unique=True,
            postgresql_where=text('revoked_at IS NULL'),
        ),
        Index('ix_gitlab_relay_leases_user_id', 'user_id'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    lease_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey('user.id', ondelete='CASCADE'), nullable=False
    )
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    conversation_id: Mapped[UUID] = mapped_column(nullable=False)
    sandbox_id: Mapped[str] = mapped_column(
        String, ForeignKey('v1_remote_sandbox.id', ondelete='CASCADE'), nullable=False
    )
    # The connected GitLab provider row; NULL for the install-wide GitLab.
    # Disconnecting it deletes its leases.
    git_provider_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey('auth_providers.id', ondelete='CASCADE'), nullable=True
    )
    # ``host`` or ``host:port`` of the GitLab instance, lowercase.
    gitlab_host: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # ``path_with_namespace`` when the lease was minted; the relay URL names it.
    project_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    access: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(
        String(16), nullable=False, default='gitlab', server_default='gitlab'
    )
    github_app_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    github_installation_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    github_connection_version: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pod_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
