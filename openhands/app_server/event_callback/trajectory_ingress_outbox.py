import argparse
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import (
    JSON,
    String,
    UniqueConstraint,
    Uuid,
    cast,
    delete,
    exists,
    func,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, aliased, mapped_column

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.utils.sql_utils import Base, UtcDateTime

logger = logging.getLogger(__name__)
_MAX_FAILURES = 24
_RETRYABLE_CLIENT_ERRORS = {408, 425, 429}
_PUBLISH_TIMEOUT = 30
_PUBLISHED_RETENTION = timedelta(days=7)
_CLEANUP_INTERVAL = 60
_CLEANUP_BATCH_SIZE = 1000
_CLEANUP_LOCK = 0x4F4854494E475245


class StoredTrajectoryIngress(Base):
    __tablename__ = 'trajectory_ingress_outbox'
    __table_args__ = (
        UniqueConstraint('owner', 'conversation_id', 'reference', 'phase'),
    )

    sequence: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str]
    conversation_id: Mapped[UUID] = mapped_column(Uuid)
    reference: Mapped[UUID] = mapped_column(Uuid)
    phase: Mapped[str]
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)
    published: Mapped[bool] = mapped_column(default=False)
    failures: Mapped[int] = mapped_column(default=0)
    ready_at: Mapped[datetime] = mapped_column(UtcDateTime, server_default=func.now())
    parked: Mapped[bool] = mapped_column(default=False)
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class StoredPublishedIngress(Base):
    __tablename__ = 'trajectory_ingress_published_receipts'

    owner: Mapped[str] = mapped_column(primary_key=True)
    conversation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    reference: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    receipts: Mapped[dict[str, dict[str, Any]]] = mapped_column(JSONB)


async def ingress_sessions() -> async_sessionmaker[AsyncSession]:
    from openhands.app_server.config import get_global_config

    return await get_global_config().db_session.get_async_session_maker()


def _published_receipt(owner: str, conversation_id: UUID, reference: UUID, phase: str):
    row = StoredPublishedIngress
    return select(row.receipts[phase]).where(
        row.owner == owner,
        row.conversation_id == conversation_id,
        row.reference == reference,
    )


def _receipt_query(owner: str, conversation_id: UUID, reference: UUID, phase: str):
    row = StoredTrajectoryIngress
    current = select(cast(row.evidence, JSONB)).where(
        row.owner == owner,
        row.conversation_id == conversation_id,
        row.reference == reference,
        row.phase == phase,
    )
    published = _published_receipt(owner, conversation_id, reference, phase)
    return select(func.coalesce(current.scalar_subquery(), published.scalar_subquery()))


async def read_ingress(
    owner: str, conversation_id: UUID, reference: UUID, phase: str
) -> dict[str, Any] | None:
    sessions = await ingress_sessions()
    async with sessions() as session:
        return await session.scalar(
            _receipt_query(owner, conversation_id, reference, phase)
        )


async def enqueue_ingress(
    owner: str,
    conversation_id: UUID,
    reference: UUID,
    phase: str,
    evidence: dict[str, Any],
) -> bool:
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        if phase in {'requested', 'dispatched'}:
            deleted_at = await session.scalar(
                select(StoredConversationMetadata.deleted_at)
                .where(
                    StoredConversationMetadata.conversation_id == str(conversation_id)
                )
                .with_for_update(read=True)
            )
            if deleted_at is not None:
                return False
        row = StoredTrajectoryIngress
        statement = (
            insert(row)
            .values(
                owner=owner,
                conversation_id=conversation_id,
                reference=reference,
                phase=phase,
                evidence=evidence,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    row.owner,
                    row.conversation_id,
                    row.reference,
                    row.phase,
                ]
            )
            .returning(row.sequence)
        )
        sequence = await session.scalar(statement)
        if sequence is None:
            previous = await session.scalar(
                _receipt_query(owner, conversation_id, reference, phase)
            )
            return previous == evidence
        # A conflicting receipt may have moved to the dedupe table during INSERT.
        previous = await session.scalar(
            _published_receipt(owner, conversation_id, reference, phase)
        )
        if previous is None:
            return True
        await session.execute(delete(row).where(row.sequence == sequence))
        return previous == evidence


async def publish_next_ingress(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
    *,
    now: datetime | None = None,
) -> bool:
    due = now or datetime.now(UTC)
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        row = StoredTrajectoryIngress
        earlier = aliased(row)
        statement = (
            select(row)
            .where(
                ~row.published,
                ~row.parked,
                row.ready_at <= due,
                ~exists().where(
                    ~earlier.published,
                    earlier.sequence < row.sequence,
                    earlier.owner == row.owner,
                    earlier.conversation_id == row.conversation_id,
                    earlier.reference == row.reference,
                ),
            )
            .order_by(row.ready_at, row.sequence)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        entry = await session.scalar(statement)
        if entry is None:
            return False
        try:
            async with asyncio.timeout(_PUBLISH_TIMEOUT):
                await publish(entry)
        except Exception as exc:
            entry.failures += 1
            code = exc.status_code if isinstance(exc, HTTPException) else None
            terminal = (
                code is not None and code < 500 and code not in _RETRYABLE_CLIENT_ERRORS
            )
            entry.parked = terminal or entry.failures >= _MAX_FAILURES
            entry.ready_at = (now or datetime.now(UTC)) + timedelta(
                seconds=min(60, 2 ** min(entry.failures, 6)),
            )
            if entry.parked or entry.failures in (1, 4, 16):
                logger.warning(
                    'Trajectory receipt upload failed (sequence=%d, reason=%s, attempts=%d, parked=%s)',
                    entry.sequence,
                    f'HTTP {code}' if code is not None else type(exc).__name__,
                    entry.failures,
                    entry.parked,
                )
        else:
            entry.published = True
            entry.published_at = now or datetime.now(UTC)
        return True


async def retry_parked_ingress(sequence: int) -> bool:
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        row = StoredTrajectoryIngress
        return (
            await session.scalar(
                update(row)
                .where(row.sequence == sequence, row.parked, ~row.published)
                .values(parked=False, failures=0, ready_at=func.now())
                .returning(row.sequence)
            )
            is not None
        )


def _deleted_conversation(row):
    return exists().where(
        StoredConversationMetadata.conversation_id == cast(row.conversation_id, String),
        StoredConversationMetadata.deleted_at.is_not(None),
    )


async def prune_published_ingress(*, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    sessions = await ingress_sessions()
    row = StoredTrajectoryIngress
    history = StoredPublishedIngress
    async with sessions.begin() as session:
        if not await session.scalar(
            select(func.pg_try_advisory_xact_lock(_CLEANUP_LOCK))
        ):
            return
        published_at = func.coalesce(row.published_at, row.ready_at)
        rows = await session.scalars(
            select(row)
            .where(
                row.published,
                (published_at <= now - _PUBLISHED_RETENTION)
                | _deleted_conversation(row),
            )
            .order_by(published_at, row.sequence)
            .limit(_CLEANUP_BATCH_SIZE)
        )
        receipts: dict[tuple[str, UUID, UUID], dict[str, dict[str, Any]]] = {}
        sequences = []
        for entry in rows:
            key = (entry.owner, entry.conversation_id, entry.reference)
            receipts.setdefault(key, {})[entry.phase] = entry.evidence
            sequences.append(entry.sequence)
        if receipts:
            statement = insert(history).values(
                [
                    {
                        'owner': owner,
                        'conversation_id': conversation_id,
                        'reference': reference,
                        'receipts': phases,
                    }
                    for (owner, conversation_id, reference), phases in receipts.items()
                ]
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[
                        history.owner,
                        history.conversation_id,
                        history.reference,
                    ],
                    set_={
                        'receipts': history.receipts.op('||')(
                            statement.excluded.receipts
                        )
                    },
                )
            )
            await session.execute(delete(row).where(row.sequence.in_(sequences)))
        history_key = tuple_(history.owner, history.conversation_id, history.reference)
        removed = (
            select(history.owner, history.conversation_id, history.reference)
            .where(_deleted_conversation(history))
            .order_by(history.owner, history.conversation_id, history.reference)
            .limit(_CLEANUP_BATCH_SIZE)
        )
        await session.execute(delete(history).where(history_key.in_(removed)))


async def publish_ingress_outbox(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
) -> None:
    delay = 1
    loop = asyncio.get_running_loop()
    cleanup_at = loop.time()
    while True:
        if loop.time() >= cleanup_at:
            cleanup_at = loop.time() + _CLEANUP_INTERVAL
            try:
                await prune_published_ingress()
            except Exception as exc:
                logger.warning(
                    'Trajectory outbox cleanup failed (%s)', type(exc).__name__
                )
        try:
            if not await publish_next_ingress(publish):
                await asyncio.sleep(2)
            delay = 1
        except Exception as exc:
            if delay <= 2:
                logger.warning(
                    'Trajectory ingress outbox unavailable (%s)', type(exc).__name__
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='Retry publication of a parked ingress receipt.'
    )
    parser.add_argument(
        'sequence', type=int, help='Outbox sequence reported when publication parked'
    )
    args = parser.parse_args()
    if not asyncio.run(retry_parked_ingress(args.sequence)):
        parser.exit(1, 'No parked ingress receipt with that sequence.\n')
