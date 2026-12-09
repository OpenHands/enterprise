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

from storage.database import a_session_maker
from storage.org_canvas_app import (
    StoredCanvasAppBundle,
    StoredOrgCanvasApp,
    StoredOrgCanvasAppStorage,
    StoredOrgMemberCanvasApp,
)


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

    async def create(self, app: StoredOrgCanvasApp, bundle: bytes) -> None:
        """Add the app with ``bundle`` as its entrypoint.

        The entrypoint is stored once for every organization that approves the
        same bytes. What an earlier app of that name stored stays only when it
        came from the same source and path: that is the same app, updated.
        """
        async with a_session_maker() as session:
            app.bundle_sha256 = await _store_bundle(session, bundle)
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

        Its entrypoint goes too, unless another organization's app uses it.
        Returns whether the organization had an app of that name.
        """
        async with a_session_maker() as session:
            # Lock the stored entrypoint first. While it is held no app can
            # start or finish referencing it, so the check below sees every
            # app that does.
            sha256 = (
                await session.execute(
                    select(StoredCanvasAppBundle.sha256)
                    .join(
                        StoredOrgCanvasApp,
                        StoredOrgCanvasApp.bundle_sha256
                        == StoredCanvasAppBundle.sha256,
                    )
                    .where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                    .with_for_update(of=StoredCanvasAppBundle)
                )
            ).scalar_one_or_none()
            if sha256 is None:
                return False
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
            await session.commit()
        return True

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
        async with a_session_maker() as session:
            return (
                await session.execute(
                    select(StoredOrgCanvasApp.bundle_sha256).where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                )
            ).scalar_one_or_none()

    async def get_bundle(self, name: str) -> tuple[str, bytes] | None:
        """The app's entrypoint and its SHA-256."""
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(StoredCanvasAppBundle.sha256, StoredCanvasAppBundle.content)
                    .join(
                        StoredOrgCanvasApp,
                        StoredOrgCanvasApp.bundle_sha256
                        == StoredCanvasAppBundle.sha256,
                    )
                    .where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                )
            ).one_or_none()
            return None if row is None else (row.sha256, row.content)


async def _store_bundle(session: AsyncSession, content: bytes) -> str:
    """Store ``content`` once under its SHA-256, which is returned.

    DO UPDATE rather than DO NOTHING: it locks the row until the transaction
    ends, so ``delete`` cannot remove it before the app references it. If
    ``delete`` removes it first, the insert is retried and stores it again.
    """
    sha256 = hashlib.sha256(content).hexdigest()
    await session.execute(
        pg_insert(StoredCanvasAppBundle)
        .values(sha256=sha256, content=content)
        .on_conflict_do_update(
            index_elements=[StoredCanvasAppBundle.sha256], set_={'sha256': sha256}
        )
    )
    return sha256
