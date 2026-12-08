"""Store for what an Agent Canvas App saves for a member or for their organization.

Only an app the organization approved can read or write its keys. Callers
validate keys and values and authorize the member.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Row,
    and_,
    delete,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.org_canvas_app import StoredOrgCanvasApp, StoredOrgCanvasAppStorage
from storage.org_canvas_app_store import OrgCanvasAppNotFoundError

# The most an app may store for one member, or for the organization's shared
# keys: keys, and bytes of compact UTF-8 JSON.
MAX_STORAGE_KEYS = 1000
MAX_STORAGE_BYTES = 25 * 1024 * 1024
# The most bytes an app may store in one organization, all members together.
MAX_APP_STORAGE_BYTES = 250 * 1024 * 1024


class OrgCanvasAppStorageKeyNotFoundError(Exception):
    """Raised when the app has stored nothing under that key."""


class OrgCanvasAppStorageFullError(Exception):
    """Raised when a write would take the app past a storage limit.

    The message says which limit, for the caller to show.
    """


def _size(value: Any) -> int:
    """Bytes of ``value`` as compact UTF-8 JSON."""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    )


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

    def _of_app(self) -> ColumnElement[bool]:
        """Matches the rows of this app, whoever owns them."""
        return and_(
            StoredOrgCanvasAppStorage.org_id == self.org_id,
            StoredOrgCanvasAppStorage.name == self.name,
        )

    def _lock_key(self) -> int:
        """A signed 64-bit advisory lock key for this app in this org."""
        digest = hashlib.blake2b(
            f'org_canvas_app_storage\0{self.org_id}\0{self.name}'.encode(),
            digest_size=8,
        ).digest()
        return int.from_bytes(digest, 'big', signed=True)

    async def _require_app(
        self, session: AsyncSession, *, hold: bool = False
    ) -> Row[tuple[str, str | None]]:
        """The app's source and path; ``OrgCanvasAppNotFoundError`` without one.

        With ``hold``, the app cannot be removed until the transaction ends.
        """
        query = select(StoredOrgCanvasApp.source, StoredOrgCanvasApp.repo_path).where(
            StoredOrgCanvasApp.org_id == self.org_id,
            StoredOrgCanvasApp.name == self.name,
        )
        if hold:
            # FOR KEY SHARE: blocks removing the app, not other writes.
            query = query.with_for_update(read=True, key_share=True)
        app = (await session.execute(query)).one_or_none()
        if app is None:
            raise OrgCanvasAppNotFoundError(self.name)
        return app

    async def _stored_bytes(
        self, session: AsyncSession, rows: ColumnElement[bool]
    ) -> int:
        return (
            await session.execute(
                select(
                    func.coalesce(func.sum(StoredOrgCanvasAppStorage.size), 0)
                ).where(rows)
            )
        ).scalar_one()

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

        Raises ``OrgCanvasAppStorageFullError`` for a new key past
        ``MAX_STORAGE_KEYS``, or for a write that grows the owner's bytes past
        ``MAX_STORAGE_BYTES`` or the app's past ``MAX_APP_STORAGE_BYTES``.
        A write that does not grow them always works.
        """
        size = _size(value)
        async with a_session_maker() as session:
            app = await self._require_app(session, hold=True)
            # Each transaction sees only committed rows, so two writes could
            # both count 999 keys and both insert. Writes of the same app in
            # the org take this lock first and run one at a time, and each
            # counts after the previous one committed.
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:lock_key)'),
                {'lock_key': self._lock_key()},
            )
            old_size = (
                await session.execute(
                    select(StoredOrgCanvasAppStorage.size).where(
                        self._owned(), StoredOrgCanvasAppStorage.key == key
                    )
                )
            ).scalar_one_or_none()
            if old_size is None:
                count = (
                    await session.execute(
                        select(func.count())
                        .select_from(StoredOrgCanvasAppStorage)
                        .where(self._owned())
                    )
                ).scalar_one()
                if count >= MAX_STORAGE_KEYS:
                    raise OrgCanvasAppStorageFullError(
                        f'The app already stores {MAX_STORAGE_KEYS} keys here. '
                        'Delete one before adding another.'
                    )
            growth = size - (old_size or 0)
            if growth > 0:
                if (
                    await self._stored_bytes(session, self._owned()) + growth
                    > MAX_STORAGE_BYTES
                ):
                    raise OrgCanvasAppStorageFullError(
                        f'The app would store more than '
                        f'{MAX_STORAGE_BYTES // (1024 * 1024)} MiB here. '
                        'Delete or shrink some values first.'
                    )
                if (
                    await self._stored_bytes(session, self._of_app()) + growth
                    > MAX_APP_STORAGE_BYTES
                ):
                    raise OrgCanvasAppStorageFullError(
                        f'The app would store more than '
                        f'{MAX_APP_STORAGE_BYTES // (1024 * 1024)} MiB in this '
                        'organization. Delete or shrink some values first.'
                    )
            if old_size is None:
                await session.execute(
                    insert(StoredOrgCanvasAppStorage).values(
                        org_id=self.org_id,
                        name=self.name,
                        user_id=self.user_id,
                        key=key,
                        value=value,
                        size=size,
                        source=app.source,
                        repo_path=app.repo_path,
                    )
                )
            else:
                await session.execute(
                    update(StoredOrgCanvasAppStorage)
                    .where(self._owned(), StoredOrgCanvasAppStorage.key == key)
                    .values(value=value, size=size)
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
