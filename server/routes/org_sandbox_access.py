"""Organization > Sandbox Access: which granted sandbox specs an org allows (OHE-4441).

Only Super Admins create, edit and delete sandbox specs and decide which orgs
are granted a private one (``server.routes.warm_runtimes``). An Org Admin can
only narrow that: pick the granted specs the org's new sandboxes may use, and
the org's default among them. Both are saved together, in one transaction, on
the org row (``storage.sandbox_spec_access_store.save_org_spec_policy``), and
``server.utils.saas_sandbox_spec_access`` enforces them on every launch path.

This replaces the org-owned sandbox spec CRUD of OHE-4265. Specs an org created
that way stay as they are: same name, private to the org, managed by Super
Admins. The ``ENABLE_ORG_SANDBOX_SPECS`` flag now only shows this page; what an
org has saved is enforced whether the flag is on or not.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.config import (
    depends_sandbox_spec_service,
    get_global_config,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    DEPLOYMENT_AGENT_SERVER_POLICY_KEY,
    SandboxSpecInfo,
)
from openhands.app_server.sandbox.sandbox_spec_service import SandboxSpecService
from openhands.app_server.sandbox.sandbox_store import OPENSANDBOX_BACKEND
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    ScopedSandboxSpecService,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.services.audit_service import (
    CATEGORY_ORGANIZATION,
    ORG_UPDATED,
    TARGET_ORG,
    field_changes,
    record_audit_event,
)
from server.services.feature_flag_service import feature_flag_service
from server.services.opensandbox_spec_admin_service import get_opensandbox_spec_admin
from server.services.warm_runtime_admin_service import (
    WarmRuntimeAdminError,
    warm_runtime_admin_service,
)
from storage import sandbox_spec_access_store
from storage.database import a_session_maker
from storage.org import Org

_PAGE_SIZE = 100
# A spec name is at most this long in runtime-api; refuse anything longer
# before it reaches the database.
_MAX_NAME_LENGTH = 255
_MAX_SPECS = 500


class SandboxAccessSpec(BaseModel):
    id: str
    display_name: str
    cpu: str | None = None
    memory: str | None = None
    allowed: bool
    is_default: bool


class SandboxAccessResponse(BaseModel):
    restricted: bool = Field(
        description='False until an Org Admin saves an allowlist: every '
        'granted spec is allowed.'
    )
    default_sandbox_spec_name: str | None
    specs: list[SandboxAccessSpec] = Field(
        description='Every spec the org is granted, allowed or not.'
    )


class SandboxAccessUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Required, so a body that forgets it cannot silently lift an allowlist.
    allowed_sandbox_spec_names: list[str] | None = Field(
        description='The granted specs to allow. null removes the allowlist.',
        max_length=_MAX_SPECS,
    )
    default_sandbox_spec_name: str | None = Field(
        default=None, max_length=_MAX_NAME_LENGTH
    )


async def validate_org_sandbox_access_enabled() -> None:
    """The page, and its API, are on while a Super Admin lets Org Admins in."""
    if not await feature_flag_service.resolve('ENABLE_ORG_SANDBOX_SPECS'):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Organization sandbox access is turned off on this instance.',
        )


org_sandbox_access_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org Sandbox Access'],
    dependencies=[
        REJECT_X_ORG_ID_PATH_MISMATCH,
        Depends(validate_org_sandbox_access_enabled),
    ],
)
sandbox_spec_service_dependency = depends_sandbox_spec_service()


def _reject_personal_workspace(org_id: UUID, user_id: str) -> None:
    """Every user owns their personal workspace, which shares their id."""
    if org_id == UUID(user_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            'Sandbox access can only be set for a team organization.',
        )


async def _granted_specs(
    session: AsyncSession, service: SandboxSpecService, org_id: UUID
) -> list[SandboxSpecInfo]:
    """Read the catalog with the path org's grants, before its allowlist.

    Filter each page before counting toward the cap so inaccessible private
    specs cannot displace choices available to the organization.
    """
    if isinstance(service, ScopedSandboxSpecService):
        service = service.delegate
    specs: list[SandboxSpecInfo] = []
    page_id: str | None = None
    while True:
        page = await service.search_sandbox_specs(page_id=page_id, limit=_PAGE_SIZE)
        granted = await sandbox_spec_access_store.filter_accessible(
            session, (spec.id for spec in page.items), org_id
        )
        specs.extend(
            spec
            for spec in page.items
            if spec.id in granted and spec.id != DEPLOYMENT_AGENT_SERVER_POLICY_KEY
        )
        page_id = page.next_page_id
        if page_id is None or len(specs) >= _MAX_SPECS:
            return specs[:_MAX_SPECS]


def _cpu_and_memory(config: dict[str, Any]) -> tuple[str | None, str | None]:
    """The limit, else the request, of a runtime-api config's CPU and memory."""
    resources = config.get('resources') or {}
    limits = resources.get('limits') or {}
    requests = resources.get('requests') or {}
    cpu = limits.get('cpu') or requests.get('cpu')
    memory = limits.get('memory') or requests.get('memory')
    return (
        str(cpu) if cpu else None,
        str(memory) if memory else None,
    )


async def _resources_by_name() -> dict[str, tuple[str | None, str | None]]:
    """CPU and memory per spec, where runtime-api or OpenSandbox has them.

    Compose and other backends have none; the page then shows names only.
    """
    active = get_global_config().sandbox
    opensandbox = (
        get_opensandbox_spec_admin(a_session_maker)
        if active and active.backend == OPENSANDBOX_BACKEND
        else None
    )
    try:
        configs = await (opensandbox or warm_runtime_admin_service).list_configs()
    except WarmRuntimeAdminError:
        return {}
    return {
        config['name']: _cpu_and_memory(config)
        for config in configs
        if isinstance(config.get('name'), str)
    }


def _policy_values(
    policy: sandbox_spec_access_store.OrgSandboxSpecPolicy,
) -> dict[str, Any]:
    """An org's saved policy under the names of its two org columns."""
    return {
        'allowed_sandbox_spec_names': (
            None if policy.allowed is None else sorted(policy.allowed)
        ),
        'default_sandbox_spec_name': policy.default,
    }


async def _response(
    org_id: UUID,
    offered: list[SandboxSpecInfo],
    policy: sandbox_spec_access_store.OrgSandboxSpecPolicy,
) -> SandboxAccessResponse:
    async with a_session_maker() as session:
        granted = await sandbox_spec_access_store.filter_accessible(
            session, (spec.id for spec in offered), org_id
        )
    resources = await _resources_by_name() if granted else {}
    specs = []
    response_default = None
    for spec in offered:
        if spec.id not in granted:
            continue
        is_default = policy.default in (spec.id, spec.policy_key)
        if is_default:
            response_default = spec.id
        cpu, memory = resources.get(spec.id, (None, None))
        specs.append(
            SandboxAccessSpec(
                id=spec.id,
                display_name=spec.name or spec.id,
                cpu=cpu,
                memory=memory,
                allowed=(
                    policy.allowed is None
                    or spec.id in policy.allowed
                    or spec.policy_key in policy.allowed
                ),
                is_default=is_default,
            )
        )
    specs.sort(key=lambda spec: spec.display_name.lower())
    return SandboxAccessResponse(
        restricted=policy.allowed is not None,
        # A default that lost its grant is not shown as chosen; the next save
        # must pick one the org can use.
        default_sandbox_spec_name=response_default,
        specs=specs,
    )


@org_sandbox_access_router.get('/{org_id}/sandbox-access')
async def get_org_sandbox_access(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
) -> SandboxAccessResponse:
    _reject_personal_workspace(org_id, user_id)
    async with a_session_maker() as session:
        offered = await _granted_specs(session, sandbox_spec_service, org_id)
        policy = await sandbox_spec_access_store.get_org_spec_policy(session, org_id)
    return await _response(org_id, offered, policy)


@org_sandbox_access_router.put('/{org_id}/sandbox-access')
async def update_org_sandbox_access(
    request: Request,
    org_id: UUID,
    body: SandboxAccessUpdate,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
) -> SandboxAccessResponse:
    """Save the allowed specs and the default together, or neither.

    422 for a spec the deployment does not offer or the org is not granted
    (a private spec of another org included), an empty allowlist, or a
    default outside the allowlist.
    """
    _reject_personal_workspace(org_id, user_id)
    if body.allowed_sandbox_spec_names is not None and any(
        len(name) > _MAX_NAME_LENGTH for name in body.allowed_sandbox_spec_names
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Sandbox spec name is too long.'
        )
    async with a_session_maker() as session:
        await sandbox_spec_access_store.lock_spec_policy_changes(session)
        offered = await _granted_specs(session, sandbox_spec_service, org_id)
        previous = await sandbox_spec_access_store.get_org_spec_policy(session, org_id)
        try:
            policy = await sandbox_spec_access_store.save_org_spec_policy(
                session,
                org_id,
                body.allowed_sandbox_spec_names,
                body.default_sandbox_spec_name,
                offered=(spec.id for spec in offered),
                policy_keys={spec.id: spec.policy_key for spec in offered},
            )
        except sandbox_spec_access_store.SandboxSpecPolicyError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
        org_name = await session.scalar(select(Org.name).where(Org.id == org_id))
        await session.commit()
    # Both settings are columns of the org, so this is an update of the org.
    changes = field_changes(
        TARGET_ORG, _policy_values(previous), _policy_values(policy)
    )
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
        'org_sandbox_access:updated',
        extra={
            'caller_user_id': user_id,
            'org_id': str(org_id),
            'restricted': policy.allowed is not None,
            'allowed_count': None if policy.allowed is None else len(policy.allowed),
            'default_sandbox_spec_name': policy.default,
        },
    )
    return await _response(org_id, offered, policy)
