"""SQLAlchemy models for Cyber: verified domains, security tests, and findings.

Everything here belongs to an organization (a personal workspace counts) and
is deleted with it. A user column is emptied when that user's account is
deleted; the record itself stays with the organization.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base

# cyber_domain.status
DOMAIN_PENDING = 'pending'
DOMAIN_VERIFIED = 'verified'
# Verified once, but the last lookup did not find the record.
DOMAIN_LAPSED = 'lapsed'

# cyber_run.status
RUN_STARTING = 'starting'
RUN_RUNNING = 'running'
RUN_FINISHED = 'finished'
RUN_STOPPED = 'stopped'
RUN_FAILED = 'failed'
ACTIVE_RUN_STATUSES = (RUN_STARTING, RUN_RUNNING)

# cyber_finding.status
FINDING_OPEN = 'open'
FINDING_DISMISSED = 'dismissed'

# cyber_fix_run.status
FIX_STARTING = 'starting'
FIX_WORKING = 'working'
FIX_PULL_REQUEST = 'pull_request'
FIX_FAILED = 'failed'


def _now_column() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CyberDomain(Base):
    """One exact hostname an organization has added for verification."""

    __tablename__ = 'cyber_domain'
    __table_args__ = (
        UniqueConstraint('org_id', 'hostname', name='uq_cyber_domain_org_hostname'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    hostname: Mapped[str] = mapped_column(String(253), nullable=False)
    # The value the DNS record must carry. Not a secret: its owner publishes it.
    token: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=DOMAIN_PENDING
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = _now_column()
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_check_result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # When the verification stops counting unless the record is found again.
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Verified through the local-development override, not through DNS.
    local_test: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default='false'
    )


class CyberAuthorization(Base):
    """A person's confirmation that they may test a hostname. Never updated."""

    __tablename__ = 'cyber_authorization'
    __table_args__ = (
        Index(
            'ix_cyber_authorization_org_hostname_user', 'org_id', 'hostname', 'user_id'
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    domain_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('cyber_domain.id', ondelete='SET NULL'), nullable=True
    )
    # Kept beside the domain's id: the record outlives the domain.
    hostname: Mapped[str] = mapped_column(String(253), nullable=False)
    user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    # Which wording was confirmed.
    text_version: Mapped[str] = mapped_column(String(32), nullable=False)
    confirmed_at: Mapped[datetime] = _now_column()


class CyberRun(Base):
    """One security test: one conversation, one hostname."""

    __tablename__ = 'cyber_run'
    __table_args__ = (
        UniqueConstraint('conversation_id', name='uq_cyber_run_conversation'),
        UniqueConstraint('gateway_token_digest', name='uq_cyber_run_gateway_token'),
        Index('ix_cyber_run_org_created', 'org_id', 'created_at'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    domain_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('cyber_domain.id', ondelete='SET NULL'), nullable=True
    )
    # The only hostname this test may reach.
    hostname: Mapped[str] = mapped_column(String(253), nullable=False)
    user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    conversation_id: Mapped[UUID] = mapped_column(nullable=False)
    authorization_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('cyber_authorization.id', ondelete='SET NULL'), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=RUN_STARTING
    )
    stop_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    phase: Mapped[str | None] = mapped_column(String(16), nullable=True)
    local_test: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default='false'
    )
    sandbox_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # SHA-256 of the credential the test's sandbox shows the scope gateway.
    gateway_token_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requests_allowed: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default='0'
    )
    requests_refused: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default='0'
    )
    created_at: Mapped[datetime] = _now_column()
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CyberFinding(Base):
    """Something a security test found. Its text is sensitive."""

    __tablename__ = 'cyber_finding'
    __table_args__ = (
        Index('ix_cyber_finding_run', 'run_id'),
        Index('ix_cyber_finding_org_status', 'org_id', 'status'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey('cyber_run.id', ondelete='CASCADE'), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    # Where it is: a URL, a host and port, or a phrase such as "All pages".
    location: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    # Stored with secret values already masked.
    evidence: Mapped[str] = mapped_column(Text, nullable=False, server_default='')
    impact: Mapped[str] = mapped_column(Text, nullable=False, server_default='')
    remediation: Mapped[str] = mapped_column(Text, nullable=False, server_default='')
    confidence_note: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=''
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=FINDING_OPEN
    )
    created_at: Mapped[datetime] = _now_column()


class CyberFixRun(Base):
    """One agent fixing one finding in a repository, towards a draft pull request."""

    __tablename__ = 'cyber_fix_run'
    __table_args__ = (
        UniqueConstraint('conversation_id', name='uq_cyber_fix_run_conversation'),
        Index('ix_cyber_fix_run_finding', 'finding_id'),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    finding_id: Mapped[UUID] = mapped_column(
        ForeignKey('cyber_finding.id', ondelete='CASCADE'), nullable=False
    )
    user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    conversation_id: Mapped[UUID | None] = mapped_column(nullable=True)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=FIX_STARTING
    )
    pull_request_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    pull_request_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = _now_column()
    updated_at: Mapped[datetime] = _now_column()
