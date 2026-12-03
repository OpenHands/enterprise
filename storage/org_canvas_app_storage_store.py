"""Store for what an Agent Canvas App saves for a member or for their organization.

Only an app the organization approved can read or write its keys. Callers
validate keys and values and authorize the member.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.org_canvas_app import StoredOrgCanvasApp, StoredOrgCanvasAppStorage
from storage.org_canvas_app_store import OrgCanvasAppNotFoundError

# The most keys an app may store for one member, or for the organization.
MAX_STORAGE_KEYS = 1000


class OrgCanvasAppStorageKeyNotFoundError(Exception):
    """Raised when the app has stored nothing under that key."""


class OrgCanvasAppStorageFullError(Exception):
    """Raised when a new key would take the app past ``MAX_STORAGE_KEYS``."""


@dataclass
class OrgCanvasAppStorageStore:
    """The keys app ``name`` stored for ``user_id``, or for the organization.

    ``user_id`` is ``None`` for the keys shared with the organization.
    """

    org_id: UUID
    name: str
    user_id: UUID | None

    def _owned(self) -> ColumnElement[bool]:
        """Matches the rows of this app and owner."""
        owner = (
            StoredOrgCanvasAppStorage.user_id.is_(None)
            if self.user_id is None
            else StoredOrgCanvasAppStorage.user_id == self.user_id
        )
        return and_(
            StoredOrgCanvasAppStorage.org_id == self.org_id,
            StoredOrgCanvasAppStorage.name == self.name,
            owner,
        )

    def _lock_key(self) -> int:
        """A signed 64-bit advisory lock key for this app and owner."""
        owner = '' if self.user_id is None else str(self.user_id)
        digest = hashlib.blake2b(
            f'org_canvas_app_storage\0{self.org_id}\0{self.name}\0{owner}'.encode(),
            digest_size=8,
        ).digest()
        return int.from_bytes(digest, 'big', signed=True)

    async def _require_app(self, session: AsyncSession, *, hold: bool = False) -> None:
        """Raise ``OrgCanvasAppNotFoundError`` unless the org approved the app.

        With ``hold``, the app cannot be removed until the transaction ends.
        """
        query = select(StoredOrgCanvasApp.name).where(
            StoredOrgCanvasApp.org_id == self.org_id,
            StoredOrgCanvasApp.name == self.name,
        )
        if hold:
            # FOR KEY SHARE: blocks removing the app, not other writes.
            query = query.with_for_update(read=True, key_share=True)
        if (await session.execute(query)).scalar_one_or_none() is None:
            raise OrgCanvasAppNotFoundError(self.name)

    async def list_keys(self, prefix: str = '') -> list[str]:
        """The keys that start with ``prefix``, in code point order."""
        async with a_session_maker() as session:
            await self._require_app(session)
            return list(
                (
                    await session.execute(
                        select(StoredOrgCanvasAppStorage.key)
                        .where(
                            self._owned(),
                            StoredOrgCanvasAppStorage.key.startswith(
                                prefix, autoescape=True
                            ),
                        )
                        .order_by(StoredOrgCanvasAppStorage.key.collate('C'))
                    )
                ).scalars()
            )

    async def get(self, key: str) -> Any:
        """The value stored under ``key``."""
        async with a_session_maker() as session:
            await self._require_app(session)
            row = (
                await session.execute(
                    select(StoredOrgCanvasAppStorage.value).where(
                        self._owned(), StoredOrgCanvasAppStorage.key == key
                    )
                )
            ).one_or_none()
            if row is None:
                raise OrgCanvasAppStorageKeyNotFoundError(key)
            return row.value

    async def put(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key``, replacing what was there.

        A new key past ``MAX_STORAGE_KEYS`` raises
        ``OrgCanvasAppStorageFullError``; replacing a key always works.
        """
        async with a_session_maker() as session:
            await self._require_app(session, hold=True)
            # Each transaction sees only committed rows, so two writes of new
            # keys could both count 999 and both insert. Writes of the same
            # app and owner take this lock first and run one at a time, and
            # each counts after the previous one committed.
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:lock_key)'),
                {'lock_key': self._lock_key()},
            )
            updated = await session.execute(
                update(StoredOrgCanvasAppStorage)
                .where(self._owned(), StoredOrgCanvasAppStorage.key == key)
                .values(value=value)
            )
            if updated.rowcount == 0:
                count = (
                    await session.execute(
                        select(func.count())
                        .select_from(StoredOrgCanvasAppStorage)
                        .where(self._owned())
                    )
                ).scalar_one()
                if count >= MAX_STORAGE_KEYS:
                    raise OrgCanvasAppStorageFullError(key)
                await session.execute(
                    insert(StoredOrgCanvasAppStorage).values(
                        org_id=self.org_id,
                        name=self.name,
                        user_id=self.user_id,
                        key=key,
                        value=value,
                    )
                )
            await session.commit()

    async def delete(self, key: str) -> None:
        """Remove ``key``."""
        async with a_session_maker() as session:
            await self._require_app(session)
            result = await session.execute(
                delete(StoredOrgCanvasAppStorage).where(
                    self._owned(), StoredOrgCanvasAppStorage.key == key
                )
            )
            if result.rowcount == 0:
                raise OrgCanvasAppStorageKeyNotFoundError(key)
            await session.commit()
