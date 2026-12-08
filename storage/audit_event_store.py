"""Database operations for the audit log."""

from __future__ import annotations

from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from storage.audit_event import AuditEvent
from storage.database import a_session_maker


class AuditEventStore:
    """Every method opens its own session and commits what it changes."""

    @staticmethod
    async def insert(event: dict[str, Any]) -> None:
        """Add one event, keyed by column name.

        A second insert with the same ``event_id`` is ignored, so recording
        the same change twice leaves one row.
        """
        async with a_session_maker() as session:
            await session.execute(
                pg_insert(AuditEvent)
                .values(**event)
                .on_conflict_do_nothing(index_elements=['event_id'])
            )
            await session.commit()

    @staticmethod
    async def list_for_org(
        org_id: UUID, before_id: int | None, limit: int
    ) -> Sequence[AuditEvent]:
        """An organization's events, newest first, older than ``before_id``."""
        query = select(AuditEvent).where(AuditEvent.org_id == org_id)
        if before_id is not None:
            query = query.where(AuditEvent.id < before_id)
        async with a_session_maker() as session:
            result = await session.execute(
                query.order_by(AuditEvent.id.desc()).limit(limit)
            )
            return result.scalars().all()
