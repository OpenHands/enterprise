"""Database operations for tool-confirmation decision attribution.

Every method opens its own short transaction: the write-ahead ``pending`` row
must be committed before the agent server is called, and the call itself must
not hold a database transaction open.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from storage.database import a_session_maker
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.tool_confirmation_decision import (
    RECONCILABLE_STATUSES,
    STATUS_ATTRIBUTED,
    STATUS_PENDING,
    ToolConfirmationDecision,
)


@dataclass(frozen=True)
class ConversationScope:
    """The owner and organization the server has on record for a conversation."""

    owner_user_id: UUID
    org_id: UUID


@dataclass(frozen=True)
class DecisionActor:
    """A verified principal, derived from server-side authentication only."""

    actor_type: str
    user_id: UUID
    credential: str
    api_key_id: int | None


class ToolConfirmationDecisionStore:
    async def get_conversation_scope(
        self, conversation_id: str
    ) -> ConversationScope | None:
        """Owner and org of a live V1 conversation, or ``None``."""
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        StoredConversationMetadataSaas.user_id,
                        StoredConversationMetadataSaas.org_id,
                    )
                    .join(
                        StoredConversationMetadata,
                        StoredConversationMetadata.conversation_id
                        == StoredConversationMetadataSaas.conversation_id,
                    )
                    .where(
                        StoredConversationMetadataSaas.conversation_id
                        == conversation_id,
                        StoredConversationMetadata.conversation_version == 'V1',
                        StoredConversationMetadata.deleted_at.is_(None),
                    )
                )
            ).first()
        if row is None:
            return None
        return ConversationScope(owner_user_id=row[0], org_id=row[1])

    async def get_attributed(
        self, conversation_id: str, request_id: str
    ) -> ToolConfirmationDecision | None:
        async with a_session_maker() as session:
            return (
                await session.execute(
                    select(ToolConfirmationDecision).where(
                        ToolConfirmationDecision.conversation_id == conversation_id,
                        ToolConfirmationDecision.request_id == request_id,
                        ToolConfirmationDecision.status == STATUS_ATTRIBUTED,
                    )
                )
            ).scalar_one_or_none()

    async def get(self, decision_row_id: UUID) -> ToolConfirmationDecision | None:
        async with a_session_maker() as session:
            return await session.get(ToolConfirmationDecision, decision_row_id)

    async def create_pending(
        self,
        *,
        org_id: UUID,
        conversation_id: str,
        request_id: str,
        decision: str,
        actor: DecisionActor,
    ) -> ToolConfirmationDecision:
        """Write and commit the submission before anything is forwarded."""
        async with a_session_maker() as session:
            row = ToolConfirmationDecision(
                org_id=org_id,
                conversation_id=conversation_id,
                request_id=request_id,
                decision=decision,
                actor_type=actor.actor_type,
                actor_user_id=actor.user_id,
                credential=actor.credential,
                api_key_id=actor.api_key_id,
                status=STATUS_PENDING,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            session.expunge(row)
            return row

    async def finish(self, decision_row_id: UUID, status: str) -> bool:
        """Record this submission's own outcome.

        Only a row that is still pending or unknown changes: if another
        response already attributed this row (it echoed this row's id), a
        later, less certain outcome must not overwrite that.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                update(ToolConfirmationDecision)
                .where(
                    ToolConfirmationDecision.id == decision_row_id,
                    ToolConfirmationDecision.status.in_(RECONCILABLE_STATUSES),
                )
                .values(status=status, updated_at=func.now())
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return bool(cast(CursorResult, result).rowcount)

    async def attribute(
        self,
        echoed_row_id: UUID,
        *,
        conversation_id: str,
        request_id: str,
        decision: str,
        sdk_decision_id: str | None,
        sdk_decided_at: datetime | None,
    ) -> bool:
        """Mark the submission the agent server says it committed.

        The row must belong to the same conversation and request and ask for
        the same decision as the record, else nothing changes and the caller
        treats the record as unattributed. Returns whether the row is now
        attributed. A second attributed row for one request is refused by the
        partial unique index and reported as ``False``.
        """
        async with a_session_maker() as session:
            try:
                result = await session.execute(
                    update(ToolConfirmationDecision)
                    .where(
                        ToolConfirmationDecision.id == echoed_row_id,
                        ToolConfirmationDecision.conversation_id == conversation_id,
                        ToolConfirmationDecision.request_id == request_id,
                        ToolConfirmationDecision.decision == decision,
                        ToolConfirmationDecision.status.in_(
                            (*RECONCILABLE_STATUSES, STATUS_ATTRIBUTED)
                        ),
                    )
                    .values(
                        status=STATUS_ATTRIBUTED,
                        sdk_decision_id=sdk_decision_id,
                        sdk_decided_at=sdk_decided_at,
                        updated_at=func.now(),
                    )
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
            return bool(cast(CursorResult, result).rowcount)
