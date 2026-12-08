"""Store for the Agent Canvas Apps approved for an organization (OHE-3773).

Every member can list the organization's apps and switch each one on or off
for themselves. Callers authorize who may add or remove an app.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from storage.database import a_session_maker
from storage.org_canvas_app import (
    StoredCanvasAppBundle,
    StoredCanvasAppIcon,
    StoredOrgCanvasApp,
    StoredOrgCanvasAppStorage,
    StoredOrgMemberCanvasApp,
)

_StoredFile = type[StoredCanvasAppBundle] | type[StoredCanvasAppIcon]
# The ``org_canvas_app`` column that references a stored file.
_FileReference = InstrumentedAttribute[str] | InstrumentedAttribute[str | None]


class OrgCanvasAppAlreadyExistsError(Exception):
    """Raised when the organization already has an app of that name."""


class OrgCanvasAppNotFoundError(Exception):
    """Raised when the organization has no app of that name."""


@dataclass
class OrgCanvasAppStore:
    org_id: UUID

    async def list_for(self, user_id: UUID) -> list[tuple[StoredOrgCanvasApp, bool]]:
        """The organization's apps, each with whether ``user_id`` enabled it."""
        async with a_session_maker() as session:
            apps = (
                (
                    await session.execute(
                        select(StoredOrgCanvasApp)
                        .where(StoredOrgCanvasApp.org_id == self.org_id)
                        .order_by(StoredOrgCanvasApp.name)
                    )
                )
                .scalars()
                .all()
            )
            enabled = set(
                (
                    await session.execute(
                        select(StoredOrgMemberCanvasApp.name).where(
                            StoredOrgMemberCanvasApp.org_id == self.org_id,
                            StoredOrgMemberCanvasApp.user_id == user_id,
                        )
                    )
                ).scalars()
            )
            return [(app, app.name in enabled) for app in apps]

    async def create(
        self, app: StoredOrgCanvasApp, bundle: bytes, icon: bytes | None = None
    ) -> None:
        """Add the app with ``bundle`` as its entrypoint and ``icon`` as its icon.

        Each file is stored once for every organization that approves the
        same bytes. What an earlier app of that name stored stays only when it
        came from the same source and path: that is the same app, updated.
        """
        async with a_session_maker() as session:
            # Entrypoint first, then icon: ``delete`` locks them in this order.
            app.bundle_sha256 = await _store_file(
                session, StoredCanvasAppBundle, bundle
            )
            if icon is not None:
                app.icon_sha256 = await _store_file(session, StoredCanvasAppIcon, icon)
            session.add(app)
            try:
                await session.flush()
            except IntegrityError as exc:
                raise OrgCanvasAppAlreadyExistsError(app.name) from exc
            # No storage write of this name runs meanwhile: each needs the app
            # row, which other transactions see only once this one commits,
            # and removing the previous app waited for the writes holding it.
            await session.execute(
                delete(StoredOrgCanvasAppStorage).where(
                    StoredOrgCanvasAppStorage.org_id == self.org_id,
                    StoredOrgCanvasAppStorage.name == app.name,
                    or_(
                        StoredOrgCanvasAppStorage.source != app.source,
                        StoredOrgCanvasAppStorage.repo_path.is_distinct_from(
                            app.repo_path
                        ),
                    ),
                )
            )
            await session.commit()

    async def delete(self, name: str) -> bool:
        """Remove the app, and with it every member's enablement of it.

        Its entrypoint and icon go too, unless another organization's app
        uses them. Returns whether the organization had an app of that name.
        """
        async with a_session_maker() as session:
            # Lock the stored files first, in the order ``create`` takes its
            # locks in. While they are held no app can start or finish
            # referencing them, so the checks below see every app that does.
            sha256 = await self._lock_file(
                session, StoredCanvasAppBundle, StoredOrgCanvasApp.bundle_sha256, name
            )
            if sha256 is None:
                return False
            icon_sha256 = await self._lock_file(
                session, StoredCanvasAppIcon, StoredOrgCanvasApp.icon_sha256, name
            )
            result = await session.execute(
                delete(StoredOrgCanvasApp).where(
                    StoredOrgCanvasApp.org_id == self.org_id,
                    StoredOrgCanvasApp.name == name,
                    StoredOrgCanvasApp.bundle_sha256 == sha256,
                )
            )
            if result.rowcount == 0:
                return False
            await session.execute(
                delete(StoredCanvasAppBundle).where(
                    StoredCanvasAppBundle.sha256 == sha256,
                    ~exists().where(StoredOrgCanvasApp.bundle_sha256 == sha256),
                )
            )
            if icon_sha256 is not None:
                await session.execute(
                    delete(StoredCanvasAppIcon).where(
                        StoredCanvasAppIcon.sha256 == icon_sha256,
                        ~exists().where(StoredOrgCanvasApp.icon_sha256 == icon_sha256),
                    )
                )
            await session.commit()
        return True

    async def _lock_file(
        self,
        session: AsyncSession,
        model: _StoredFile,
        reference: _FileReference,
        name: str,
    ) -> str | None:
        """Lock the stored file the app references through ``reference``."""
        return (
            await session.execute(
                select(model.sha256)
                .join(StoredOrgCanvasApp, reference == model.sha256)
                .where(
                    StoredOrgCanvasApp.org_id == self.org_id,
                    StoredOrgCanvasApp.name == name,
                )
                .with_for_update(of=model)
            )
        ).scalar_one_or_none()

    async def set_enabled(self, user_id: UUID, name: str, enabled: bool) -> None:
        """Switch the app on or off for ``user_id`` only."""
        async with a_session_maker() as session:
            if enabled:
                try:
                    await session.execute(
                        pg_insert(StoredOrgMemberCanvasApp)
                        .values(org_id=self.org_id, user_id=user_id, name=name)
                        .on_conflict_do_nothing()
                    )
                except IntegrityError as exc:
                    # The foreign key to the app: no such app in this org.
                    raise OrgCanvasAppNotFoundError(name) from exc
            else:
                await session.execute(
                    delete(StoredOrgMemberCanvasApp).where(
                        StoredOrgMemberCanvasApp.org_id == self.org_id,
                        StoredOrgMemberCanvasApp.user_id == user_id,
                        StoredOrgMemberCanvasApp.name == name,
                    )
                )
            await session.commit()

    async def get_bundle_sha256(self, name: str) -> str | None:
        """The SHA-256 of the app's entrypoint, without loading the entrypoint."""
        return await self._get_sha256(StoredOrgCanvasApp.bundle_sha256, name)

    async def get_bundle(self, name: str) -> tuple[str, bytes] | None:
        """The app's entrypoint and its SHA-256."""
        return await self._get_file(
            StoredCanvasAppBundle, StoredOrgCanvasApp.bundle_sha256, name
        )

    async def get_icon_sha256(self, name: str) -> str | None:
        """The SHA-256 of the app's icon, without loading the icon."""
        return await self._get_sha256(StoredOrgCanvasApp.icon_sha256, name)

    async def get_icon(self, name: str) -> tuple[str, bytes] | None:
        """The app's icon and its SHA-256; None when it has no icon."""
        return await self._get_file(
            StoredCanvasAppIcon, StoredOrgCanvasApp.icon_sha256, name
        )

    async def _get_sha256(self, reference: _FileReference, name: str) -> str | None:
        async with a_session_maker() as session:
            return (
                await session.execute(
                    select(reference).where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                )
            ).scalar_one_or_none()

    async def _get_file(
        self, model: _StoredFile, reference: _FileReference, name: str
    ) -> tuple[str, bytes] | None:
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(model.sha256, model.content)
                    .join(StoredOrgCanvasApp, reference == model.sha256)
                    .where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                )
            ).one_or_none()
            return None if row is None else (row.sha256, row.content)


async def _store_file(session: AsyncSession, model: _StoredFile, content: bytes) -> str:
    """Store ``content`` once under its SHA-256, which is returned.

    DO UPDATE rather than DO NOTHING: it locks the row until the transaction
    ends, so ``delete`` cannot remove it before the app references it. If
    ``delete`` removes it first, the insert is retried and stores it again.
    """
    sha256 = hashlib.sha256(content).hexdigest()
    await session.execute(
        pg_insert(model)
        .values(sha256=sha256, content=content)
        .on_conflict_do_update(index_elements=[model.sha256], set_={'sha256': sha256})
    )
    return sha256
