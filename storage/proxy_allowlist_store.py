"""Database operations for the proxy allowlist."""

from __future__ import annotations

from typing import Any, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from storage.database import a_session_maker
from storage.proxy_allowlist import ProxyAllowlistEntry


class AllowlistEntryExistsError(Exception):
    pass


class ProxyAllowlistStore:
    """Every method opens its own session and commits what it changes."""

    @staticmethod
    async def list_enabled() -> Sequence[ProxyAllowlistEntry]:
        async with a_session_maker() as session:
            result = await session.execute(
                select(ProxyAllowlistEntry).where(ProxyAllowlistEntry.enabled)
            )
            return result.scalars().all()

    @staticmethod
    async def list_page(
        offset: int, limit: int, query: str | None, purpose: str | None = None
    ) -> tuple[Sequence[ProxyAllowlistEntry], int]:
        """One page ordered by host then path, and the total that match the filters."""
        match = select(ProxyAllowlistEntry)
        if purpose:
            match = match.where(ProxyAllowlistEntry.purpose == purpose)
        if query:
            match = match.where(
                or_(
                    ProxyAllowlistEntry.host_pattern.icontains(query, autoescape=True),
                    ProxyAllowlistEntry.description.icontains(query, autoescape=True),
                )
            )
        async with a_session_maker() as session:
            total = await session.scalar(
                select(func.count()).select_from(match.subquery())
            )
            result = await session.execute(
                match.order_by(
                    ProxyAllowlistEntry.purpose,
                    ProxyAllowlistEntry.host_pattern,
                    ProxyAllowlistEntry.path_prefix,
                    ProxyAllowlistEntry.id,
                )
                .offset(offset)
                .limit(limit)
            )
            return result.scalars().all(), total or 0

    @staticmethod
    async def get(entry_id: int) -> ProxyAllowlistEntry | None:
        async with a_session_maker() as session:
            return await session.get(ProxyAllowlistEntry, entry_id)

    @staticmethod
    async def create(values: dict[str, Any], created_by: str) -> ProxyAllowlistEntry:
        entry = ProxyAllowlistEntry(
            **values, created_by=created_by, updated_by=created_by
        )
        async with a_session_maker() as session:
            session.add(entry)
            try:
                await session.commit()
            except IntegrityError as exc:
                raise AllowlistEntryExistsError from exc
            await session.refresh(entry)
            return entry

    @staticmethod
    async def update(
        entry_id: int, values: dict[str, Any], updated_by: str
    ) -> ProxyAllowlistEntry | None:
        async with a_session_maker() as session:
            entry = await session.get(ProxyAllowlistEntry, entry_id)
            if entry is None:
                return None
            for field, value in values.items():
                setattr(entry, field, value)
            entry.updated_by = updated_by
            try:
                await session.commit()
            except IntegrityError as exc:
                raise AllowlistEntryExistsError from exc
            await session.refresh(entry)
            return entry

    @staticmethod
    async def delete(entry_id: int) -> ProxyAllowlistEntry | None:
        async with a_session_maker() as session:
            entry = await session.get(ProxyAllowlistEntry, entry_id)
            if entry is None:
                return None
            await session.delete(entry)
            await session.commit()
            return entry
