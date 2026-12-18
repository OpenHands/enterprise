"""Read and write an organization's tracing backend (``org.observability_config``).

Writes serialize on a ``SELECT ... FOR UPDATE`` of the org row, the lock the
other org-scoped settings stores take, so a write that keeps a stored
credential reads the one it keeps under the same lock.
"""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.org import Org
from storage.org_observability import (
    OrgObservabilityConfig,
    dump_org_observability,
    load_org_observability,
    parse_org_observability,
)


class OrgObservabilityOrgMissingError(Exception):
    """Raised when the organization row does not exist."""


async def _read(session: AsyncSession, org_id: UUID) -> OrgObservabilityConfig | None:
    raw = await session.scalar(select(Org.observability_config).where(Org.id == org_id))
    return parse_org_observability(raw)


async def get_org_observability(
    org_id: UUID, session: AsyncSession | None = None
) -> OrgObservabilityConfig | None:
    """The org's backend with credentials in plaintext (runtime use only)."""
    if session is not None:
        return await _read(session, org_id)
    async with a_session_maker() as owned_session:
        return await _read(owned_session, org_id)


async def update_org_observability(
    org_id: UUID,
    resolve: Callable[[OrgObservabilityConfig | None], OrgObservabilityConfig | None],
) -> tuple[OrgObservabilityConfig | None, OrgObservabilityConfig | None]:
    """Replace the org's backend with ``resolve(current)``; ``None`` clears it.

    Returns ``(previous, current)``. ``resolve`` runs under the org row lock and
    may raise to abort the write.
    """
    async with a_session_maker() as session:
        org = await session.scalar(
            select(Org).where(Org.id == org_id).with_for_update()
        )
        if org is None:
            raise OrgObservabilityOrgMissingError(f'Organization {org_id} not found')
        previous = load_org_observability(org)
        current = resolve(previous)
        org.observability_config = dump_org_observability(current)
        await session.commit()
    return previous, current
