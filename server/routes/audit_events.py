"""Read API for an organization's audit log.

Recording does not depend on ``ENABLE_AUDIT_LOG``: events are written whether
or not it is on (``server/services/audit_service.py``). The flag opens this
API and the Audit log settings page.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.services.feature_flag_service import feature_flag_service
from storage.audit_event_store import AuditEventStore


async def validate_audit_log_enabled() -> None:
    """Reject every route unless a Super Admin has turned the audit log on."""
    if not await feature_flag_service.resolve('ENABLE_AUDIT_LOG'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='The audit log is turned off on this instance.',
        )


audit_events_router = APIRouter(
    prefix='/api/organizations',
    tags=['Audit Log'],
    dependencies=[
        REJECT_X_ORG_ID_PATH_MISMATCH,
        Depends(validate_audit_log_enabled),
    ],
)


class AuditEventItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_id: UUID
    occurred_at: datetime
    action: str
    category: str
    outcome: str
    actor_type: str
    actor_user_id: UUID | None
    actor_email: str | None
    actor_role: str | None
    auth_method: str | None
    target_type: str | None
    target_id: str | None
    target_name: str | None
    changes: list[dict[str, Any]]
    metadata: dict[str, Any] = Field(validation_alias='event_metadata')
    ip: str | None
    user_agent: str | None
    request_id: str | None
    source: str


class AuditEventPage(BaseModel):
    """One page of an organization's audit events, newest first."""

    items: list[AuditEventItem]
    next_page_id: str | None = None


@audit_events_router.get('/{org_id}/audit-events', response_model=AuditEventPage)
async def list_audit_events(
    org_id: UUID,
    page_id: Annotated[
        str | None, Query(title='The next_page_id of the previous page')
    ] = None,
    limit: Annotated[
        int, Query(title='The max number of results in the page', gt=0, le=100)
    ] = 50,
    user_id: str = Depends(require_permission(Permission.VIEW_AUDIT_LOG)),
) -> AuditEventPage:
    """List the organization's audit events, newest first. Admin/Owner only."""
    try:
        before_id = int(page_id) if page_id else None
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail='Invalid page_id format'
        ) from exc
    # One extra row tells whether another page exists.
    rows = await AuditEventStore.list_for_org(org_id, before_id, limit + 1)
    page = rows[:limit]
    return AuditEventPage(
        items=[AuditEventItem.model_validate(row) for row in page],
        next_page_id=str(page[-1].id) if len(rows) > limit else None,
    )
