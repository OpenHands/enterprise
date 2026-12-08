"""Database operations for the MCP server allowlist."""

from __future__ import annotations

from typing import Any, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from storage.database import a_session_maker
from storage.mcp_server_allowlist import McpServerAllowlistEntry


class AllowlistEntryExistsError(Exception):
    pass


class McpServerAllowlistStore:
    """Every method opens its own session and commits what it changes."""

    @staticmethod
    async def list_enabled() -> Sequence[McpServerAllowlistEntry]:
        async with a_session_maker() as session:
            result = await session.execute(
                select(McpServerAllowlistEntry).where(McpServerAllowlistEntry.enabled)
            )
            return result.scalars().all()

    @staticmethod
    async def list_page(
        offset: int, limit: int, query: str | None
    ) -> tuple[Sequence[McpServerAllowlistEntry], int]:
        """One page ordered by host then path, and the total that match ``query``."""
        match = select(McpServerAllowlistEntry)
        if query:
            match = match.where(
                or_(
                    McpServerAllowlistEntry.host_pattern.icontains(
                        query, autoescape=True
                    ),
                    McpServerAllowlistEntry.description.icontains(
                        query, autoescape=True
                    ),
                )
            )
        async with a_session_maker() as session:
            total = await session.scalar(
                select(func.count()).select_from(match.subquery())
            )
            result = await session.execute(
                match.order_by(
                    McpServerAllowlistEntry.host_pattern,
                    McpServerAllowlistEntry.path_prefix,
                    McpServerAllowlistEntry.id,
                )
                .offset(offset)
                .limit(limit)
            )
            return result.scalars().all(), total or 0

    @staticmethod
    async def get(entry_id: int) -> McpServerAllowlistEntry | None:
        async with a_session_maker() as session:
            return await session.get(McpServerAllowlistEntry, entry_id)

    @staticmethod
    async def create(
        values: dict[str, Any], created_by: str
    ) -> McpServerAllowlistEntry:
        entry = McpServerAllowlistEntry(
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
    ) -> McpServerAllowlistEntry | None:
        async with a_session_maker() as session:
            entry = await session.get(McpServerAllowlistEntry, entry_id)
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
    async def delete(entry_id: int) -> McpServerAllowlistEntry | None:
        async with a_session_maker() as session:
            entry = await session.get(McpServerAllowlistEntry, entry_id)
            if entry is None:
                return None
            await session.delete(entry)
            await session.commit()
            return entry
