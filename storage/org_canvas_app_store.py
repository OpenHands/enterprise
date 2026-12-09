"""Store for the Agent Canvas Apps approved for an organization (OHE-3773).

Every member can list the organization's apps and switch each one on or off
for themselves. Callers authorize who may add or remove an app.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from openhands.app_server.app_conversation.skill_loader import (
    _split_git_url_source,
)
from storage.database import a_session_maker
from storage.org_canvas_app import (
    StoredOrgCanvasApp,
    StoredOrgCanvasAppStorage,
    StoredOrgMemberCanvasApp,
)

_SOURCE_PREFIX_HOSTS: Final = {
    'github:': 'github.com',
    'gitlab:': 'gitlab.com',
    'bitbucket:': 'bitbucket.org',
}


def canonical_source(source: str) -> str | None:
    """``<host>/<owner>/<repo>`` in lower case, or None for a source with no host.

    ``github:acme/x``, ``https://github.com/acme/x.git`` and
    ``git@github.com:acme/x.git`` all give ``github.com/acme/x``.
    """
    s = source.strip()
    prefix = next((p for p in _SOURCE_PREFIX_HOSTS if s.startswith(p)), None)
    split = (
        (_SOURCE_PREFIX_HOSTS[prefix], s[len(prefix) :])
        if prefix
        else _split_git_url_source(s)
    )
    if split is None:
        return None
    host, path = split
    path = path.strip('/').removesuffix('.git')
    return f'{host}/{path}'.lower() if path else None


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

        What an earlier app of that name stored stays only when it came from
        the same repository and path, however the source spells the
        repository: that is the same app, updated.
        """
        app.bundle = bundle
        app.bundle_sha256 = hashlib.sha256(bundle).hexdigest()
        async with a_session_maker() as session:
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
                        StoredOrgCanvasAppStorage.source
                        != (canonical_source(app.source) or app.source),
                        StoredOrgCanvasAppStorage.repo_path.is_distinct_from(
                            app.repo_path
                        ),
                    ),
                )
            )
            await session.commit()

    async def delete(self, name: str) -> bool:
        """Remove the app, and with it every member's enablement of it.

        Returns whether the organization had an app of that name.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                delete(StoredOrgCanvasApp).where(
                    StoredOrgCanvasApp.org_id == self.org_id,
                    StoredOrgCanvasApp.name == name,
                )
            )
            await session.commit()
        return result.rowcount > 0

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
                    select(
                        StoredOrgCanvasApp.bundle_sha256, StoredOrgCanvasApp.bundle
                    ).where(
                        StoredOrgCanvasApp.org_id == self.org_id,
                        StoredOrgCanvasApp.name == name,
                    )
                )
            ).one_or_none()
            return None if row is None else (row.bundle_sha256, row.bundle)
