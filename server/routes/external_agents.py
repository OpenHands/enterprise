"""Organization > External Agents: which agents may connect to an org, and who has.

The endpoint itself is ``/external-mcp`` (``server.auth.external_mcp``). A Super
Admin turns the feature on for the instance (the ``ENABLE_EXTERNAL_MCP`` flag).
Each Org Admin then opts the org in and picks the agents it allows. Both
settings are enforced when an agent connects and on every token use
(``server.auth.external_mcp_oauth.feature_enabled``), so turning either off ends
access at once. This router also revokes the grants of an agent that is no
longer allowed, so turning it on again does not bring old connections back.

Grants are listed and revoked from ``external_mcp_grant``. Revoking writes the
Redis revocation first: a failure then leaves a grant that is dead but listed,
never one that is listed as revoked and still works.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from openhands.app_server.user_auth import get_user_id, reject_service_account
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import (
    Permission,
    get_user_org_role,
    get_user_super_role,
    has_permission,
    require_permission,
)
from server.auth.external_mcp import mcp_url
from server.auth.external_mcp_oauth import (
    FEATURE_FLAG,
    PRESET_CLIENTS,
    revoke_grants_in_redis,
)
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.routes.admin_pagination import MAX_PAGE_SIZE
from server.services.audit_service import (
    CATEGORY_EXTERNAL_AGENT,
    CATEGORY_ORGANIZATION,
    EXTERNAL_AGENT_GRANT_REVOKED,
    EXTERNAL_AGENT_GRANTS_REVOKED_ALL,
    ORG_UPDATED,
    TARGET_EXTERNAL_AGENT_GRANT,
    TARGET_ORG,
    field_changes,
    record_audit_event,
)
from server.services.feature_flag_service import feature_flag_service
from storage import external_mcp_grant_store as store
from storage.database import a_session_maker
from storage.org import Org
from storage.redis import get_redis_client_async

_ALL_CLIENTS = list(PRESET_CLIENTS)


async def validate_external_agents_enabled(
    org_id: UUID, user_id: str | None = Depends(get_user_id)
) -> None:
    """The page, and its API, exist while the Super Admin switch is on."""
    if not user_id or not await feature_flag_service.resolve(
        FEATURE_FLAG, user_id=user_id, org_id=str(org_id)
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            'External agents are turned off on this instance.',
        )


external_agents_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org External Agents'],
    dependencies=[
        REJECT_X_ORG_ID_PATH_MISMATCH,
        Depends(validate_external_agents_enabled),
    ],
)


class ExternalAgentsPolicyUpdate(BaseModel):
    enabled: bool
    clients: list[str] = Field(max_length=len(PRESET_CLIENTS))


class ExternalAgentsState(BaseModel):
    enabled: bool
    clients: list[str]
    mcp_url: str | None


class ExternalAgentGrantItem(BaseModel):
    id: str
    user_email: str | None
    client_id: str
    created_at: datetime
    last_used_at: datetime


class ExternalAgentGrantPage(BaseModel):
    items: list[ExternalAgentGrantItem]
    total: int


def _is_personal_workspace(org_id: UUID, user_id: str) -> bool:
    """Every user owns their personal workspace, which shares their id."""
    return org_id == UUID(user_id)


def _state(policy: store.ExternalAgentsPolicy) -> ExternalAgentsState:
    return ExternalAgentsState(
        enabled=policy.enabled,
        clients=_ALL_CLIENTS if policy.clients is None else policy.clients,
        mcp_url=mcp_url(),
    )


def _policy_values(policy: store.ExternalAgentsPolicy) -> dict[str, Any]:
    """An org's saved policy under the names of its two org columns."""
    return {
        'external_agents_enabled': policy.enabled,
        'external_agents_clients': (
            None if policy.clients is None else sorted(policy.clients)
        ),
    }


async def _may_edit(user_id: str, org_id: UUID) -> bool:
    role = await get_user_org_role(user_id, org_id)
    if role and has_permission(role, Permission.EDIT_ORG_SETTINGS):
        return True
    super_role = await get_user_super_role(user_id)
    return bool(
        super_role
        and has_permission(super_role, Permission.EDIT_ORG_SETTINGS, is_super=True)
    )


async def _revoke(
    org_id: UUID,
    *,
    grant_id: str | None = None,
    user_id: UUID | None = None,
    clients: list[str] | None = None,
) -> list[str]:
    async with a_session_maker() as session:
        revoked = await store.revoke_grants(
            session, org_id, grant_id=grant_id, user_id=user_id, clients=clients
        )
        await revoke_grants_in_redis(get_redis_client_async(), revoked)
        await session.commit()
    return revoked


def _page(rows: list[store.GrantRow], total: int) -> ExternalAgentGrantPage:
    return ExternalAgentGrantPage(
        items=[
            ExternalAgentGrantItem(
                id=row.grant_id,
                user_email=row.user_email,
                client_id=row.client_id,
                created_at=row.created_at,
                last_used_at=row.last_used_at,
            )
            for row in rows
        ],
        total=total,
    )


PageQuery = Annotated[int, Query(ge=1)]
LimitQuery = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
EmailQuery = Annotated[str | None, Query(min_length=1, max_length=255)]
ClientQuery = Annotated[str | None, Query(max_length=255)]


@external_agents_router.get('/{org_id}/external-agents')
async def get_external_agents(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> ExternalAgentsState:
    """What the org allows. A personal workspace has no admin to ask: everything is on."""
    if _is_personal_workspace(org_id, user_id):
        return _state(store.ExternalAgentsPolicy(enabled=True, clients=None))
    async with a_session_maker() as session:
        policy = await store.get_policy(session, org_id)
    return _state(policy)


@external_agents_router.put('/{org_id}/external-agents')
async def update_external_agents(
    request: Request,
    org_id: UUID,
    body: ExternalAgentsPolicyUpdate,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ExternalAgentsState:
    """Save the org setting; agents it stops allowing lose their grants.

    422 for an agent that is not offered or is listed twice. A personal
    workspace has no setting to save.
    """
    if _is_personal_workspace(org_id, user_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            'External agents can only be set for a team organization.',
        )
    if len(set(body.clients)) != len(body.clients) or not set(body.clients) <= set(
        PRESET_CLIENTS
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Unknown or repeated agent.'
        )
    clients = [client for client in PRESET_CLIENTS if client in body.clients]
    async with a_session_maker() as session:
        previous = await store.get_policy(session, org_id)
        await store.save_policy(session, org_id, enabled=body.enabled, clients=clients)
        org_name = await session.scalar(select(Org.name).where(Org.id == org_id))
        await session.commit()
    saved = store.ExternalAgentsPolicy(enabled=body.enabled, clients=clients)
    allowed_before = set(_ALL_CLIENTS if previous.clients is None else previous.clients)
    dropped = (
        _ALL_CLIENTS
        if not body.enabled
        else [client for client in allowed_before if client not in clients]
    )
    if dropped:
        await _revoke(org_id, clients=dropped)
    changes = field_changes(TARGET_ORG, _policy_values(previous), _policy_values(saved))
    if changes:
        await record_audit_event(
            request,
            user_id=user_id,
            org_id=org_id,
            action=ORG_UPDATED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_ORG,
            target_id=str(org_id),
            target_name=org_name,
            changes=changes,
        )
    logger.info(
        'external_agents:updated',
        extra={
            'caller_user_id': user_id,
            'org_id': str(org_id),
            'enabled': body.enabled,
            'clients': clients,
        },
    )
    return _state(saved)


@external_agents_router.get('/{org_id}/external-agents/grants')
async def list_org_grants(
    org_id: UUID,
    page: PageQuery = 1,
    limit: LimitQuery = 20,
    email: EmailQuery = None,
    client: ClientQuery = None,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ExternalAgentGrantPage:
    """Every active grant of the org, newest first. Org Admins only."""
    async with a_session_maker() as session:
        rows, total = await store.list_grants(
            session,
            org_id,
            email=email,
            client=client,
            offset=(page - 1) * limit,
            limit=limit,
        )
    return _page(rows, total)


@external_agents_router.get('/{org_id}/external-agents/grants/mine')
async def list_my_grants(
    org_id: UUID,
    page: PageQuery = 1,
    limit: LimitQuery = 20,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> ExternalAgentGrantPage:
    """The caller's own active grants in the org."""
    async with a_session_maker() as session:
        rows, total = await store.list_grants(
            session,
            org_id,
            user_id=UUID(user_id),
            offset=(page - 1) * limit,
            limit=limit,
        )
    return _page(rows, total)


@external_agents_router.delete(
    '/{org_id}/external-agents/grants/{grant_id}',
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(reject_service_account)],
)
async def revoke_grant(
    request: Request,
    org_id: UUID,
    grant_id: str,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> None:
    """Revoke one grant: a member's own, or any in the org for an Org Admin."""
    async with a_session_maker() as session:
        grant = await store.get_grant(session, org_id, grant_id)
    if grant is None or grant.revoked_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Connection not found.')
    if str(grant.user_id) != user_id and not await _may_edit(user_id, org_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only an organization admin can revoke another member's connection.",
        )
    revoked = await _revoke(org_id, grant_id=grant_id)
    if not revoked:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Connection not found.')
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=EXTERNAL_AGENT_GRANT_REVOKED,
        category=CATEGORY_EXTERNAL_AGENT,
        target_type=TARGET_EXTERNAL_AGENT_GRANT,
        target_id=grant_id,
        target_name=grant.client_id,
        metadata={'grant_user_id': str(grant.user_id)},
    )


@external_agents_router.delete(
    '/{org_id}/external-agents/grants', status_code=status.HTTP_204_NO_CONTENT
)
async def revoke_all_grants(
    request: Request,
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> None:
    """Revoke every active grant of the org. Org Admins only."""
    revoked = await _revoke(org_id)
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=EXTERNAL_AGENT_GRANTS_REVOKED_ALL,
        category=CATEGORY_EXTERNAL_AGENT,
        target_type=TARGET_EXTERNAL_AGENT_GRANT,
        target_id=None,
        target_name=None,
        metadata={'revoked_count': len(revoked)},
    )
