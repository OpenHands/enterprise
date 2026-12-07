from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select, update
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
    # Never stored: a start that was allowed to create the conversation is
    # over or gone, and nothing confirms whether the conversation exists.
    UNCONFIRMED = 'unconfirmed'


# How long a start holding a pending row may go without showing it is alive
# before it is taken to be gone. Its holder refreshes heartbeat_at far more
# often than this while it runs.
SLACK_CLAIM_STALE_AFTER = timedelta(minutes=3)


@dataclass(frozen=True)
class SlackThreadLookup:
    state: SlackThreadState
    # The single row for MAPPED, STARTING, CLAIMED and UNCONFIRMED; None
    # otherwise.
    conversation: SlackConversation | None = None
    # For a pending row with a heartbeat: its holder has not shown it is alive
    # for SLACK_CLAIM_STALE_AFTER, measured by the database clock.
    holder_stale: bool = False


def _pending(row_id: int, conversation_id: str) -> list[ColumnElement[bool]]:
    """The caller's own pending row."""
    return [
        SlackConversation.id == row_id,
        SlackConversation.conversation_id == conversation_id,
        SlackConversation.status == SLACK_CONVERSATION_PENDING,
    ]


def _stale(stale_after: timedelta) -> ColumnElement[bool]:
    return SlackConversation.heartbeat_at < func.now() - stale_after


@dataclass
class SlackConversationStore:
    """Rows that link a Slack thread, ``(channel_id, parent_id)``, to a conversation.

    A start first claims the thread with a ``pending`` row, then promotes it to
    ``active`` once the conversation has started, or releases it if the start
    failed. Promote and release only act on the caller's own pending row
    (matched on ``id`` and ``conversation_id``), so they never touch a row
    another start put there.

    The holder keeps ``heartbeat_at`` fresh and sets ``create_started_at``
    (``begin_create``) before it lets the start ask the agent server for the
    conversation. A pending row without ``create_started_at`` whose holder is
    gone is released by ``release_abandoned_claim``; deleting the row also
    fences the holder, whose ``begin_create`` then fails. A row that was
    allowed to create is released only by ``release_failed_claim``, once its
    own start task is proven to have failed before linking anything to Slack.
    """

    async def lookup_thread(
        self,
        channel_id: str,
        parent_id: str,
        stale_after: timedelta = SLACK_CLAIM_STALE_AFTER,
    ) -> SlackThreadLookup:
        async with a_session_maker() as session:
            result = await session.execute(
                select(SlackConversation, _stale(stale_after))
                .where(
                    SlackConversation.channel_id == channel_id,
                    SlackConversation.parent_id == parent_id,
                )
                .order_by(SlackConversation.id)
                .limit(2)
            )
            rows = list(result.all())
        if not rows:
            return SlackThreadLookup(SlackThreadState.NONE)
        if len(rows) > 1:
            return SlackThreadLookup(SlackThreadState.DUPLICATE)
        row, stale = rows[0]
        if row.status == SLACK_CONVERSATION_PENDING:
            return SlackThreadLookup(
                SlackThreadState.STARTING, row, holder_stale=bool(stale)
            )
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
        revision 233 ran) are outside the index, so they are checked inside the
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
                    heartbeat_at=func.now(),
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

    async def heartbeat_claim(self, row_id: int, conversation_id: str) -> bool:
        """Show that the start holding the caller's pending row is alive.

        False once the row is no longer the caller's: it was released (for
        example because the holder stalled) or settled.
        """
        return await self._update_pending(
            row_id, conversation_id, heartbeat_at=func.now()
        )

    async def begin_create(self, row_id: int, conversation_id: str) -> bool:
        """Allow the caller's start to ask the agent server for its conversation.

        Compare-and-set on the caller's own pending row that has not been
        allowed yet. False means the row was released or taken over: the
        caller must not let its start continue.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                update(SlackConversation)
                .where(
                    *_pending(row_id, conversation_id),
                    SlackConversation.create_started_at.is_(None),
                )
                .values(create_started_at=func.now(), heartbeat_at=func.now())
            )
            await session.commit()
        return bool(result.rowcount)

    async def promote_claim(self, row_id: int, conversation_id: str) -> bool:
        """Mark the caller's pending row as started."""
        return await self._update_pending(
            row_id, conversation_id, status=SLACK_CONVERSATION_ACTIVE
        )

    async def release_claim(self, row_id: int, conversation_id: str) -> bool:
        """Remove the caller's pending row after its start definitely failed.

        Only the holder calls this, and only when it knows its start never
        asked the agent server for the conversation.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                delete(SlackConversation).where(*_pending(row_id, conversation_id))
            )
            await session.commit()
        return bool(result.rowcount)

    async def release_failed_claim(
        self, row_id: int, conversation_id: str, start_task_id: UUID
    ) -> bool:
        """Remove the caller's pending row after its start failed for good.

        The caller has proven that the row's start task, ``start_task_id``,
        ended in ERROR without READY and that no Slack callback exists for the
        conversation. Matching the start task too means only that start's row
        is removed: never a row another start claimed after it.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                delete(SlackConversation).where(
                    *_pending(row_id, conversation_id),
                    SlackConversation.start_task_id == start_task_id,
                )
            )
            await session.commit()
        return bool(result.rowcount)

    async def release_abandoned_claim(
        self,
        row_id: int,
        conversation_id: str,
        *,
        start_stopped: bool,
        stale_after: timedelta = SLACK_CLAIM_STALE_AFTER,
    ) -> bool:
        """Remove a pending row whose start never asked for its conversation.

        Only a row that was never allowed to create (``create_started_at``
        unset) qualifies. Its start must have stopped, or its holder must have
        gone quiet for ``stale_after``, so a live start is not taken over.
        Deleting the row fences a holder that is only paused.
        """
        conditions = [
            *_pending(row_id, conversation_id),
            SlackConversation.create_started_at.is_(None),
        ]
        if not start_stopped:
            conditions.append(_stale(stale_after))
        async with a_session_maker() as session:
            result = await session.execute(delete(SlackConversation).where(*conditions))
            await session.commit()
        return bool(result.rowcount)

    async def list_stalled_claims(
        self, stale_after: timedelta = SLACK_CLAIM_STALE_AFTER
    ) -> list[SlackConversation]:
        """Pending rows whose holder has gone quiet.

        Read-only diagnostics. A quiet holder that already passed
        ``begin_create`` is not fenced by its silence: it may still resume and
        ask for its conversation, so nothing here removes such a row.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                select(SlackConversation)
                .where(
                    SlackConversation.status == SLACK_CONVERSATION_PENDING,
                    _stale(stale_after),
                )
                .order_by(SlackConversation.id)
            )
            return list(result.scalars().all())

    async def _update_pending(
        self, row_id: int, conversation_id: str, **values
    ) -> bool:
        async with a_session_maker() as session:
            result = await session.execute(
                update(SlackConversation)
                .where(*_pending(row_id, conversation_id))
                .values(**values)
            )
            await session.commit()
        return bool(result.rowcount)

    @classmethod
    def get_instance(cls) -> SlackConversationStore:
        return SlackConversationStore()
