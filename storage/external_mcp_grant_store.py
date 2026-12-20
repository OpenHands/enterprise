"""Reads and writes of external agent access. See storage.external_mcp_grant."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from storage.external_mcp_grant import ExternalMcpGrant
from storage.org import Org
from storage.user import User
from utils.sql import escape_ilike


@dataclass(frozen=True)
class ExternalAgentsPolicy:
    enabled: bool
    # None: every agent the instance offers.
    clients: list[str] | None


@dataclass(frozen=True)
class GrantRow:
    grant_id: str
    user_id: UUID
    user_email: str | None
    client_id: str
    created_at: datetime
    last_used_at: datetime


async def get_policy(session: AsyncSession, org_id: UUID) -> ExternalAgentsPolicy:
    row = (
        await session.execute(
            select(Org.external_agents_enabled, Org.external_agents_clients).where(
                Org.id == org_id
            )
        )
    ).first()
    if row is None:
        return ExternalAgentsPolicy(enabled=False, clients=None)
    return ExternalAgentsPolicy(enabled=row[0], clients=row[1])


async def save_policy(
    session: AsyncSession,
    org_id: UUID,
    *,
    enabled: bool,
    clients: list[str] | None,
) -> None:
    await session.execute(
        update(Org)
        .where(Org.id == org_id)
        .values(external_agents_enabled=enabled, external_agents_clients=clients)
    )


async def record_grant(
    session: AsyncSession,
    *,
    grant_id: str,
    user_id: UUID,
    org_id: UUID,
    client_id: str,
    expires_at: datetime,
) -> None:
    """Record a connection, or note that its tokens were refreshed."""
    now = datetime.now(UTC)
    stmt = insert(ExternalMcpGrant).values(
        grant_id=grant_id,
        user_id=user_id,
        org_id=org_id,
        client_id=client_id,
        created_at=now,
        last_used_at=now,
        expires_at=expires_at,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ExternalMcpGrant.grant_id],
            set_={'last_used_at': now, 'expires_at': expires_at},
            where=ExternalMcpGrant.revoked_at.is_(None),
        )
    )


def _active(now: datetime):
    return (ExternalMcpGrant.revoked_at.is_(None), ExternalMcpGrant.expires_at > now)


async def list_grants(
    session: AsyncSession,
    org_id: UUID,
    *,
    user_id: UUID | None = None,
    email: str | None = None,
    client: str | None = None,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[GrantRow], int]:
    """One page of an org's active grants, newest first, and the total."""
    now = datetime.now(UTC)
    conditions = [ExternalMcpGrant.org_id == org_id, *_active(now)]
    if user_id is not None:
        conditions.append(ExternalMcpGrant.user_id == user_id)
    if client is not None:
        conditions.append(ExternalMcpGrant.client_id == client)
    if email:
        conditions.append(User.email.ilike(f'%{escape_ilike(email)}%', escape='\\'))
    total = await session.scalar(
        select(func.count())
        .select_from(ExternalMcpGrant)
        .join(User, User.id == ExternalMcpGrant.user_id)
        .where(*conditions)
    )
    rows = (
        await session.execute(
            select(ExternalMcpGrant, User.email)
            .join(User, User.id == ExternalMcpGrant.user_id)
            .where(*conditions)
            .order_by(ExternalMcpGrant.created_at.desc(), ExternalMcpGrant.grant_id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return [
        GrantRow(
            grant_id=grant.grant_id,
            user_id=grant.user_id,
            user_email=user_email,
            client_id=grant.client_id,
            created_at=grant.created_at,
            last_used_at=grant.last_used_at,
        )
        for grant, user_email in rows
    ], total or 0


async def revoke_grants(
    session: AsyncSession,
    org_id: UUID,
    *,
    grant_id: str | None = None,
    user_id: UUID | None = None,
    clients: Collection[str] | None = None,
) -> list[str]:
    """Mark active grants revoked; returns their ids.

    With no filter every active grant of the org is revoked.
    """
    now = datetime.now(UTC)
    conditions = [ExternalMcpGrant.org_id == org_id, *_active(now)]
    if grant_id is not None:
        conditions.append(ExternalMcpGrant.grant_id == grant_id)
    if user_id is not None:
        conditions.append(ExternalMcpGrant.user_id == user_id)
    if clients is not None:
        conditions.append(ExternalMcpGrant.client_id.in_(clients))
    result = await session.execute(
        update(ExternalMcpGrant)
        .where(*conditions)
        .values(revoked_at=now)
        .returning(ExternalMcpGrant.grant_id)
    )
    return [row[0] for row in result]


async def get_grant(
    session: AsyncSession, org_id: UUID, grant_id: str
) -> ExternalMcpGrant | None:
    return await session.scalar(
        select(ExternalMcpGrant).where(
            ExternalMcpGrant.org_id == org_id,
            ExternalMcpGrant.grant_id == grant_id,
        )
    )
