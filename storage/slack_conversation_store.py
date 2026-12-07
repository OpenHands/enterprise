from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from storage.database import a_session_maker
from storage.slack_conversation import (
    SLACK_CONVERSATION_ACTIVE,
    SLACK_CONVERSATION_PENDING,
    SlackConversation,
)


class SlackThreadState(Enum):
    """What a Slack thread is linked to."""

    # No conversation: a new one may start.
    NONE = 'none'
    # Exactly one conversation, which has started (or predates claims).
    MAPPED = 'mapped'
    # Exactly one conversation, still starting.
    STARTING = 'starting'
    # More than one row: routing refuses to pick one.
    DUPLICATE = 'duplicate'
    # The caller just claimed the thread and must now start its conversation.
    CLAIMED = 'claimed'


@dataclass(frozen=True)
class SlackThreadLookup:
    state: SlackThreadState
    # The single row for MAPPED, STARTING and CLAIMED; None otherwise.
    conversation: SlackConversation | None = None


@dataclass
class SlackConversationStore:
    """Rows that link a Slack thread, ``(channel_id, parent_id)``, to a conversation.

    A start first claims the thread with a ``pending`` row, then promotes it to
    ``active`` once the conversation has started, or releases it if the start
    failed. Promote and release only act on the caller's own pending row
    (matched on ``id`` and ``conversation_id``), so they never touch a row
    another start put there.
    """

    async def lookup_thread(self, channel_id: str, parent_id: str) -> SlackThreadLookup:
        async with a_session_maker() as session:
            result = await session.execute(
                select(SlackConversation)
                .where(
                    SlackConversation.channel_id == channel_id,
                    SlackConversation.parent_id == parent_id,
                )
                .order_by(SlackConversation.id)
                .limit(2)
            )
            rows = list(result.scalars().all())
        if not rows:
            return SlackThreadLookup(SlackThreadState.NONE)
        if len(rows) > 1:
            return SlackThreadLookup(SlackThreadState.DUPLICATE)
        row = rows[0]
        if row.status == SLACK_CONVERSATION_PENDING:
            return SlackThreadLookup(SlackThreadState.STARTING, row)
        return SlackThreadLookup(SlackThreadState.MAPPED, row)

    async def claim_thread(
        self,
        channel_id: str,
        parent_id: str,
        conversation_id: str,
        keycloak_user_id: str,
        org_id: UUID | None,
    ) -> SlackThreadLookup:
        """Claim the thread for a conversation about to start.

        Returns CLAIMED with the new pending row, or else what the thread is
        already linked to. The unique index decides between concurrent claims.
        Rows without a status (threads that already had several rows when
        revision 232 ran) are outside the index, so they are checked inside the
        same transaction: a claim never adds a row beside one of them.
        """
        async with a_session_maker() as session:
            claimed_id = await session.scalar(
                insert(SlackConversation)
                .values(
                    conversation_id=conversation_id,
                    channel_id=channel_id,
                    keycloak_user_id=keycloak_user_id,
                    org_id=org_id,
                    parent_id=parent_id,
                    v1_enabled=True,
                    status=SLACK_CONVERSATION_PENDING,
                )
                .on_conflict_do_nothing(
                    index_elements=['channel_id', 'parent_id'],
                    index_where=SlackConversation.status.is_not(None),
                )
                .returning(SlackConversation.id)
            )
            if claimed_id is not None:
                unclaimed_rows = await session.scalar(
                    select(func.count())
                    .select_from(SlackConversation)
                    .where(
                        SlackConversation.channel_id == channel_id,
                        SlackConversation.parent_id == parent_id,
                        SlackConversation.status.is_(None),
                    )
                )
                if not unclaimed_rows:
                    await session.commit()
                    return SlackThreadLookup(
                        SlackThreadState.CLAIMED,
                        SlackConversation(
                            id=claimed_id,
                            conversation_id=conversation_id,
                            channel_id=channel_id,
                            keycloak_user_id=keycloak_user_id,
                            org_id=org_id,
                            parent_id=parent_id,
                            v1_enabled=True,
                            status=SLACK_CONVERSATION_PENDING,
                        ),
                    )
            await session.rollback()
        return await self.lookup_thread(channel_id, parent_id)

    async def record_start_task(
        self, row_id: int, conversation_id: str, start_task_id: UUID
    ) -> bool:
        """Note the start task of the caller's pending row."""
        return await self._update_pending(
            row_id, conversation_id, start_task_id=start_task_id
        )

    async def promote_claim(self, row_id: int, conversation_id: str) -> bool:
        """Mark the caller's pending row as started."""
        return await self._update_pending(
            row_id, conversation_id, status=SLACK_CONVERSATION_ACTIVE
        )

    async def release_claim(self, row_id: int, conversation_id: str) -> bool:
        """Remove the caller's pending row after its start definitely failed."""
        async with a_session_maker() as session:
            result = await session.execute(
                delete(SlackConversation).where(
                    SlackConversation.id == row_id,
                    SlackConversation.conversation_id == conversation_id,
                    SlackConversation.status == SLACK_CONVERSATION_PENDING,
                )
            )
            await session.commit()
        return bool(result.rowcount)

    async def _update_pending(
        self, row_id: int, conversation_id: str, **values
    ) -> bool:
        async with a_session_maker() as session:
            result = await session.execute(
                update(SlackConversation)
                .where(
                    SlackConversation.id == row_id,
                    SlackConversation.conversation_id == conversation_id,
                    SlackConversation.status == SLACK_CONVERSATION_PENDING,
                )
                .values(**values)
            )
            await session.commit()
        return bool(result.rowcount)

    @classmethod
    def get_instance(cls) -> SlackConversationStore:
        return SlackConversationStore()
