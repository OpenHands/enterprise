import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import JSON, UniqueConstraint, Uuid, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, aliased, mapped_column

from openhands.app_server.utils.sql_utils import Base, UtcDateTime

logger = logging.getLogger(__name__)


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


async def ingress_sessions() -> async_sessionmaker[AsyncSession]:
    from openhands.app_server.config import get_global_config

    return await get_global_config().db_session.get_async_session_maker()


def _receipt_query(owner: str, conversation_id: UUID, reference: UUID, phase: str):
    row = StoredTrajectoryIngress
    return select(row.evidence).where(
        row.owner == owner,
        row.conversation_id == conversation_id,
        row.reference == reference,
        row.phase == phase,
    )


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
        if await session.scalar(statement) is not None:
            return True
        previous = await session.scalar(
            _receipt_query(owner, conversation_id, reference, phase)
        )
        return previous == evidence


async def publish_next_ingress(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
    *,
    now: datetime | None = None,
) -> bool:
    now = now or datetime.now(UTC)
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        row = StoredTrajectoryIngress
        earlier = aliased(row)
        statement = (
            select(row)
            .where(
                ~row.published,
                row.ready_at <= now,
                ~exists().where(
                    ~earlier.published,
                    earlier.sequence < row.sequence,
                    earlier.owner == row.owner,
                    earlier.conversation_id == row.conversation_id,
                    earlier.reference == row.reference,
                ),
            )
            .order_by(row.sequence)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        entry = await session.scalar(statement)
        if entry is None:
            return False
        try:
            await publish(entry)
        except HTTPException as exc:
            entry.failures += 1
            entry.ready_at = now + timedelta(
                seconds=min(60, 2 ** min(entry.failures, 6))
            )
            if entry.failures in (1, 4, 16):
                logger.warning('Trajectory receipt upload failed (%d)', exc.status_code)
        else:
            entry.published = True
        return True


async def publish_ingress_outbox(
    publish: Callable[[StoredTrajectoryIngress], Awaitable[None]],
) -> None:
    delay = 1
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
