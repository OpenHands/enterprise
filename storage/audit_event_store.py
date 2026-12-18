"""Database operations for the audit log."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Collection, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from storage.audit_event import AuditEvent
from storage.database import a_session_maker

# How many events the retention purge deletes in one transaction.
PURGE_BATCH_SIZE = 10_000


@dataclass(frozen=True)
class TargetHistory:
    """One target whose events name it by several IDs, such as an organization
    secret that was renamed.

    Each span is an ID the target has had, the event ID its events under that
    ID start at, and the event ID they end before. ``None`` leaves that end
    open.
    """

    target_type: str
    spans: tuple[tuple[str, int | None, int | None], ...]


@dataclass(frozen=True)
class AuditEventFilter:
    """What narrows a list of events. Every value that is set has to match."""

    occurred_at__gte: datetime | None = None
    occurred_at__lt: datetime | None = None
    category: str | None = None
    action: str | None = None
    outcome: str | None = None
    # The whole address, in any case.
    actor_email: str | None = None
    # Part of the actor's email address or of the target's name, in any case.
    search: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    target_history: TargetHistory | None = None


def _in_span(target_id: str, start: int | None, end: int | None) -> ColumnElement[bool]:
    """The events under ``target_id`` from event ``start`` up to event ``end``."""
    clauses = [AuditEvent.target_id == target_id]
    if start is not None:
        clauses.append(AuditEvent.id >= start)
    if end is not None:
        clauses.append(AuditEvent.id < end)
    return and_(*clauses)


def _narrowed(
    query: Select[tuple[AuditEvent]], filters: AuditEventFilter
) -> Select[tuple[AuditEvent]]:
    """``query`` with every filter that is set."""
    if filters.occurred_at__gte:
        query = query.where(AuditEvent.occurred_at >= filters.occurred_at__gte)
    if filters.occurred_at__lt:
        query = query.where(AuditEvent.occurred_at < filters.occurred_at__lt)
    if filters.category:
        query = query.where(AuditEvent.category == filters.category)
    if filters.action:
        query = query.where(AuditEvent.action == filters.action)
    if filters.outcome:
        query = query.where(AuditEvent.outcome == filters.outcome)
    if filters.actor_email:
        query = query.where(
            func.lower(AuditEvent.actor_email) == filters.actor_email.lower()
        )
    if filters.search:
        query = query.where(
            or_(
                AuditEvent.actor_email.icontains(filters.search, autoescape=True),
                AuditEvent.target_name.icontains(filters.search, autoescape=True),
            )
        )
    if filters.target_type:
        query = query.where(AuditEvent.target_type == filters.target_type)
    if filters.target_id:
        query = query.where(AuditEvent.target_id == filters.target_id)
    if filters.target_history:
        query = query.where(
            AuditEvent.target_type == filters.target_history.target_type,
            or_(*(_in_span(*span) for span in filters.target_history.spans)),
        )
    return query


class AuditEventStore:
    """Every method opens its own session and commits what it changes."""

    @staticmethod
    async def insert(event: dict[str, Any]) -> bool:
        """Add one event, keyed by column name, and tell whether it was added.

        A second insert with the same ``event_id`` is ignored and returns
        ``False``, so recording the same change twice leaves one row.
        """
        async with a_session_maker() as session:
            added = await session.scalar(
                pg_insert(AuditEvent)
                .values(**event)
                .on_conflict_do_nothing(index_elements=['event_id'])
                .returning(AuditEvent.id)
            )
            await session.commit()
        return added is not None

    @staticmethod
    async def latest_occurred_at(source: str, since: datetime) -> datetime | None:
        """When the newest event from ``source`` happened, looking back no
        further than ``since``. ``None`` when there is none.
        """
        async with a_session_maker() as session:
            return await session.scalar(
                select(AuditEvent.occurred_at)
                .where(AuditEvent.source == source, AuditEvent.occurred_at >= since)
                .order_by(AuditEvent.occurred_at.desc())
                .limit(1)
            )

    @staticmethod
    async def list_for_org(
        org_id: UUID, before_id: int | None, limit: int, filters: AuditEventFilter
    ) -> Sequence[AuditEvent]:
        """An organization's events that match ``filters``, newest first, older
        than ``before_id``.
        """
        query = _narrowed(
            select(AuditEvent).where(AuditEvent.org_id == org_id), filters
        )
        if before_id is not None:
            query = query.where(AuditEvent.id < before_id)
        async with a_session_maker() as session:
            result = await session.execute(
                query.order_by(AuditEvent.id.desc()).limit(limit)
            )
            return result.scalars().all()

    @staticmethod
    async def list_for_instance(
        before_id: int | None,
        limit: int,
        filters: AuditEventFilter,
        *,
        org_id: UUID | None = None,
        instance_only: bool = False,
        actor_role: str | None = None,
    ) -> Sequence[AuditEvent]:
        """Events of every organization and of none that match ``filters``,
        newest first, older than ``before_id``.

        ``instance_only`` keeps the events with no organization, and ``org_id``
        those of one organization. ``actor_role`` matches exactly.
        """
        query = _narrowed(select(AuditEvent), filters)
        if instance_only:
            query = query.where(AuditEvent.org_id.is_(None))
        elif org_id is not None:
            query = query.where(AuditEvent.org_id == org_id)
        if actor_role:
            query = query.where(AuditEvent.actor_role == actor_role)
        if before_id is not None:
            query = query.where(AuditEvent.id < before_id)
        async with a_session_maker() as session:
            result = await session.execute(
                query.order_by(AuditEvent.id.desc()).limit(limit)
            )
            return result.scalars().all()

    @staticmethod
    async def list_target_events(
        org_id: UUID, target_type: str, actions: Collection[str]
    ) -> Sequence[AuditEvent]:
        """An organization's successful events with one of ``actions`` on the
        targets of ``target_type``, oldest first.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                select(AuditEvent)
                .where(
                    AuditEvent.org_id == org_id,
                    AuditEvent.target_type == target_type,
                    AuditEvent.outcome == 'success',
                    AuditEvent.action.in_(actions),
                )
                .order_by(AuditEvent.id)
            )
            return result.scalars().all()

    @staticmethod
    async def latest_per_target(org_id: UUID, target_type: str) -> Sequence[AuditEvent]:
        """The newest successful event under each target ID of ``target_type``
        in an organization, in the order of the IDs.
        """
        newest = (
            select(func.max(AuditEvent.id))
            .where(
                AuditEvent.org_id == org_id,
                AuditEvent.target_type == target_type,
                AuditEvent.outcome == 'success',
            )
            .group_by(AuditEvent.target_id)
        )
        async with a_session_maker() as session:
            result = await session.execute(
                select(AuditEvent)
                .where(AuditEvent.id.in_(newest))
                .order_by(AuditEvent.target_id)
            )
            return result.scalars().all()

    @staticmethod
    async def purge_before(cutoff: datetime) -> int:
        """Delete the events older than ``cutoff`` and return how many.

        The oldest go first, ``PURGE_BATCH_SIZE`` to a transaction. A large
        backlog therefore holds no long transaction, and a run that is stopped
        keeps what it deleted, so the next run carries on from there.

        This is the retention job's delete, the only one the database allows:
        a trigger rejects a DELETE on ``audit_event`` unless its transaction
        has set ``audit_event.retention_purge`` (migration 250).
        """
        batch = (
            select(AuditEvent.id)
            .where(AuditEvent.occurred_at < cutoff)
            .order_by(AuditEvent.occurred_at)
            .limit(PURGE_BATCH_SIZE)
        )
        purged = 0
        async with a_session_maker() as session:
            while True:
                # SET LOCAL ends with its transaction, so every batch sets it.
                await session.execute(
                    text("SET LOCAL audit_event.retention_purge = 'on'")
                )
                result = await session.execute(
                    delete(AuditEvent)
                    .where(AuditEvent.id.in_(batch))
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                purged += result.rowcount
                if result.rowcount < PURGE_BATCH_SIZE:
                    return purged
