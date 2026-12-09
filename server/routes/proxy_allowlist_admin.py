"""Super-admin CRUD for the proxy allowlist (OHE-4336).

Where the app server proxies a request to a user-supplied URL, it connects only
when the URL matches an enabled row here for that feature's purpose (see
``server.services.proxy_allowlist``). The ``mcp`` purpose covers the MCP
connection test, OAuth install flow and call-tool route; MCP servers outside the
list are still saved and used from sandboxes.

Every endpoint requires ``Permission.MANAGE_PROXY_ALLOWLIST``, granted only to the
``superadmin`` super role. Each change is recorded in the audit log, under the
organization the super admin is acting in (the request's effective org), so it
shows up in that organization's audit events.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, Field

from openhands.app_server.user_auth import get_user_auth
from server.auth.authorization import Permission, require_permission
from server.auth.saas_user_auth import SaasUserAuth
from server.logger import logger
from server.routes.admin_pagination import (
    DEFAULT_PAGE_SIZE,
    LimitQuery,
    PageIdQuery,
    PageMeta,
    SearchQuery,
    page_meta,
    parse_page_offset,
)
from server.services.audit_service import (
    CATEGORY_PROXY,
    PROXY_ALLOWLIST_CREATED,
    PROXY_ALLOWLIST_DELETED,
    PROXY_ALLOWLIST_UPDATED,
    TARGET_PROXY_ALLOWLIST_ENTRY,
    record_audit_event,
)
from server.services.proxy_allowlist import (
    DEFAULT_PORTS,
    KNOWN_PURPOSES,
    InvalidProxyUrlError,
    invalidate_allowlist_cache,
    normalize_host_pattern,
    normalize_path_prefix,
    normalize_purpose,
    normalize_scheme,
)
from storage.proxy_allowlist import ProxyAllowlistEntry
from storage.proxy_allowlist_store import (
    AllowlistEntryExistsError,
    ProxyAllowlistStore,
)

proxy_allowlist_admin_router = APIRouter(
    prefix='/api/admin/proxy-allowlist', tags=['Admin']
)

_AUDITED_FIELDS = (
    'purpose',
    'scheme',
    'host_pattern',
    'port',
    'path_prefix',
    'enabled',
)


class AllowlistEntryResponse(BaseModel):
    id: int
    purpose: str
    scheme: str
    host_pattern: str
    port: int
    path_prefix: str
    description: str | None
    enabled: bool
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime


class AllowlistEntryListResponse(PageMeta):
    items: list[AllowlistEntryResponse]


class AllowlistEntryRequest(BaseModel):
    """The editable fields of a row. ``PUT`` replaces all of them."""

    purpose: str = Field(
        description=(
            'The proxying feature the row applies to; one of '
            f'{", ".join(KNOWN_PURPOSES)}. A host approved for one purpose is '
            'not approved for another.'
        ),
    )
    scheme: str = Field(default='https', description='`http` or `https`.')
    host_pattern: str = Field(
        description=(
            'An exact host, or `*.suffix` for exactly one label under a domain '
            'the vendor fully controls (`*.mcp.example.com`). Never a shared '
            'platform such as `*.github.io`.'
        ),
    )
    port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description='Defaults to 443 for https and 80 for http.',
    )
    path_prefix: str = Field(
        default='/',
        description='The URL path must equal this or continue it at a `/`.',
    )
    description: str | None = Field(default=None, max_length=500)
    enabled: bool = True


def _to_response(entry: ProxyAllowlistEntry) -> AllowlistEntryResponse:
    return AllowlistEntryResponse.model_validate(entry, from_attributes=True)


def _normalized_values(body: AllowlistEntryRequest) -> dict[str, Any]:
    try:
        scheme = normalize_scheme(body.scheme)
        return {
            'purpose': normalize_purpose(body.purpose),
            'scheme': scheme,
            'host_pattern': normalize_host_pattern(body.host_pattern),
            'port': body.port or DEFAULT_PORTS[scheme],
            'path_prefix': normalize_path_prefix(body.path_prefix),
            'description': (body.description or '').strip() or None,
            'enabled': body.enabled,
        }
    except InvalidProxyUrlError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _already_exists() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail='An entry with this scheme, host, port and path already exists.',
    )


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail='Allowlist entry not found.'
    )


def _changes(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {'field': field, 'old': old.get(field), 'new': new.get(field)}
        for field in _AUDITED_FIELDS
        if old.get(field) != new.get(field)
    ]


async def _acting_org_id(request: Request) -> UUID | None:
    """The org the super admin is acting in, or ``None`` when there is none.

    Runs after the change is made, so it must not fail the request.
    """
    try:
        user_auth = await get_user_auth(request)
        if isinstance(user_auth, SaasUserAuth):
            return await user_auth.get_effective_org_id()
    except Exception:
        logger.exception('proxy_allowlist_audit_org_unresolved')
    return None


async def _audit(
    request: Request,
    user_id: str,
    action: str,
    entry: ProxyAllowlistEntry,
    changes: list[dict[str, Any]],
) -> None:
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=await _acting_org_id(request),
        action=action,
        category=CATEGORY_PROXY,
        target_type=TARGET_PROXY_ALLOWLIST_ENTRY,
        target_id=str(entry.id),
        target_name=f'{entry.scheme}://{entry.host_pattern}:{entry.port}{entry.path_prefix}',
        changes=changes,
    )


@proxy_allowlist_admin_router.get('', response_model=AllowlistEntryListResponse)
async def list_allowlist_entries(
    page_id: PageIdQuery = None,
    limit: LimitQuery = DEFAULT_PAGE_SIZE,
    q: SearchQuery = None,
    purpose: Annotated[
        str | None, Query(description='Only rows for this purpose.')
    ] = None,
    _: str = Depends(require_permission(Permission.MANAGE_PROXY_ALLOWLIST)),
) -> AllowlistEntryListResponse:
    offset = parse_page_offset(page_id)
    entries, total = await ProxyAllowlistStore.list_page(offset, limit, q, purpose)
    return AllowlistEntryListResponse(
        items=[_to_response(entry) for entry in entries],
        **page_meta(total, offset, limit),
    )


@proxy_allowlist_admin_router.post(
    '', response_model=AllowlistEntryResponse, status_code=status.HTTP_201_CREATED
)
async def create_allowlist_entry(
    request: Request,
    body: AllowlistEntryRequest,
    user_id: Annotated[
        str, Depends(require_permission(Permission.MANAGE_PROXY_ALLOWLIST))
    ],
) -> AllowlistEntryResponse:
    values = _normalized_values(body)
    try:
        entry = await ProxyAllowlistStore.create(values, created_by=user_id)
    except AllowlistEntryExistsError as exc:
        raise _already_exists() from exc
    invalidate_allowlist_cache()
    await _audit(request, user_id, PROXY_ALLOWLIST_CREATED, entry, _changes({}, values))
    return _to_response(entry)


@proxy_allowlist_admin_router.put('/{entry_id}', response_model=AllowlistEntryResponse)
async def update_allowlist_entry(
    request: Request,
    entry_id: int,
    body: AllowlistEntryRequest,
    user_id: Annotated[
        str, Depends(require_permission(Permission.MANAGE_PROXY_ALLOWLIST))
    ],
) -> AllowlistEntryResponse:
    values = _normalized_values(body)
    existing = await ProxyAllowlistStore.get(entry_id)
    if existing is None:
        raise _not_found()
    old = {field: getattr(existing, field) for field in _AUDITED_FIELDS}
    try:
        entry = await ProxyAllowlistStore.update(entry_id, values, updated_by=user_id)
    except AllowlistEntryExistsError as exc:
        raise _already_exists() from exc
    if entry is None:
        raise _not_found()
    invalidate_allowlist_cache()
    changes = _changes(old, values)
    if changes:
        await _audit(request, user_id, PROXY_ALLOWLIST_UPDATED, entry, changes)
    return _to_response(entry)


@proxy_allowlist_admin_router.delete(
    '/{entry_id}', status_code=status.HTTP_204_NO_CONTENT
)
async def delete_allowlist_entry(
    request: Request,
    entry_id: int,
    user_id: Annotated[
        str, Depends(require_permission(Permission.MANAGE_PROXY_ALLOWLIST))
    ],
) -> Response:
    entry = await ProxyAllowlistStore.delete(entry_id)
    if entry is None:
        raise _not_found()
    invalidate_allowlist_cache()
    await _audit(
        request,
        user_id,
        PROXY_ALLOWLIST_DELETED,
        entry,
        _changes({field: getattr(entry, field) for field in _AUDITED_FIELDS}, {}),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
