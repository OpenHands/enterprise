"""Sandbox specs that Org Admins manage for their own organization (OHE-4265).

A Super Admin turns this on with the ``ENABLE_ORG_SANDBOX_SPECS`` flag and sets
the limits Org Admins must stay within. A spec an Org Admin creates is private
to that org and owned by it (see ``storage.sandbox_spec_access``), so no other
org can list, launch or change it. Org Admins set only the fields below; the
rest of a spec stays with Super Admins, who keep managing every spec, without
limits, through ``server.routes.warm_runtimes``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from kubernetes.utils.quantity import parse_quantity
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from openhands.app_server.sandbox.sandbox_spec_models import (
    DEFAULT_FS_GROUP,
    DEFAULT_RUN_AS_GROUP,
    DEFAULT_RUN_AS_USER,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.routes.warm_runtimes import RuntimeName, WarmRuntimeResponse
from server.services.feature_flag_service import feature_flag_service
from server.services.warm_runtime_admin_service import (
    WarmRuntimeAdminError,
    warm_runtime_admin_service,
)
from storage import sandbox_spec_access_store
from storage.database import a_session_maker
from storage.instance_settings_store import InstanceSettingsStore


def _quantity(value: str) -> Decimal:
    """Parse a positive Kubernetes quantity such as ``500m`` or ``4Gi``."""
    try:
        quantity = parse_quantity(value)
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise ValueError('Invalid resource quantity') from exc
    if value != value.strip() or not quantity.is_finite() or quantity <= 0:
        raise ValueError('Invalid resource quantity')
    return quantity


def _check_quantity(value: str) -> str:
    _quantity(value)
    return value


Quantity = Annotated[str, AfterValidator(_check_quantity)]


class OrgSandboxSpecLimits(BaseModel):
    """What a Super Admin lets Org Admins set. A missing value is not limited."""

    model_config = ConfigDict(extra='forbid')

    max_specs: int | None = Field(
        default=None, ge=0, description='Sandbox specs one organization may own.'
    )
    max_warm_instances: int | None = Field(
        default=None, ge=0, description='Warm instances of one sandbox spec.'
    )
    max_cpu: Quantity | None = None
    max_memory: Quantity | None = None
    max_idle_seconds: int | None = Field(default=None, gt=0)


class OrgResourceValues(BaseModel):
    model_config = ConfigDict(extra='forbid')

    cpu: Quantity | None = None
    memory: Quantity | None = None


class OrgResourceRequirements(BaseModel):
    model_config = ConfigDict(extra='forbid')

    requests: OrgResourceValues | None = None
    limits: OrgResourceValues | None = None


class OrgSandboxSpecFields(BaseModel):
    """The settings an Org Admin can change."""

    model_config = ConfigDict(extra='forbid')

    image: str = Field(min_length=1)
    working_dir: str = Field(min_length=1)
    command: list[str] = Field(default_factory=list)
    args: list[str] = Field(default_factory=list)
    environment: dict[str, str] = Field(default_factory=dict)
    resources: OrgResourceRequirements | None = None
    idle_seconds: int | None = Field(default=None, gt=0)
    # Always saved: runtime-api keeps its default pool for a spec without one.
    count: int = Field(default=0, ge=0)


class CreateOrgSandboxSpecRequest(OrgSandboxSpecFields):
    name: RuntimeName


class OrgSandboxSpecListResponse(BaseModel):
    configs: list[WarmRuntimeResponse]
    limits: OrgSandboxSpecLimits


async def validate_org_sandbox_specs_enabled() -> None:
    """Reject every route unless a Super Admin lets Org Admins manage specs."""
    if not await feature_flag_service.resolve('ENABLE_ORG_SANDBOX_SPECS'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Organization sandbox specs are turned off on this instance.',
        )


org_sandbox_spec_limits_router = APIRouter(
    prefix='/api/admin/org-sandbox-spec-limits', tags=['Admin']
)

org_sandbox_specs_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org Sandbox Specs'],
    dependencies=[
        REJECT_X_ORG_ID_PATH_MISMATCH,
        Depends(validate_org_sandbox_specs_enabled),
    ],
)


def _to_http_error(exc: WarmRuntimeAdminError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _over_limit(field: str, value: object, maximum: object) -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        f'{field} {value} is above the maximum of {maximum} set by a Super Admin.',
    )


def _reject_personal_workspace(org_id: UUID, user_id: str) -> None:
    """Every user owns their personal workspace, which shares their id."""
    if org_id == UUID(user_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            'Sandbox specs can only be managed in a team organization.',
        )


async def _limits() -> OrgSandboxSpecLimits:
    return OrgSandboxSpecLimits.model_validate(
        await InstanceSettingsStore.get_org_sandbox_spec_limits() or {}
    )


def _check_limits(fields: OrgSandboxSpecFields, limits: OrgSandboxSpecLimits) -> None:
    """Refuse a value above its limit. A value left out is not checked."""
    if (
        limits.max_warm_instances is not None
        and fields.count > limits.max_warm_instances
    ):
        raise _over_limit('Warm instances', fields.count, limits.max_warm_instances)
    if (
        limits.max_idle_seconds is not None
        and fields.idle_seconds is not None
        and fields.idle_seconds > limits.max_idle_seconds
    ):
        raise _over_limit(
            'Idle timeout (seconds)', fields.idle_seconds, limits.max_idle_seconds
        )
    resources = fields.resources or OrgResourceRequirements()
    for kind, values in (('request', resources.requests), ('limit', resources.limits)):
        if values is None:
            continue
        for resource, value, maximum in (
            ('CPU', values.cpu, limits.max_cpu),
            ('Memory', values.memory, limits.max_memory),
        ):
            if value and maximum and _quantity(value) > _quantity(maximum):
                raise _over_limit(f'{resource} {kind}', value, maximum)


def _payload(fields: OrgSandboxSpecFields, stored: dict[str, Any]) -> dict[str, Any]:
    """The config to save: what the Org Admin set, on top of what they cannot.

    runtime-api replaces a config whole, so everything outside the editable
    fields is carried over from ``stored``.
    """
    editable = fields.model_dump(exclude={'name'}, exclude_none=True)
    payload = {
        key: value
        for key, value in stored.items()
        if key not in OrgSandboxSpecFields.model_fields
        and key not in ('name', 'source')
        and value is not None
    }
    payload.update(editable)
    resources = {}
    for section in ('requests', 'limits'):
        values = {
            key: value
            for key, value in (
                (stored.get('resources') or {}).get(section) or {}
            ).items()
            if key not in OrgResourceValues.model_fields and value is not None
        }
        values.update((editable.get('resources') or {}).get(section) or {})
        if values:
            resources[section] = values
    payload.pop('resources', None)
    if resources:
        payload['resources'] = resources
    return payload


async def _existing() -> dict[str, dict[str, Any]]:
    try:
        configs = await warm_runtime_admin_service.list_configs()
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    return {config['name']: config for config in configs}


async def _owned(org_id: UUID) -> dict[str, dict[str, Any]]:
    """The org's own specs that still exist in runtime-api, by name."""
    existing = await _existing()
    async with a_session_maker() as session:
        names = await sandbox_spec_access_store.list_owned_names(session, org_id)
    return {name: config for name, config in existing.items() if name in names}


async def _owned_spec(org_id: UUID, name: str) -> dict[str, Any]:
    spec = (await _owned(org_id)).get(name)
    if spec is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f'Sandbox spec "{name}" not found'
        )
    return spec


@org_sandbox_spec_limits_router.get('')
async def get_org_sandbox_spec_limits(
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> OrgSandboxSpecLimits:
    return await _limits()


@org_sandbox_spec_limits_router.put('')
async def update_org_sandbox_spec_limits(
    body: OrgSandboxSpecLimits,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> OrgSandboxSpecLimits:
    await InstanceSettingsStore.save_org_sandbox_spec_limits(body.model_dump())
    logger.info(
        'org_sandbox_specs:limits_updated', extra={'caller_user_id': caller_user_id}
    )
    return body


@org_sandbox_specs_router.get('/{org_id}/sandbox-specs')
async def list_org_sandbox_specs(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> OrgSandboxSpecListResponse:
    _reject_personal_workspace(org_id, user_id)
    return OrgSandboxSpecListResponse(
        configs=[
            WarmRuntimeResponse.model_validate({**config, 'is_private': True})
            for config in (await _owned(org_id)).values()
        ],
        limits=await _limits(),
    )


@org_sandbox_specs_router.post(
    '/{org_id}/sandbox-specs', status_code=status.HTTP_201_CREATED
)
async def create_org_sandbox_spec(
    org_id: UUID,
    body: CreateOrgSandboxSpecRequest,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> WarmRuntimeResponse:
    _reject_personal_workspace(org_id, user_id)
    existing = await _existing()
    if body.name in existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f'Sandbox spec "{body.name}" already exists'
        )
    # Unless runtime-api overlays saved specs onto the installer's, the first
    # saved spec replaces them all, for every org. Enterprise cannot read that
    # setting, but a spec that is already saved shows the step is behind us.
    if not any(config.get('source') == 'db' for config in existing.values()):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'A Super Admin must save a sandbox spec before organizations can '
            'add their own.',
        )
    limits = await _limits()
    async with a_session_maker() as session:
        owned = await sandbox_spec_access_store.list_owned_names(session, org_id)
    if (
        limits.max_specs is not None
        and len(owned & existing.keys()) >= limits.max_specs
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'Your organization has reached its sandbox spec limit of '
            f'{limits.max_specs}, set by a Super Admin.',
        )
    _check_limits(body, limits)
    # The spec is private before it exists, so no other org can ever use it.
    async with a_session_maker() as session:
        await sandbox_spec_access_store.add_owned_rule(session, body.name, org_id)
        await session.commit()
    # Every launch asks for these, and runtime-api only hands out a warm
    # instance of a spec that has the same values.
    security_context = {
        'run_as_user': DEFAULT_RUN_AS_USER,
        'run_as_group': DEFAULT_RUN_AS_GROUP,
        'fs_group': DEFAULT_FS_GROUP,
    }
    try:
        saved = await warm_runtime_admin_service.save_config(
            body.name, _payload(body, security_context)
        )
    except WarmRuntimeAdminError as exc:
        async with a_session_maker() as session:
            await sandbox_spec_access_store.delete_rule(session, body.name)
            await session.commit()
        raise _to_http_error(exc) from exc
    logger.info(
        'org_sandbox_specs:created',
        extra={
            'caller_user_id': user_id,
            'org_id': str(org_id),
            'runtime_name': body.name,
        },
    )
    return WarmRuntimeResponse.model_validate({**saved, 'is_private': True})


@org_sandbox_specs_router.put('/{org_id}/sandbox-specs/{name}')
async def update_org_sandbox_spec(
    org_id: UUID,
    name: RuntimeName,
    body: OrgSandboxSpecFields,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> WarmRuntimeResponse:
    _reject_personal_workspace(org_id, user_id)
    stored = await _owned_spec(org_id, name)
    _check_limits(body, await _limits())
    try:
        saved = await warm_runtime_admin_service.save_config(
            name, _payload(body, stored)
        )
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    logger.info(
        'org_sandbox_specs:updated',
        extra={'caller_user_id': user_id, 'org_id': str(org_id), 'runtime_name': name},
    )
    return WarmRuntimeResponse.model_validate({**saved, 'is_private': True})


@org_sandbox_specs_router.delete(
    '/{org_id}/sandbox-specs/{name}', status_code=status.HTTP_204_NO_CONTENT
)
async def delete_org_sandbox_spec(
    org_id: UUID,
    name: RuntimeName,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> Response:
    _reject_personal_workspace(org_id, user_id)
    spec = await _owned_spec(org_id, name)
    # Only a Super Admin assigns an egress group (PRD-224). Deleting a grouped
    # spec would free its name for an ungrouped one that the org's Agent
    # Profiles would then launch, so the group must be removed first. The
    # group is read from runtime-api's live config, which holds it.
    group = spec.get('egress_group')
    if isinstance(group, str) and group:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f'Sandbox spec "{name}" is in egress group "{group}". A Super Admin '
            'must remove its egress group before it can be deleted.',
        )
    try:
        await warm_runtime_admin_service.delete_config(name)
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    async with a_session_maker() as session:
        await sandbox_spec_access_store.delete_rule(session, name)
        await session.commit()
    logger.info(
        'org_sandbox_specs:deleted',
        extra={'caller_user_id': user_id, 'org_id': str(org_id), 'runtime_name': name},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
