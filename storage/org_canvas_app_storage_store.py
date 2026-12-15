"""Store for what Agent Canvas Apps save per member or per organization.

Callers validate keys and values and authorize the member.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Row,
    and_,
    delete,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.org_canvas_app import StoredOrgCanvasApp, StoredOrgCanvasAppStorage
from storage.org_canvas_app_store import (
    OrgCanvasAppNotFoundError,
    canonical_source,
)

# Per owner: one member, or the organization's shared keys.
MAX_STORAGE_KEYS: Final = 1000
MAX_STORAGE_BYTES: Final = 25 * 1024 * 1024
# Per app in one organization, all owners together.
MAX_APP_STORAGE_BYTES: Final = 250 * 1024 * 1024


class OrgCanvasAppStorageKeyNotFoundError(Exception):
    """Raised when the app has stored nothing under that key."""


class OrgCanvasAppStorageFullError(Exception):
    """Raised when a write would pass a storage limit; the message names it."""


@dataclass
class OrgCanvasAppStorageStore:
    """The keys of app ``name`` for ``user_id``, or the org's when ``None``."""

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

    async def _require_app(
        self, session: AsyncSession, *, hold: bool = False
    ) -> Row[tuple[str, str | None]]:
        """The app's source and path; ``OrgCanvasAppNotFoundError`` without one."""
        query = select(StoredOrgCanvasApp.source, StoredOrgCanvasApp.repo_path).where(
            StoredOrgCanvasApp.org_id == self.org_id,
            StoredOrgCanvasApp.name == self.name,
        )
        if hold:
            # FOR NO KEY UPDATE: blocks removing the app and other holds, not
            # reads or switching the app on.
            query = query.with_for_update(key_share=True)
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
        """Store ``value``. A write that does not grow the storage is never refused."""
        # The quotas count what the database stores: SQLAlchemy writes the JSON
        # column with the default json.dumps, which escapes non-ASCII.
        size = len(json.dumps(value))
        async with a_session_maker() as session:
            # Serialize writes of the app on its row, or two could each count
            # 999 keys and both insert.
            app = await self._require_app(session, hold=True)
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
                        source=canonical_source(app.source) or app.source,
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
