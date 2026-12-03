"""Who submitted an explicit tool-confirmation decision through Enterprise.

One row per submission that the App Server forwarded (or was about to forward)
to a conversation's agent server. The row is written *before* the forward, so
the submission id the agent server may echo back always maps to a verified
principal, even if the App Server dies before it reads the response.

A row names its submitter. It names the principal who actually decided only
when ``status`` is ``attributed``: the agent server's decision record echoed
this row's ``id``. Every other status means "this principal asked, the agent
server did not confirm that this submission was the one it committed".

The SDK's own decision event stays the timeline entry; ``sdk_decision_id``
links a row to it. Free-text reasons, tool arguments and sandbox credentials
are never stored here.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base

# Statuses. Only ATTRIBUTED says this submission committed the decision.
STATUS_PENDING = 'pending'  # written, forward not finished (or process died)
STATUS_ATTRIBUTED = 'attributed'  # agent server echoed this submission's id
STATUS_SUPERSEDED = 'superseded'  # agent server's record echoes another id
STATUS_NOT_ATTRIBUTED = 'not_attributed'  # agent server cannot name a submission
STATUS_CONFLICT = 'conflict'  # agent server refused: stale or opposite decision
STATUS_REJECTED = 'rejected'  # agent server refused the request (4xx)
STATUS_UNKNOWN = 'unknown'  # timeout / transport error / 5xx / bad response
STATUS_NOT_SENT = 'not_sent'  # written, then never forwarded (attestation failed)

# Statuses a later echo of this row's id may still turn into ATTRIBUTED.
RECONCILABLE_STATUSES = (STATUS_PENDING, STATUS_UNKNOWN)

ACTOR_HUMAN = 'human'
ACTOR_SERVICE_ACCOUNT = 'service_account'

CREDENTIAL_SESSION = 'session'
CREDENTIAL_API_KEY = 'api_key'

DECISION_ACCEPT = 'accept'
DECISION_REJECT = 'reject'


class ToolConfirmationDecision(Base):
    __tablename__ = 'tool_confirmation_decisions'
    __table_args__ = (
        CheckConstraint(
            "decision IN ('accept', 'reject')",
            name='ck_tool_confirmation_decisions_decision',
        ),
        Index(
            'ix_tool_confirmation_decisions_request',
            'conversation_id',
            'request_id',
        ),
        Index('ix_tool_confirmation_decisions_org_created', 'org_id', 'created_at'),
        # Defense in depth only: the agent server's echo decides which row is
        # attributed; this index just refuses a second one for the request.
        Index(
            'uq_tool_confirmation_decisions_one_attributed',
            'conversation_id',
            'request_id',
            unique=True,
            postgresql_where=text("status = 'attributed'"),
        ),
    )

    # Also the ``client_decision_id`` sent to the agent server.
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    conversation_id: Mapped[str] = mapped_column(String, nullable=False)
    request_id: Mapped[str] = mapped_column(String(255), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # No foreign key: user deletion nulls it (storage/user_data_cleanup.py)
    # and the row keeps the principal type.
    actor_user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    credential: Mapped[str] = mapped_column(String(32), nullable=False)
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=STATUS_PENDING
    )
    sdk_decision_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sdk_decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
