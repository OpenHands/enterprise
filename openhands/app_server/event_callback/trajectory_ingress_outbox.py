import argparse
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any
from uuid import UUID

from ddtrace.internal.metrics import DogStatsdClient
from fastapi import HTTPException
from sqlalchemy import (
    JSON,
    Integer,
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
_PARKED_RETRY_DELAY = timedelta(hours=1)
_PUBLISH_TIMEOUT = 30
_PUBLISHED_RETENTION = timedelta(days=7)
_CLEANUP_INTERVAL = 60
_CLEANUP_BATCH_SIZE = 1000
_CLEANUP_LOCK = 0x4F4854494E475245
_GAP_LIST_PAGE_SIZE = 100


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
    parked_reason: Mapped[str | None]
    retry_scheduled: Mapped[bool] = mapped_column(default=False)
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
        return await stage_ingress(
            session, owner, conversation_id, reference, phase, evidence
        )


async def stage_ingress(
    session: AsyncSession,
    owner: str,
    conversation_id: UUID,
    reference: UUID,
    phase: str,
    evidence: dict[str, Any],
) -> bool:
    if phase in {'requested', 'dispatched'} and await _locked_conversation_deleted(
        session, conversation_id
    ):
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
            index_elements=[row.owner, row.conversation_id, row.reference, row.phase]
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


def _unpublished_predecessor(row):
    earlier = aliased(row)
    return exists().where(
        ~earlier.published,
        earlier.sequence < row.sequence,
        earlier.owner == row.owner,
        earlier.conversation_id == row.conversation_id,
        earlier.reference == row.reference,
    )


async def _locked_conversation_deleted(
    session: AsyncSession, conversation_id: UUID
) -> bool:
    deleted_at = await session.scalar(
        select(StoredConversationMetadata.deleted_at)
        .where(StoredConversationMetadata.conversation_id == str(conversation_id))
        .with_for_update(read=True)
    )
    return deleted_at is not None


def _operator_retry(row):
    return ~row.parked & row.retry_scheduled


async def publish_next_ingress(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
    *,
    now: datetime | None = None,
) -> bool:
    due = now or datetime.now(UTC)
    sessions = await ingress_sessions()
    gap_log: tuple[int, str, dict[str, Any]] | None = None
    async with sessions.begin() as session:
        row = StoredTrajectoryIngress
        deleted = _deleted_conversation(row)
        statement = (
            select(row)
            .where(
                ~row.published,
                ~row.parked | row.retry_scheduled,
                ~deleted | _operator_retry(row),
                row.ready_at <= due,
                ~_unpublished_predecessor(row),
            )
            .order_by(row.ready_at, row.sequence)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        entry = await session.scalar(statement)
        if entry is None:
            return False
        conversation_deleted = await _locked_conversation_deleted(
            session, entry.conversation_id
        )
        if conversation_deleted and (entry.parked or not entry.retry_scheduled):
            return True
        was_gap = entry.parked or entry.parked_reason is not None
        entry.retry_scheduled = False
        try:
            async with asyncio.timeout(_PUBLISH_TIMEOUT):
                await publish(entry)
        except Exception as exc:
            entry.failures += 1
            code = exc.status_code if isinstance(exc, HTTPException) else None
            terminal = (
                code is not None and code < 500 and code not in _RETRYABLE_CLIENT_ERRORS
            )
            reason = f'HTTP {code}' if code is not None else type(exc).__name__
            entry.parked = (
                terminal or conversation_deleted or entry.failures >= _MAX_FAILURES
            )
            entry.retry_scheduled = (
                entry.parked and not terminal and not conversation_deleted
            )
            delay = (
                _PARKED_RETRY_DELAY
                if entry.retry_scheduled
                else timedelta(seconds=min(60, 2 ** min(entry.failures, 6)))
            )
            entry.ready_at = (now or datetime.now(UTC)) + delay
            if entry.parked:
                entry.parked_reason = reason
                gap_log = (
                    logging.WARNING,
                    'trajectory_ingress_gap_parked',
                    {
                        'sequence': entry.sequence,
                        'phase': entry.phase,
                        'reason': reason,
                        'attempts': entry.failures,
                        'retry_scheduled': entry.retry_scheduled,
                    },
                )
            elif entry.failures in (1, 4, 16):
                logger.warning(
                    'Trajectory receipt upload failed (sequence=%d, reason=%s, attempts=%d)',
                    entry.sequence,
                    reason,
                    entry.failures,
                )
        else:
            entry.published = True
            entry.published_at = now or datetime.now(UTC)
            entry.parked = False
            entry.parked_reason = None
            if was_gap:
                gap_log = (
                    logging.INFO,
                    'trajectory_ingress_gap_recovered',
                    {'sequence': entry.sequence, 'phase': entry.phase},
                )
    if gap_log is not None:
        level, message, fields = gap_log
        logger.log(level, message, extra=fields)
    return True


def _requeue_ingress(*conditions):
    row = StoredTrajectoryIngress
    deleted = _deleted_conversation(row)
    return (
        update(row)
        .where(
            ~row.published,
            row.parked | (deleted & ~row.retry_scheduled),
            *conditions,
        )
        .values(
            parked=False,
            parked_reason=func.coalesce(row.parked_reason, 'unknown'),
            retry_scheduled=deleted,
            failures=0,
            ready_at=func.now(),
        )
        .returning(row.sequence)
    )


async def retry_parked_ingress(sequence: int) -> bool:
    sessions = await ingress_sessions()
    row = StoredTrajectoryIngress
    async with sessions.begin() as session:
        return (
            await session.scalar(
                _requeue_ingress(
                    row.sequence == sequence,
                    ~_deleted_conversation(row) | ~_unpublished_predecessor(row),
                )
            )
            is not None
        )


def _retryable_http_failure(reason):
    code = cast(func.substring(reason, r'^HTTP ([0-9]{3})$'), Integer)
    return (code >= 500) | code.in_(_RETRYABLE_CLIENT_ERRORS)


async def retry_deleted_ingress_gaps(after_sequence: int = 0) -> list[int]:
    row = StoredTrajectoryIngress
    candidates = (
        select(row.sequence)
        .where(
            ~row.published,
            ~_operator_retry(row),
            row.sequence > after_sequence,
            _deleted_conversation(row),
            ~_unpublished_predecessor(row),
            (~row.parked & row.parked_reason.is_(None) & (row.failures == 0))
            | _retryable_http_failure(row.parked_reason)
            | (row.parked_reason == 'TimeoutError'),
        )
        .order_by(row.sequence)
        .limit(_GAP_LIST_PAGE_SIZE)
        .with_for_update(skip_locked=True)
        .cte('candidates')
        .prefix_with('MATERIALIZED')
    )
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        requeued = await session.scalars(
            _requeue_ingress(row.sequence == candidates.c.sequence)
        )
        return sorted(requeued)


async def purge_deleted_ingress(
    conversation_id: UUID, after_sequence: int = 0
) -> list[int]:
    row = StoredTrajectoryIngress
    candidates = (
        select(row.sequence)
        .where(
            row.conversation_id == conversation_id,
            row.sequence > after_sequence,
            ~row.published,
            ~_operator_retry(row),
            _deleted_conversation(row),
        )
        .order_by(row.sequence)
        .limit(_GAP_LIST_PAGE_SIZE)
        .with_for_update(skip_locked=True)
        .cte('candidates')
        .prefix_with('MATERIALIZED')
    )
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        purged = await session.scalars(
            delete(row)
            .where(row.sequence == candidates.c.sequence)
            .returning(row.sequence)
        )
        return sorted(purged)


def _has_gap():
    row = StoredTrajectoryIngress
    return row.parked | row.parked_reason.is_not(None)


async def print_ingress_gaps(after_sequence: int = 0, *, deleted: bool = False) -> None:
    sessions = await ingress_sessions()
    row = StoredTrajectoryIngress
    deleted_conversation = _deleted_conversation(row)
    async with sessions() as session:
        gaps = await session.execute(
            select(
                row.sequence,
                row.conversation_id,
                row.phase,
                row.failures,
                row.parked_reason,
                row.parked,
                row.retry_scheduled,
                row.ready_at,
            )
            .where(
                ~row.published,
                row.sequence > after_sequence,
                deleted_conversation if deleted else ~deleted_conversation & _has_gap(),
            )
            .order_by(row.sequence)
            .limit(_GAP_LIST_PAGE_SIZE)
        )
        for (
            sequence,
            conversation_id,
            phase,
            failures,
            reason,
            parked,
            scheduled,
            ready_at,
        ) in gaps:
            automatic = scheduled and not parked if deleted else not parked or scheduled
            retry_at = ready_at.isoformat() if automatic else 'manual'
            scope = f' conversation_id={conversation_id}' if deleted else ''
            print(
                f'sequence={sequence}{scope} phase={phase} attempts={failures} '
                f'reason={reason or "unknown"} retry_at={retry_at}'
            )


def _deleted_conversation(row):
    return exists().where(
        StoredConversationMetadata.conversation_id == cast(row.conversation_id, String),
        StoredConversationMetadata.deleted_at.is_not(None),
    )


@cache
def _gap_metrics() -> DogStatsdClient:
    return DogStatsdClient(namespace='openhands.trajectory_ingress')


def _report_gap_metrics(live_count: int, deleted_count: int) -> None:
    client = _gap_metrics()
    client.gauge('unresolved_gaps', live_count, tags={'conversation_state': 'live'})
    client.gauge(
        'unresolved_gaps', deleted_count, tags={'conversation_state': 'deleted'}
    )


async def _hold_deleted_parked_gaps(session: AsyncSession) -> None:
    row = StoredTrajectoryIngress
    scheduled = (
        select(row.sequence)
        .where(
            ~row.published, row.parked, row.retry_scheduled, _deleted_conversation(row)
        )
        .order_by(row.ready_at, row.sequence)
        .limit(_CLEANUP_BATCH_SIZE)
        .with_for_update(skip_locked=True)
        .cte('scheduled')
        .prefix_with('MATERIALIZED')
    )
    await session.execute(
        update(row)
        .where(row.sequence == scheduled.c.sequence)
        .values(retry_scheduled=False)
    )


async def _resume_exhausted_transient_gaps(session: AsyncSession) -> None:
    row = StoredTrajectoryIngress
    resumable = (
        select(row.sequence)
        .where(
            ~row.published,
            row.parked,
            ~row.retry_scheduled,
            ~_deleted_conversation(row),
            row.failures > _MAX_FAILURES,
            row.parked_reason != 'unknown',
            ~row.parked_reason.startswith('HTTP ')
            | _retryable_http_failure(row.parked_reason),
        )
        .order_by(row.sequence)
        .limit(_CLEANUP_BATCH_SIZE)
        .with_for_update(skip_locked=True)
        .cte('resumable')
        .prefix_with('MATERIALIZED')
    )
    await session.execute(
        update(row)
        .where(row.sequence == resumable.c.sequence)
        .values(retry_scheduled=True)
    )


async def maintain_ingress_outbox(*, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    sessions = await ingress_sessions()
    row = StoredTrajectoryIngress
    history = StoredPublishedIngress
    async with sessions.begin() as session:
        if not await session.scalar(
            select(func.pg_try_advisory_xact_lock(_CLEANUP_LOCK))
        ):
            return
        await _hold_deleted_parked_gaps(session)
        await _resume_exhausted_transient_gaps(session)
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
            .join(
                StoredConversationMetadata,
                StoredConversationMetadata.conversation_id
                == cast(history.conversation_id, String),
            )
            .where(StoredConversationMetadata.deleted_at.is_not(None))
            .limit(_CLEANUP_BATCH_SIZE)
        )
        await session.execute(delete(history).where(history_key.in_(removed)))
        gap_counts = await session.execute(
            select(func.count(), func.count().filter(_deleted_conversation(row)))
            .select_from(row)
            .where(~row.published, _has_gap() | _deleted_conversation(row))
        )
        total_gap_count, deleted_gap_count = gap_counts.one()
        live_gap_count = total_gap_count - deleted_gap_count
    logger.info(
        'trajectory_ingress_gap_backlog',
        extra={
            'unresolved_gap_count': live_gap_count,
            'deleted_gap_count': deleted_gap_count,
        },
    )
    await asyncio.to_thread(_report_gap_metrics, live_gap_count, deleted_gap_count)


async def _maintain_ingress_periodically() -> None:
    while True:
        try:
            await maintain_ingress_outbox()
        except Exception as exc:
            logger.warning('Trajectory outbox cleanup failed (%s)', type(exc).__name__)
        await asyncio.sleep(_CLEANUP_INTERVAL)


async def publish_ingress_outbox(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
) -> None:
    delay = 1
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_maintain_ingress_periodically())
        while True:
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
        description='Inspect, retry, or purge ingress receipts.'
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--list', action='store_true', help='List unresolved gaps')
    action.add_argument(
        '--retry-deleted',
        action='store_true',
        help='Retry a page of eligible held receipts from deleted conversations',
    )
    action.add_argument(
        '--purge-deleted',
        metavar='CONVERSATION_ID',
        type=UUID,
        help='Purge a page of held receipts for one deleted conversation',
    )
    action.add_argument(
        'sequence', type=int, nargs='?', help='Retry a parked or held sequence'
    )
    parser.add_argument(
        '--after-sequence', type=int, default=0, help='Page through gaps'
    )
    parser.add_argument(
        '--deleted', action='store_true', help='List deleted conversations'
    )
    args = parser.parse_args()
    if args.list:
        asyncio.run(print_ingress_gaps(args.after_sequence, deleted=args.deleted))
    elif args.retry_deleted:
        for sequence in asyncio.run(retry_deleted_ingress_gaps(args.after_sequence)):
            print(sequence)
    elif args.purge_deleted:
        for sequence in asyncio.run(
            purge_deleted_ingress(args.purge_deleted, args.after_sequence)
        ):
            print(sequence)
    elif not asyncio.run(retry_parked_ingress(args.sequence)):
        parser.exit(
            1, 'No eligible parked or held ingress receipt with that sequence.\n'
        )
