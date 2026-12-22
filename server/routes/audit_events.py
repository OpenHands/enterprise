"""Read APIs for the audit log, and the retention setting.

An organization's Admins and Owners read its events. A Super Admin reads the
events of the whole instance: those of every organization and those with none.

Recording does not depend on ``ENABLE_AUDIT_LOG``: events are written whether
or not it is on (``server/services/audit_service.py``). The flag opens these
APIs and the Audit log pages.

An export is a list as one file, CSV or NDJSON, with the same filters. Each
export is itself recorded as an event.

An event names an organization secret by the name it had then. An
organization's list can follow one secret through its renames
(``secret_history``), and a summary says who created each secret and who
changed it last.

The retention is how many days events are kept before the retention job
deletes them (``server/maintenance_task_processor``). It applies whether or
not the flag is on.
"""

import csv
import io
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from openhands.app_server.user_auth import get_user_id
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.services.audit_service import (
    AUDIT_LOG_EXPORTED,
    AUDIT_LOG_RETENTION_UPDATED,
    CATEGORY_AUDIT_LOG,
    CATEGORY_INSTANCE,
    TARGET_AUDIT_LOG,
    TARGET_INSTANCE_SETTING,
    org_secret_history,
    org_secret_summaries,
    record_audit_event,
)
from server.services.feature_flag_service import feature_flag_service
from storage.audit_event import AuditEvent
from storage.audit_event_store import AuditEventFilter, AuditEventStore
from storage.instance_settings_store import InstanceSettingsStore

MAX_AUDIT_LOG_RETENTION_DAYS = 3650

# The most events one export holds, and how many it reads at a time.
EXPORT_MAX_EVENTS = 500_000
EXPORT_BATCH_SIZE = 1_000

_EXPORT_MEDIA_TYPES = {'csv': 'text/csv', 'ndjson': 'application/x-ndjson'}

ExportFormat = Annotated[
    Literal['csv', 'ndjson'], Query(alias='format', title='The format of the file')
]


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

admin_audit_events_router = APIRouter(
    prefix='/api/admin/audit-events',
    tags=['Admin'],
    dependencies=[Depends(validate_audit_log_enabled)],
)

audit_log_retention_router = APIRouter(
    prefix='/api/admin/audit-log-retention', tags=['Admin']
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


class OrgSecretAuditSummary(BaseModel):
    """Who created an organization secret and who changed it last."""

    name: str
    # None for a secret that is older than audit logging.
    created: AuditEventItem | None
    last_changed: AuditEventItem


class OrgSecretAuditSummaryList(BaseModel):
    """The organization secrets that the audit log shows to exist."""

    items: list[OrgSecretAuditSummary]


class InstanceAuditEventItem(AuditEventItem):
    # None for an instance-wide event.
    org_id: UUID | None
    # The name when the event happened: it stays after a rename or a delete.
    org_name: str | None


class InstanceAuditEventPage(BaseModel):
    """One page of the instance's audit events, newest first."""

    items: list[InstanceAuditEventItem]
    next_page_id: str | None = None


def _before_id(page_id: str | None) -> int | None:
    """The event id a page starts below, from the previous ``next_page_id``."""
    try:
        return int(page_id) if page_id else None
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail='Invalid page_id format'
        ) from exc


def _event_filter(
    occurred_at__gte: Annotated[
        AwareDatetime | None, Query(title='Only the events at or after this time')
    ] = None,
    occurred_at__lt: Annotated[
        AwareDatetime | None, Query(title='Only the events before this time')
    ] = None,
    category: Annotated[
        str | None, Query(title='Only the events in this category')
    ] = None,
    action: Annotated[
        str | None, Query(title='Only the events with this action')
    ] = None,
    outcome: Annotated[
        str | None, Query(title='Only the events with this outcome')
    ] = None,
    actor_email: Annotated[
        str | None,
        Query(title='Only the events whose actor has this email address'),
    ] = None,
    search: Annotated[
        str | None,
        Query(
            title='Only the events whose actor email or target name contains this text'
        ),
    ] = None,
    target_type: Annotated[
        str | None, Query(title='Only the events with this target type')
    ] = None,
    target_id: Annotated[
        str | None, Query(title='Only the events with this target ID')
    ] = None,
) -> AuditEventFilter:
    """The filters of both event lists. An event has to match all that are sent."""
    return AuditEventFilter(
        occurred_at__gte=occurred_at__gte,
        occurred_at__lt=occurred_at__lt,
        category=category,
        action=action,
        outcome=outcome,
        actor_email=actor_email,
        search=search,
        target_type=target_type,
        target_id=target_id,
    )


@audit_events_router.get('/{org_id}/audit-events', response_model=AuditEventPage)
async def list_audit_events(
    org_id: UUID,
    page_id: Annotated[
        str | None, Query(title='The next_page_id of the previous page')
    ] = None,
    limit: Annotated[
        int, Query(title='The max number of results in the page', gt=0, le=100)
    ] = 50,
    secret_history: Annotated[
        str | None,
        Query(
            title='Only the events of the organization secret that has this name '
            'now, under every name it has had'
        ),
    ] = None,
    filters: AuditEventFilter = Depends(_event_filter),
    user_id: str = Depends(require_permission(Permission.VIEW_AUDIT_LOG)),
) -> AuditEventPage:
    """List the organization's audit events, newest first. Admin/Owner only."""
    if secret_history:
        filters = replace(
            filters, target_history=await org_secret_history(org_id, secret_history)
        )
    # One extra row tells whether another page exists.
    rows = await AuditEventStore.list_for_org(
        org_id, _before_id(page_id), limit + 1, filters
    )
    page = rows[:limit]
    return AuditEventPage(
        items=[AuditEventItem.model_validate(row) for row in page],
        next_page_id=str(page[-1].id) if len(rows) > limit else None,
    )


@audit_events_router.get(
    '/{org_id}/audit-events/secrets', response_model=OrgSecretAuditSummaryList
)
async def list_org_secret_audit_summaries(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.VIEW_AUDIT_LOG)),
) -> OrgSecretAuditSummaryList:
    """List who created each of the organization's secrets and who changed it
    last, from the audit log. Admin/Owner only.

    A secret that is older than audit logging has no creation, and one with no
    event at all is not listed.
    """
    return OrgSecretAuditSummaryList(
        items=[
            OrgSecretAuditSummary(
                name=name,
                created=AuditEventItem.model_validate(created) if created else None,
                last_changed=AuditEventItem.model_validate(last_changed),
            )
            for name, created, last_changed in await org_secret_summaries(org_id)
        ]
    )


@admin_audit_events_router.get('', response_model=InstanceAuditEventPage)
async def list_instance_audit_events(
    page_id: Annotated[
        str | None, Query(title='The next_page_id of the previous page')
    ] = None,
    limit: Annotated[
        int, Query(title='The max number of results in the page', gt=0, le=100)
    ] = 50,
    org_id: Annotated[
        UUID | None, Query(title='Only the events of this organization')
    ] = None,
    instance_only: Annotated[
        bool, Query(title='Only the events with no organization')
    ] = False,
    actor_role: Annotated[
        str | None, Query(title='Only the events whose actor had this role')
    ] = None,
    filters: AuditEventFilter = Depends(_event_filter),
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> InstanceAuditEventPage:
    """List the audit events of every organization and of the instance, newest
    first. Requires ``MANAGE_SUPER_ADMINS``.

    ``VIEW_AUDIT_LOG`` is not the check here: on a route with no organization
    in its path, an Admin or Owner holds it through their own organization.
    """
    # One extra row tells whether another page exists.
    rows = await AuditEventStore.list_for_instance(
        _before_id(page_id),
        limit + 1,
        filters,
        org_id=org_id,
        instance_only=instance_only,
        actor_role=actor_role,
    )
    page = rows[:limit]
    return InstanceAuditEventPage(
        items=[InstanceAuditEventItem.model_validate(row) for row in page],
        next_page_id=str(page[-1].id) if len(rows) > limit else None,
    )


def _filters_set(filters: AuditEventFilter, **more: Any) -> dict[str, Any]:
    """The filters that narrow a list, as the event of an export records them."""
    return {
        name: value
        for name, value in jsonable_encoder({**asdict(filters), **more}).items()
        if value
    }


def _csv_cell(value: Any) -> Any:
    """``value`` as a spreadsheet shows it: ``changes`` and ``metadata`` as JSON.

    Text that starts like a formula gets a leading quote, so the spreadsheet
    shows it and does not run it. An event holds text from outside, such as
    the ``User-Agent`` of a sign-in that was refused.
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r')):
        return f"'{value}"
    return value


def _export_text(
    rows: Sequence[AuditEvent],
    item_model: type[AuditEventItem],
    file_format: str,
    header: bool,
) -> str:
    """``rows`` as the lines of an export. ``header`` starts a CSV file."""
    items = [item_model.model_validate(row) for row in rows]
    if file_format == 'ndjson':
        return ''.join(f'{item.model_dump_json()}\n' for item in items)
    output = io.StringIO()
    writer = csv.writer(output)
    if header:
        writer.writerow(list(item_model.model_fields))
    writer.writerows(
        [_csv_cell(value) for value in item.model_dump(mode='json').values()]
        for item in items
    )
    return output.getvalue()


async def _export(
    request: Request,
    *,
    user_id: str,
    org_id: UUID | None,
    file_format: str,
    filters: dict[str, Any],
    item_model: type[AuditEventItem],
    fetch: Callable[[int | None, int], Awaitable[Sequence[AuditEvent]]],
) -> StreamingResponse:
    """Record an export and return its file: the events ``fetch`` lists, newest
    first, up to ``EXPORT_MAX_EVENTS``.

    ``fetch`` takes the event id to list below and how many events to list.
    ``filters`` is what narrows the list, for the event of the export.
    """
    # Read before the export is recorded: every later batch is older than this
    # one, so the file never holds the event of its own export.
    first = await fetch(None, EXPORT_BATCH_SIZE)
    # Recorded before anything is sent: a download that is cut off still counts.
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=AUDIT_LOG_EXPORTED,
        category=CATEGORY_AUDIT_LOG,
        target_type=TARGET_AUDIT_LOG,
        target_id=None,
        target_name='Audit log',
        metadata={'format': file_format, 'filters': filters},
    )

    async def file() -> AsyncIterator[str]:
        batch, sent = first, 0
        while True:
            yield _export_text(batch, item_model, file_format, header=sent == 0)
            sent += len(batch)
            # A batch that is not full is the last one.
            if len(batch) < EXPORT_BATCH_SIZE or sent >= EXPORT_MAX_EVENTS:
                return
            batch = await fetch(
                batch[-1].id, min(EXPORT_BATCH_SIZE, EXPORT_MAX_EVENTS - sent)
            )

    filename = f'audit_log_export_{datetime.now(UTC):%Y%m%d_%H%M%S}.{file_format}'
    return StreamingResponse(
        file(),
        media_type=_EXPORT_MEDIA_TYPES[file_format],
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@audit_events_router.get(
    '/{org_id}/audit-events/export', response_class=StreamingResponse
)
async def export_audit_events(
    request: Request,
    org_id: UUID,
    file_format: ExportFormat,
    secret_history: Annotated[
        str | None,
        Query(
            title='Only the events of the organization secret that has this name '
            'now, under every name it has had'
        ),
    ] = None,
    filters: AuditEventFilter = Depends(_event_filter),
    user_id: str = Depends(require_permission(Permission.VIEW_AUDIT_LOG)),
) -> StreamingResponse:
    """Download the organization's audit events that match the filters, newest
    first, as CSV or NDJSON. Admin/Owner only.

    The file holds at most ``EXPORT_MAX_EVENTS`` events. The export is
    recorded in the organization's audit log.
    """
    # The event of the export names the secret, not the spans it was read from.
    recorded = _filters_set(filters, secret_history=secret_history)
    if secret_history:
        filters = replace(
            filters, target_history=await org_secret_history(org_id, secret_history)
        )
    return await _export(
        request,
        user_id=user_id,
        org_id=org_id,
        file_format=file_format,
        filters=recorded,
        item_model=AuditEventItem,
        fetch=lambda before_id, limit: AuditEventStore.list_for_org(
            org_id, before_id, limit, filters
        ),
    )


@admin_audit_events_router.get('/export', response_class=StreamingResponse)
async def export_instance_audit_events(
    request: Request,
    file_format: ExportFormat,
    org_id: Annotated[
        UUID | None, Query(title='Only the events of this organization')
    ] = None,
    instance_only: Annotated[
        bool, Query(title='Only the events with no organization')
    ] = False,
    actor_role: Annotated[
        str | None, Query(title='Only the events whose actor had this role')
    ] = None,
    filters: AuditEventFilter = Depends(_event_filter),
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> StreamingResponse:
    """Download the audit events of every organization and of the instance
    that match the filters, newest first, as CSV or NDJSON. Requires
    ``MANAGE_SUPER_ADMINS``, like the list.

    The file holds at most ``EXPORT_MAX_EVENTS`` events. The export is
    recorded as an instance-wide event, whichever organization it is
    narrowed to.
    """
    return await _export(
        request,
        user_id=user_id,
        org_id=None,
        file_format=file_format,
        filters=_filters_set(
            filters, org_id=org_id, instance_only=instance_only, actor_role=actor_role
        ),
        item_model=InstanceAuditEventItem,
        fetch=lambda before_id, limit: AuditEventStore.list_for_instance(
            before_id,
            limit,
            filters,
            org_id=org_id,
            instance_only=instance_only,
            actor_role=actor_role,
        ),
    )


class AuditLogRetention(BaseModel):
    """How many days audit events are kept before the retention job deletes them."""

    retention_days: int = Field(ge=1, le=MAX_AUDIT_LOG_RETENTION_DAYS)


@audit_log_retention_router.get('')
async def get_audit_log_retention(
    user_id: str | None = Depends(get_user_id),
) -> AuditLogRetention:
    """Return the retention. Any signed-in user can read it."""
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not authenticated',
        )
    return AuditLogRetention(
        retention_days=await InstanceSettingsStore.get_audit_log_retention_days()
    )


@audit_log_retention_router.put('')
async def update_audit_log_retention(
    request: Request,
    body: AuditLogRetention,
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AuditLogRetention:
    """Set the retention. Requires ``MANAGE_SUPER_ADMINS``."""
    old_days = await InstanceSettingsStore.replace_audit_log_retention_days(
        body.retention_days
    )
    if body.retention_days != old_days:
        # Instance-wide: the setting belongs to no organization.
        await record_audit_event(
            request,
            user_id=user_id,
            org_id=None,
            action=AUDIT_LOG_RETENTION_UPDATED,
            category=CATEGORY_INSTANCE,
            target_type=TARGET_INSTANCE_SETTING,
            target_id='audit_log_retention_days',
            target_name='Audit log retention',
            changes=[
                {
                    'field': 'audit_log_retention_days',
                    'old': old_days,
                    'new': body.retention_days,
                }
            ],
        )
    return body
