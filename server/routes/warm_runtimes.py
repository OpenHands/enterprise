"""Super-admin CRUD for sandbox specs, on runtime-api and on OpenSandbox.

``?provider=`` names whose specs a request is about, by default the provider that
gets the new sandboxes. A deployment that moves from one to the other has both,
so the specs of the next one can be prepared before the switch. A spec's access
rule goes by its name and holds for both.

OpenSandbox specs are in the app's own database. A template is built from each
one and tested, so the ``/{name}/build`` route takes the place of ``/{name}/test``
(``server.services.opensandbox_spec_admin_service``). What follows is about
runtime-api, where a spec is a warm runtime config.

Every endpoint requires ``Permission.MANAGE_WARM_RUNTIMES``, granted only to the
``superadmin`` super role. runtime-api stays the source of truth for the configs:
these routes proxy to it with the app's runtime-api key (see
``server.services.warm_runtime_admin_service``). The one thing stored here is
who may use a config: a config can be marked private and granted to orgs (see
``storage.sandbox_spec_access``).

A config's ``source`` is ``db`` when saved through runtime-api's API and
``file`` when it comes from the installer-managed ConfigMap. Saving a ``file``
config stores a database entry that takes precedence; deleting that entry
reverts to the ConfigMap. Only ``db`` configs can be deleted.

A saved config can be tested: the ``/{name}/test`` routes start a sandbox from
it, report whether it started and why not, and stop it.

A config can name an egress group (PRD-224). The catalog of groups is
deployment configuration on runtime-api (``SANDBOX_EGRESS_GROUPS``), which is
also what labels a grouped sandbox's pod; ``/egress-groups`` reads it. Saving a
grouped config checks the group against it and requires ``count`` 0, since a
grouped sandbox is always started on a fresh pod.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from openhands.app_server.config import get_global_config
from openhands.app_server.sandbox.opensandbox_templates import get_opensandbox_templates
from openhands.app_server.sandbox.sandbox_spec_models import (
    EGRESS_GROUP_LABEL,
    EGRESS_GROUP_NAME_PATTERN,
)
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.sandbox.sandbox_store import (
    OPENSANDBOX_BACKEND,
    REMOTE_BACKEND,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.services.audit_service import (
    CATEGORY_SANDBOX_SPEC,
    SANDBOX_SPEC_ACCESS_UPDATED,
    SANDBOX_SPEC_CREATED,
    SANDBOX_SPEC_DELETED,
    SANDBOX_SPEC_UPDATED,
    TARGET_SANDBOX_SPEC,
    field_changes,
    record_audit_event,
)
from server.services.opensandbox_spec_admin_service import (
    OpenSandboxSpecAdminService,
    get_opensandbox_spec_admin,
)
from server.services.warm_runtime_admin_service import (
    TEST_ID_PATTERN,
    WarmRuntimeAdminError,
    WarmRuntimeAdminService,
    warm_runtime_admin_service,
)
from storage import sandbox_spec_access_store
from storage.database import a_session_maker

warm_runtime_admin_router = APIRouter(prefix='/api/admin/warm-runtimes', tags=['Admin'])

NAME_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$'

RuntimeName = Annotated[str, Field(pattern=NAME_PATTERN)]

TestId = Annotated[str, Field(pattern=TEST_ID_PATTERN)]

SpecProvider = Literal['remote', 'opensandbox']
SpecAdmin = WarmRuntimeAdminService | OpenSandboxSpecAdminService

# How long a conversation waits for its sandbox by default, and how long
# runtime-api gives a pod to appear.
TEST_TIMEOUT_SECONDS = 120

# What runtime-api's status_detail starts with when a container cannot start.
_IMAGE_PULL_FAILURES = ('ErrImagePull', 'ImagePullBackOff')
_CONTAINER_CREATE_FAILURES = ('CreateContainerConfigError', 'CreateContainerError')
# Words registries and the kubelet use in an image pull error. A registry
# answers for a repository that does not exist as it does for a private one,
# so an error with both kinds of words is a refusal.
_PERMISSION_MARKERS = (
    'denied',
    'unauthorized',
    'forbidden',
    'authentication',
    'credentials',
)
_NOT_FOUND_MARKERS = ('not found', 'manifest unknown', 'name unknown')
# The scheduler's words for a pod that no node has room for.
_RESOURCE_MARKERS = (
    'Insufficient cpu',
    'Insufficient memory',
    'Insufficient ephemeral-storage',
)

TestFailureReason = Literal[
    'image_not_found', 'permission_denied', 'invalid_resources', 'timeout', 'unknown'
]


class ResourceValues(BaseModel):
    model_config = ConfigDict(extra='forbid')

    cpu: str | None = None
    memory: str | None = None
    ephemeral_storage: str | None = None


class ResourceRequirements(BaseModel):
    model_config = ConfigDict(extra='forbid')

    requests: ResourceValues | None = None
    limits: ResourceValues | None = None


class WarmRuntimeFields(BaseModel):
    image: str | None = Field(
        default=None,
        min_length=1,
        description=(
            'Required on runtime-api. On OpenSandbox, none follows the agent '
            'server image of the running release.'
        ),
    )
    working_dir: str = Field(min_length=1)
    command: list[str] = Field(default_factory=list)
    args: list[str] = Field(default_factory=list)
    environment: dict[str, str] = Field(default_factory=dict)
    resources: ResourceRequirements | None = None
    idle_seconds: int | None = Field(
        default=None,
        gt=0,
        description='Idle timeout for runtimes started from this config.',
    )
    persistent_storage_size: str | None = None
    count: int | None = Field(default=None, ge=0)
    run_as_user: int | None = None
    run_as_group: int | None = None
    fs_group: int | None = None
    fuse_s3_mount: bool | None = None
    image_pull_secrets: list[str] | None = Field(
        default=None,
        description='Names of image pull secrets in the sandbox namespace.',
    )
    egress_group: str | None = Field(
        default=None,
        pattern=EGRESS_GROUP_NAME_PATTERN,
        description=(
            'Named egress group from the runtime-api catalog. Sandboxes of this '
            'config are started on a fresh pod labelled with it.'
        ),
    )


class SandboxSpecBuild(BaseModel):
    """The build of an OpenSandbox spec's template, as the spec is now."""

    id: str
    state: Literal['building', 'ready', 'failed']
    error: str | None = None
    state_changed_at: datetime
    sandboxes_use: Literal['this', 'previous'] | None = Field(
        description='The template new sandboxes start from. None: they cannot start.'
    )


class WarmRuntimeResponse(WarmRuntimeFields):
    name: str
    source: str | None = None
    is_private: bool = False
    build: SandboxSpecBuild | None = None


class WarmRuntimeListResponse(BaseModel):
    provider: SpecProvider
    default_image: str | None = Field(
        default=None, description='What a spec without an image starts.'
    )
    configs: list[WarmRuntimeResponse]


class CreateWarmRuntimeRequest(WarmRuntimeFields):
    name: RuntimeName


class AccessOrg(BaseModel):
    id: UUID
    name: str


class WarmRuntimeAccessResponse(BaseModel):
    is_private: bool
    orgs: list[AccessOrg]


class WarmRuntimeAccessUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    is_private: bool
    org_ids: list[UUID] = Field(
        default_factory=list,
        description='Orgs that may use the runtime. Ignored when it is not private.',
    )


class EgressGroupsResponse(BaseModel):
    supported: bool = Field(
        description='False when runtime-api cannot label sandboxes by group.'
    )
    groups: list[str]
    label_key: str = EGRESS_GROUP_LABEL


class WarmRuntimeTestStarted(BaseModel):
    id: str


class WarmRuntimeTestResponse(BaseModel):
    status: Literal['starting', 'passed', 'failed']
    reason: TestFailureReason | None = None
    detail: str | None = Field(
        default=None,
        description='What runtime-api reported about the pod, as it reported it.',
    )


def spec_providers() -> list[SpecProvider]:
    """The configured providers whose specs can be edited, the active one first."""
    providers: list[SpecProvider] = []
    for injector in get_global_config().sandbox_providers:
        if injector.backend == REMOTE_BACKEND:
            providers.append('remote')
        elif injector.backend == OPENSANDBOX_BACKEND and get_opensandbox_templates():
            providers.append('opensandbox')
    return providers


def _spec_admin(provider: SpecProvider) -> SpecAdmin:
    if provider == 'remote':
        # It answers 503 itself when runtime-api is not configured.
        return warm_runtime_admin_service
    admin = get_opensandbox_spec_admin(a_session_maker)
    if admin is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'OpenSandbox is not configured.')
    return admin


def _requested_provider(
    provider: Annotated[SpecProvider | None, Query()] = None,
) -> SpecProvider:
    if provider is not None:
        return provider
    providers = spec_providers()
    return providers[0] if providers else 'remote'


RequestedProvider = Annotated[SpecProvider, Depends(_requested_provider)]


def _to_http_error(exc: WarmRuntimeAdminError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _failure_reason(detail: str | None, image: str) -> TestFailureReason | None:
    """Name the cause in runtime-api's status_detail, when it has a known one."""
    if not detail:
        return None
    if detail.startswith(_IMAGE_PULL_FAILURES):
        # The error quotes the image, whose own name can hold one of the words.
        words = detail.lower().replace(image.lower(), '')
        if any(marker in words for marker in _PERMISSION_MARKERS):
            return 'permission_denied'
        if any(marker in words for marker in _NOT_FOUND_MARKERS):
            return 'image_not_found'
        return None
    if any(marker in detail for marker in _RESOURCE_MARKERS):
        return 'invalid_resources'
    return None


def _seconds_starting(runtime: dict[str, Any]) -> float:
    changed = runtime.get('last_state_change')
    if not changed:
        return 0.0
    changed_at = datetime.fromisoformat(changed)
    if changed_at.tzinfo is None:
        changed_at = changed_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - changed_at).total_seconds()


def _test_result(runtime: dict[str, Any]) -> WarmRuntimeTestResponse:
    runtime_status = runtime.get('status')
    if runtime_status == 'running':
        return WarmRuntimeTestResponse(status='passed')
    detail = runtime.get('status_detail')
    reason = _failure_reason(detail, runtime.get('image') or '')
    # runtime-api keeps a runtime in ``starting`` while its image cannot be
    # pulled or its container cannot be created, so those end the test here.
    if runtime_status != 'starting' or (detail or '').startswith(
        _IMAGE_PULL_FAILURES + _CONTAINER_CREATE_FAILURES
    ):
        return WarmRuntimeTestResponse(
            status='failed', reason=reason or 'unknown', detail=detail
        )
    if _seconds_starting(runtime) > TEST_TIMEOUT_SECONDS:
        return WarmRuntimeTestResponse(
            status='failed', reason=reason or 'timeout', detail=detail
        )
    return WarmRuntimeTestResponse(status='starting')


def _payload(fields: WarmRuntimeFields) -> dict[str, Any]:
    return fields.model_dump(exclude={'name'}, exclude_none=True)


def _spec_values(config: dict[str, Any] | None) -> dict[str, Any]:
    """A sandbox spec's settings by field name, for its audit event.

    Each amount of ``resources`` is a setting of its own, such as
    ``resources.limits.cpu``. A setting that is empty is left out, like one
    that is not set.
    """
    if config is None:
        return {}
    values = {
        field: config.get(field)
        for field in WarmRuntimeFields.model_fields
        if field != 'resources'
    }
    for kind, amounts in (config.get('resources') or {}).items():
        for resource, amount in (amounts or {}).items():
            values[f'resources.{kind}.{resource}'] = amount
    return {
        field: value for field, value in values.items() if value not in (None, [], {})
    }


def _access_values(is_private: bool, org_ids: Iterable[UUID]) -> dict[str, Any]:
    """Who may use a sandbox spec, for its audit event. A public spec has no orgs."""
    return {
        'is_private': is_private,
        'org_ids': sorted(str(org_id) for org_id in org_ids) if is_private else [],
    }


async def _audit(
    request: Request,
    user_id: str,
    action: str,
    name: str,
    changes: list[dict[str, Any]],
    provider: SpecProvider | None = None,
) -> None:
    """Record a change. ``provider`` is None for one that holds for all of them."""
    await record_audit_event(
        request,
        user_id=user_id,
        # Instance-wide: a sandbox spec belongs to no organization.
        org_id=None,
        action=action,
        category=CATEGORY_SANDBOX_SPEC,
        target_type=TARGET_SANDBOX_SPEC,
        target_id=name,
        target_name=f'{name} (OpenSandbox)' if provider == 'opensandbox' else name,
        changes=changes,
    )


async def _check_egress_group(admin: SpecAdmin, fields: WarmRuntimeFields) -> None:
    """Refuse a grouped config runtime-api would not honor (PRD-224).

    runtime-api checks the same rules on save; checking here first means an
    older runtime-api, which would silently drop the group, is never sent one.
    """
    group = fields.egress_group
    if not group:
        return
    if fields.count:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'A sandbox spec with an egress group cannot keep warm instances: '
            'grouped sandboxes always start on a fresh pod. Set warm instances to 0.',
        )
    if fields.fuse_s3_mount:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'A sandbox spec with an egress group cannot use a fuse S3 mount.',
        )
    try:
        groups = await admin.list_egress_groups()
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    if groups is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'OpenSandbox does not support egress groups.'
            if isinstance(admin, OpenSandboxSpecAdminService)
            else 'This runtime-api does not support egress groups.',
        )
    if group not in groups:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f'Egress group "{group}" is not configured on runtime-api.',
        )


async def _save(
    request: Request,
    provider: SpecProvider,
    name: str,
    fields: WarmRuntimeFields,
    caller_user_id: str,
    operation: str,
    previous: dict[str, Any] | None = None,
) -> WarmRuntimeResponse:
    """Save a spec. ``previous`` is the spec as it was, or None for a new one."""
    admin = _spec_admin(provider)
    if provider == 'remote' and not fields.image:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'A sandbox spec needs an image.'
        )
    await _check_egress_group(admin, fields)
    if fields.egress_group and fields.count is None:
        # runtime-api keeps a default warm pool for a config without a count.
        fields = fields.model_copy(update={'count': 0})
    try:
        saved = await admin.save_config(name, _payload(fields))
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    # The provider has saved the spec: recorded here, so that it is recorded
    # even when the check below refuses what was saved.
    changes = field_changes(
        TARGET_SANDBOX_SPEC, _spec_values(previous), _spec_values(saved)
    )
    if changes:
        await _audit(
            request,
            caller_user_id,
            SANDBOX_SPEC_CREATED if previous is None else SANDBOX_SPEC_UPDATED,
            name,
            changes,
            provider,
        )
    if (saved.get('egress_group') or None) != fields.egress_group:
        # Never report a spec as grouped when runtime-api did not keep the group.
        logger.error(
            'warm_runtimes:egress_group_not_saved',
            extra={'caller_user_id': caller_user_id, 'runtime_name': name},
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            'runtime-api did not save the egress group of this sandbox spec.',
        )
    logger.info(
        'warm_runtimes:saved',
        extra={
            'caller_user_id': caller_user_id,
            'runtime_name': name,
            'operation': operation,
        },
    )
    return WarmRuntimeResponse.model_validate(saved)


async def _existing(provider: SpecProvider) -> dict[str, dict[str, Any]]:
    try:
        configs = await _spec_admin(provider).list_configs()
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    return {config['name']: config for config in configs}


async def _is_used_elsewhere(name: str, provider: SpecProvider) -> bool:
    """Whether another provider has a spec of this name, under the same access rule."""
    for other in spec_providers():
        if other != provider and name in await _existing(other):
            return True
    return False


@warm_runtime_admin_router.get('/egress-groups')
async def list_egress_groups(
    provider: RequestedProvider,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> EgressGroupsResponse:
    """The egress groups a sandbox spec may name, from runtime-api."""
    try:
        groups = await _spec_admin(provider).list_egress_groups()
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    return EgressGroupsResponse(supported=groups is not None, groups=groups or [])


@warm_runtime_admin_router.get('')
async def list_warm_runtimes(
    provider: RequestedProvider,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeListResponse:
    configs = await _existing(provider)
    async with a_session_maker() as session:
        private = {
            rule.sandbox_name
            for rule in await sandbox_spec_access_store.list_rules(session)
            if rule.is_private
        }
    return WarmRuntimeListResponse(
        provider=provider,
        default_image=get_agent_server_image() if provider == 'opensandbox' else None,
        configs=[
            WarmRuntimeResponse.model_validate(
                {**config, 'is_private': name in private}
            )
            for name, config in configs.items()
        ],
    )


@warm_runtime_admin_router.post('', status_code=status.HTTP_201_CREATED)
async def create_warm_runtime(
    request: Request,
    body: CreateWarmRuntimeRequest,
    provider: RequestedProvider,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeResponse:
    async with a_session_maker() as session:
        await sandbox_spec_access_store.lock_spec_policy_changes(session)
        if body.name in await _existing(provider):
            raise HTTPException(
                status.HTTP_409_CONFLICT, f'Warm runtime "{body.name}" already exists'
            )
        return await _save(request, provider, body.name, body, caller_user_id, 'create')


@warm_runtime_admin_router.put('/{name}')
async def update_warm_runtime(
    request: Request,
    name: RuntimeName,
    body: WarmRuntimeFields,
    provider: RequestedProvider,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeResponse:
    existing = await _existing(provider)
    if name not in existing:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f'Warm runtime "{name}" not found'
        )
    return await _save(
        request, provider, name, body, caller_user_id, 'update', existing[name]
    )


@warm_runtime_admin_router.delete('/{name}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_warm_runtime(
    request: Request,
    name: RuntimeName,
    provider: RequestedProvider,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> Response:
    async with a_session_maker() as session:
        await sandbox_spec_access_store.lock_spec_policy_changes(session)
        existing = (await _existing(provider)).get(name)
        if existing is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f'Warm runtime "{name}" not found'
            )
        if existing.get('source') == 'file':
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f'Warm runtime "{name}" is defined in the runtime-api ConfigMap and '
                'cannot be deleted here',
            )
        try:
            await _spec_admin(provider).delete_config(name)
        except WarmRuntimeAdminError as exc:
            raise _to_http_error(exc) from exc
        # The provider has deleted the spec: recorded here, so that it is
        # recorded even when forgetting its access rule below fails.
        await _audit(request, caller_user_id, SANDBOX_SPEC_DELETED, name, [], provider)
        # Deleting a saved override can bring back the ConfigMap runtime of the same
        # name, which must keep its access rule.
        if name not in await _existing(provider) and not await _is_used_elsewhere(
            name, provider
        ):
            await sandbox_spec_access_store.delete_rule(session, name)
        await session.commit()
    logger.info(
        'warm_runtimes:deleted',
        extra={'caller_user_id': caller_user_id, 'runtime_name': name},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@warm_runtime_admin_router.get('/{name}/access')
async def get_warm_runtime_access(
    name: RuntimeName,
    provider: RequestedProvider,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeAccessResponse:
    if name not in await _existing(provider):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f'Warm runtime "{name}" not found'
        )
    async with a_session_maker() as session:
        rule = next(
            (
                rule
                for rule in await sandbox_spec_access_store.list_rules(session)
                if rule.sandbox_name == name
            ),
            None,
        )
        if rule is None or not rule.is_private:
            return WarmRuntimeAccessResponse(is_private=False, orgs=[])
        names = await sandbox_spec_access_store.get_org_names(session, rule.org_ids)
    return WarmRuntimeAccessResponse(
        is_private=True,
        orgs=sorted(
            (AccessOrg(id=org_id, name=org_name) for org_id, org_name in names.items()),
            key=lambda org: org.name.lower(),
        ),
    )


@warm_runtime_admin_router.put('/{name}/access')
async def update_warm_runtime_access(
    request: Request,
    name: RuntimeName,
    body: WarmRuntimeAccessUpdate,
    provider: RequestedProvider,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeAccessResponse:
    org_ids = set(body.org_ids) if body.is_private else set()
    async with a_session_maker() as session:
        await sandbox_spec_access_store.lock_spec_policy_changes(session)
        if name not in await _existing(provider):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f'Warm runtime "{name}" not found'
            )
        names = await sandbox_spec_access_store.get_org_names(session, org_ids)
        unknown = org_ids - names.keys()
        if unknown:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                'Unknown organizations: ' + ', '.join(sorted(map(str, unknown))),
            )
        previous = next(
            (
                rule
                for rule in await sandbox_spec_access_store.list_rules(session)
                if rule.sandbox_name == name
            ),
            None,
        )
        await sandbox_spec_access_store.set_rule(
            session, name, body.is_private, org_ids
        )
        await session.commit()
    changes = field_changes(
        TARGET_SANDBOX_SPEC,
        # A spec with no rule is public.
        _access_values(previous.is_private, previous.org_ids)
        if previous
        else _access_values(False, ()),
        _access_values(body.is_private, org_ids),
    )
    if changes:
        await _audit(
            request, caller_user_id, SANDBOX_SPEC_ACCESS_UPDATED, name, changes
        )
    logger.info(
        'warm_runtimes:access_updated',
        extra={
            'caller_user_id': caller_user_id,
            'runtime_name': name,
            'is_private': body.is_private,
            'org_count': len(org_ids),
        },
    )
    return WarmRuntimeAccessResponse(
        is_private=body.is_private,
        orgs=sorted(
            (AccessOrg(id=org_id, name=org_name) for org_id, org_name in names.items()),
            key=lambda org: org.name.lower(),
        ),
    )


@warm_runtime_admin_router.post('/{name}/build')
async def rebuild_opensandbox_template(
    name: RuntimeName,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> SandboxSpecBuild:
    """Build an OpenSandbox spec's template again, for example after a failure or
    when its image tag has new content. A build that still runs is returned as is.
    """
    admin = _spec_admin('opensandbox')
    assert isinstance(admin, OpenSandboxSpecAdminService)
    try:
        build = await admin.rebuild(name)
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    if build is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f'Sandbox spec "{name}" not found'
        )
    logger.info(
        'warm_runtimes:template_rebuild',
        extra={'caller_user_id': caller_user_id, 'runtime_name': name},
    )
    return SandboxSpecBuild.model_validate(build)


async def _test_runtime(name: str, test_id: str) -> dict[str, Any]:
    """The runtime of a test of this config; 404 for any other runtime."""
    try:
        runtime = await warm_runtime_admin_service.get_test(test_id)
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    if runtime.get('warm_runtime_config_name') != name:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Test not found')
    return runtime


@warm_runtime_admin_router.post('/{name}/test')
async def start_warm_runtime_test(
    name: RuntimeName,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeTestStarted:
    config = (await _existing('remote')).get(name)
    if config is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f'Warm runtime "{name}" not found'
        )
    try:
        test_id = await warm_runtime_admin_service.start_test(name, config)
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    logger.info(
        'warm_runtimes:test_started',
        extra={
            'caller_user_id': caller_user_id,
            'runtime_name': name,
            'test_id': test_id,
        },
    )
    return WarmRuntimeTestStarted(id=test_id)


@warm_runtime_admin_router.get('/{name}/test/{test_id}')
async def get_warm_runtime_test(
    name: RuntimeName,
    test_id: TestId,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> WarmRuntimeTestResponse:
    return _test_result(await _test_runtime(name, test_id))


@warm_runtime_admin_router.delete(
    '/{name}/test/{test_id}', status_code=status.HTTP_204_NO_CONTENT
)
async def stop_warm_runtime_test(
    name: RuntimeName,
    test_id: TestId,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> Response:
    runtime = await _test_runtime(name, test_id)
    try:
        await warm_runtime_admin_service.stop_test(runtime['runtime_id'])
    except WarmRuntimeAdminError as exc:
        raise _to_http_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
