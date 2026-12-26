"""API routes for an organization's own tracing backend (Laminar or OTLP).

When set, the org's sandboxes export their traces to it *instead of* the
deployment's backend (see ``openhands.app_server.sandbox.org_observability_env``).
It takes effect for sandboxes started after the change.

Only Admins/Owners (``MANAGE_ORG_SECRETS``) can read or change it: the
configuration carries credentials and says where the org's conversation
content is sent. Credentials are write-only. A ``PUT`` may leave one out to
keep the stored value, so the settings page never has to read one back.
"""

import os
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr

from openhands.app_server.utils.models import EditResponse
from server.auth.authorization import Permission, require_permission
from server.routes.org_secret_validation import OrgSecretValidationRoute
from server.services.audit_service import (
    CATEGORY_SECRET,
    ORG_OBSERVABILITY_CLEARED,
    ORG_OBSERVABILITY_UPDATED,
    TARGET_ORG_OBSERVABILITY,
    audit_attempt,
    field_changes,
    record_audit_event,
)
from storage.org_observability import (
    LaminarObservabilityBackend,
    OrgObservabilityConfig,
    OtlpObservabilityBackend,
)
from storage.org_observability_store import (
    OrgObservabilityOrgMissingError,
    get_org_observability,
    update_org_observability,
)

ALLOW_HTTP_ENV = 'OH_ORG_OBSERVABILITY_ALLOW_HTTP'
MAX_URL_LENGTH = 2048
MAX_HEADERS = 32
MAX_HEADER_VALUE_LENGTH = 8192
# RFC 9110 ``token``: what a header field name may contain.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')


def _http_allowed() -> bool:
    """Plain http is for in-cluster collectors, so a deployment opts in to it."""
    return os.environ.get(ALLOW_HTTP_ENV, '').lower() in ('true', '1')


def _validate_url(url: str) -> str:
    if len(url) > MAX_URL_LENGTH or _CONTROL_CHARS_RE.search(url) or ' ' in url:
        raise ValueError('Not a valid URL')
    parts = urlsplit(url)
    allowed = ('https', 'http') if _http_allowed() else ('https',)
    if parts.scheme not in allowed:
        raise ValueError(f'URL scheme must be one of: {", ".join(allowed)}')
    if not parts.hostname:
        raise ValueError('URL must include a host')
    return url


def _validate_secret(value: SecretStr | None) -> SecretStr | None:
    if value is None:
        return None
    raw = value.get_secret_value()
    if not raw.strip():
        raise ValueError('Value must not be empty')
    if len(raw) > MAX_HEADER_VALUE_LENGTH or _CONTROL_CHARS_RE.search(raw):
        raise ValueError('Value is too long or contains control characters')
    return value


def _validate_headers(
    headers: dict[str, SecretStr | None],
) -> dict[str, SecretStr | None]:
    if len(headers) > MAX_HEADERS:
        raise ValueError(f'At most {MAX_HEADERS} headers are allowed')
    lowered: set[str] = set()
    for name in headers:
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError('Header names must be valid HTTP header field names')
        if name.lower() in lowered:
            raise ValueError('Header names must be unique, ignoring case')
        lowered.add(name.lower())
    return headers


Url = Annotated[str, AfterValidator(_validate_url)]
Secret = Annotated[SecretStr, AfterValidator(_validate_secret)]


class LaminarObservabilityInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['laminar']
    # Omit to keep the stored key; required when switching to Laminar.
    project_api_key: Secret | None = None
    base_url: Url | None = None
    force_http: bool = False


class OtlpObservabilityInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['otlp']
    endpoint: Url
    protocol: Literal['grpc', 'http/protobuf'] = 'http/protobuf'
    # The headers to send, in full. A ``null`` value keeps that header's
    # stored value; a header left out is removed.
    headers: Annotated[dict[str, Secret | None], AfterValidator(_validate_headers)] = (
        Field(default_factory=dict)
    )


OrgObservabilityInput = Annotated[
    LaminarObservabilityInput | OtlpObservabilityInput,
    Field(discriminator='kind'),
]


class LaminarObservabilityView(BaseModel):
    base_url: str | None
    force_http: bool


class OtlpObservabilityView(BaseModel):
    endpoint: str
    protocol: Literal['grpc', 'http/protobuf']
    header_names: list[str]


class OrgObservabilityResponse(BaseModel):
    """The org's backend without its credentials. ``kind`` None: deployment default."""

    kind: Literal['laminar', 'otlp'] | None
    laminar: LaminarObservabilityView | None = None
    otlp: OtlpObservabilityView | None = None


def _view(config: OrgObservabilityConfig | None) -> OrgObservabilityResponse:
    if config is None:
        return OrgObservabilityResponse(kind=None)
    if isinstance(config, LaminarObservabilityBackend):
        return OrgObservabilityResponse(
            kind='laminar',
            laminar=LaminarObservabilityView(
                base_url=config.base_url, force_http=config.force_http
            ),
        )
    return OrgObservabilityResponse(
        kind='otlp',
        otlp=OtlpObservabilityView(
            endpoint=config.endpoint,
            protocol=config.protocol,
            header_names=sorted(config.headers),
        ),
    )


def _audit_fields(config: OrgObservabilityConfig | None) -> dict[str, object] | None:
    """Flat fields for ``field_changes``, which drops the credential values."""
    if config is None:
        return None
    if isinstance(config, LaminarObservabilityBackend):
        return {
            'kind': config.kind,
            'base_url': config.base_url,
            'force_http': config.force_http,
            'project_api_key': config.project_api_key.get_secret_value(),
        }
    return {
        'kind': config.kind,
        'endpoint': config.endpoint,
        'protocol': config.protocol,
        **{
            f'headers.{name}': value.get_secret_value()
            for name, value in config.headers.items()
        },
    }


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail
    )


def _resolve(
    body: LaminarObservabilityInput | OtlpObservabilityInput,
    current: OrgObservabilityConfig | None,
) -> OrgObservabilityConfig:
    """The config to store: ``body`` with any omitted credential taken from ``current``."""
    if isinstance(body, LaminarObservabilityInput):
        key = body.project_api_key
        if key is None:
            if not isinstance(current, LaminarObservabilityBackend):
                raise _unprocessable('project_api_key is required')
            key = current.project_api_key
        return LaminarObservabilityBackend(
            project_api_key=key, base_url=body.base_url, force_http=body.force_http
        )
    stored = current.headers if isinstance(current, OtlpObservabilityBackend) else {}
    headers: dict[str, SecretStr] = {}
    for name, value in body.headers.items():
        if value is None:
            if name not in stored:
                raise _unprocessable(f'A value is required for header {name!r}')
            value = stored[name]
        headers[name] = value
    return OtlpObservabilityBackend(
        endpoint=body.endpoint, protocol=body.protocol, headers=headers
    )


org_observability_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org Observability'],
    # Never reflect a submitted credential back in a 422.
    route_class=OrgSecretValidationRoute,
)


@org_observability_router.get(
    '/{org_id}/observability', response_model=OrgObservabilityResponse
)
async def get_org_observability_config(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> OrgObservabilityResponse:
    """The org's tracing backend, without credentials. Admin/Owner only."""
    return _view(await get_org_observability(org_id))


@org_observability_router.put(
    '/{org_id}/observability',
    response_model=OrgObservabilityResponse,
    dependencies=[
        Depends(
            audit_attempt(
                ORG_OBSERVABILITY_UPDATED, CATEGORY_SECRET, TARGET_ORG_OBSERVABILITY
            )
        )
    ],
)
async def put_org_observability_config(
    request: Request,
    org_id: UUID,
    body: OrgObservabilityInput,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> OrgObservabilityResponse:
    """Send the org's traces to this backend instead of the deployment's.

    Admin/Owner only. Applies to sandboxes started afterwards.
    """
    try:
        previous, current = await update_org_observability(
            org_id, lambda stored: _resolve(body, stored)
        )
    except OrgObservabilityOrgMissingError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_OBSERVABILITY_UPDATED,
        category=CATEGORY_SECRET,
        target_type=TARGET_ORG_OBSERVABILITY,
        target_id=str(org_id),
        target_name=None,
        changes=field_changes(
            TARGET_ORG_OBSERVABILITY, _audit_fields(previous), _audit_fields(current)
        ),
    )
    return _view(current)


@org_observability_router.delete(
    '/{org_id}/observability',
    response_model=EditResponse,
    dependencies=[
        Depends(
            audit_attempt(
                ORG_OBSERVABILITY_CLEARED, CATEGORY_SECRET, TARGET_ORG_OBSERVABILITY
            )
        )
    ],
)
async def delete_org_observability_config(
    request: Request,
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> EditResponse:
    """Return the org to the deployment's tracing backend. Admin/Owner only."""
    try:
        previous, _ = await update_org_observability(org_id, lambda _stored: None)
    except OrgObservabilityOrgMissingError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if previous is not None:
        await record_audit_event(
            request,
            user_id=user_id,
            org_id=org_id,
            action=ORG_OBSERVABILITY_CLEARED,
            category=CATEGORY_SECRET,
            target_type=TARGET_ORG_OBSERVABILITY,
            target_id=str(org_id),
            target_name=None,
            changes=field_changes(
                TARGET_ORG_OBSERVABILITY, _audit_fields(previous), None
            ),
        )
    return EditResponse(message='Organization observability backend cleared')
