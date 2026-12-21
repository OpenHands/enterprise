"""Organization Agent Profiles router (cloud / SaaS).

Serves the flat, member-facing ``/api/agent-profiles`` surface that
agent-canvas's backend-agnostic ``AgentProfilesClient`` calls (the same wire
contract as the local agent-server ``agent_profiles_router.py``). The org is
derived from the authenticated session (``EFFECTIVE_ORG_ID``) rather than the
path, because each member activates *their own* profile (#15044 §2); everything
else — the org-owned column, the locked org-row transaction, the
``VIEW``/``EDIT_ORG_SETTINGS`` permission model — mirrors the LLM-profile router
``org_profiles.py``.

Scopes (OHE-3456): every name-keyed endpoint takes a ``scope`` query parameter.
``org`` (the default, so pre-existing callers are unchanged) addresses the
org-owned collection on ``org.agent_profiles`` and keeps the admin-only
``EDIT_ORG_SETTINGS`` write permission. ``personal`` addresses the acting
member's own collection on ``org_member.agent_profiles`` — any member may manage
their personal profiles, so writes there require only membership
(``VIEW_ORG_SETTINGS``) and lock the member row instead of the org row. Reads
(``GET /{name}``, ``/{name}/materialize``) sent without a scope look in the org
collection first and fall back to the member's own, so clients that predate the
parameter can still read a personal profile by name. The list endpoint returns
both collections, each summary tagged with its scope, and ``activate`` accepts
an id from either.

Org-scope constraints (OHE-3088): an org profile launches for every member, so
a ``scope=org`` save must stand on org-scoped configuration alone — the
OpenHands agent kind only, no MCP server references (``null`` stays accepted
for the legacy seeded ``default``), and ``secret_refs`` drawn from the
organization's shared secrets. The name-collision guard is two-sided: a
personal save may not shadow an org name, and an org save or rename may not
take a name any member already uses personally.

Domain logic is **imported, never re-implemented** (the #3730 thin-boundary
contract): validation → ``validate_agent_profile``; id/revision stamping →
``save_profile_preserving_identity``; the dry-run resolve →
``resolve_agent_profile_dry_run``; the 422 redaction →
``safe_validation_error_detail``. Agent profiles are secret-free at rest
(software-agent-sdk#4017 dropped the last secret-bearing field, embedded
``skills``) — unlike ``org_profiles``, there is no api-key lift/mask on
activate, and GET/POST need no secret masking or restore-on-save at all.

Activation is **pointer-only**: it writes the per-member
``OrgMember.active_agent_profile_id`` (the creation-time-only contract, #15044
§3). Resolution into ``agent_settings`` happens at conversation-start
(``SaasSettingsStore.load``), not here. The one value activation does keep in
step is the ``agent_kind`` discriminator in the member's ``agent_settings_diff``
(``_sync_member_agent_kind``): a plain ``load()`` composes it from that diff,
which only onboarding / ``POST /api/v1/settings`` write, so without the sync
``GET /api/settings``, the managed-key helpers and profile-less launches follow
a stale kind after a switch between ACP and OpenHands profiles (OHE-3851).
"""

from __future__ import annotations

import contextlib
from typing import Annotated, Any, AsyncIterator
from uuid import UUID

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.config import depends_sandbox_spec_service
from openhands.app_server.sandbox.sandbox_spec_service import SandboxSpecService
from openhands.app_server.settings.agent_profiles import (
    MAX_AGENT_PROFILES,
    AgentProfiles,
)
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    Settings,
    canonical_sandbox_grouping_strategy,
    normalize_member_agent_settings_diff,
)
from openhands.app_server.user_auth import (
    get_user_id,
    get_user_settings,
    reject_service_account,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.launch import LaunchRuntime, preview_launch
from openhands.sdk.profiles import (
    SEED_PROFILE_NAME,
    AgentProfile,
    AgentProfileDiagnostics,
    ProfileLimitExceeded,
    build_seed_profile,
    safe_validation_error_detail,
    save_profile_preserving_identity,
    validate_agent_profile,
)
from openhands.sdk.profiles.agent_profile_store import PROFILE_NAME_PATTERN
from openhands.sdk.settings import apply_agent_settings_diff
from server.auth.access_levels import ACCESS_LEVELS, FULL_ACCESS
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import EFFECTIVE_ORG_ID
from server.constants import LITE_LLM_API_URL
from server.routes.org_models import OrgNotFoundError
from server.verified_models.default_profile import (
    DEFAULT_LLM_PROFILE_NAME,
    get_openhands_default_model_name,
    materialize_default_llm_profile,
)
from storage.agent_profile_resolution import (
    PERSONAL_AND_ORGANIZATION,
    AgentProfileScope,
    launch_mcp_config,
    load_agent_profiles,
    load_llm_profiles,
    load_member_agent_profiles,
    member_mcp_config,
    org_launch_stores,
    uses_personal_only,
)
from storage.database import a_session_maker
from storage.org import Org
from storage.org_mcp_servers import (
    load_org_mcp_servers,
    org_managed_server_names,
    redacted_org_mcp_server,
    takes_member_oauth_state,
)
from storage.org_mcp_servers_store import OrgMcpServersStore
from storage.org_member import OrgMember
from storage.org_secrets_store import OrgSecretsStore
from storage.org_service import OrgService
from storage.org_store import OrgStore
from storage.saas_secrets_store import SaasSecretsStore

router = APIRouter(prefix='/api/agent-profiles', tags=['Agent Profiles'])
sandbox_spec_service_dependency = depends_sandbox_spec_service()

ProfileName = Annotated[
    str, Path(min_length=1, max_length=64, pattern=PROFILE_NAME_PATTERN)
]
ProfileId = Annotated[str, Path(min_length=1, max_length=128)]
# Endpoints default this to the plain string ``'org'`` (not ``Query('org')``) so
# handlers called directly, as the unit tests do, see a str rather than a
# FieldInfo.
ScopeQuery = Annotated[
    AgentProfileScope,
    Query(
        description=(
            "Collection the profile name addresses: 'org' (the organization's "
            "shared, admin-managed profiles) or 'personal' (the acting "
            "member's own profiles)."
        )
    ),
]
# Reads accept no scope: the org collection is tried first, then the member's.
OptionalScopeQuery = Annotated[
    AgentProfileScope | None,
    Query(
        description=(
            "Collection the profile name addresses: 'org' or 'personal'. "
            "Omitted: the organization's profile of that name, else the acting "
            "member's own."
        )
    ),
]


# ── Request/Response Models (mirror the local agent_profiles_router contract) ──


class AgentProfileInfo(BaseModel):
    """Summary projection of a stored profile (no secret instantiation)."""

    id: str | None = None
    name: str
    agent_kind: str = 'openhands'
    revision: int | None = None
    llm_profile_ref: str | None = None
    mcp_server_refs: list[str] | None = None
    scope: AgentProfileScope = 'org'


class AgentProfileListResponse(BaseModel):
    profiles: list[AgentProfileInfo]
    # The profile this member's new conversations launch with: their own
    # selection, else the organization default.
    active_agent_profile_id: str | None = None
    # The organization default (``org.agent_profiles.active``), always an org
    # profile id; members without their own selection launch with it.
    org_default_agent_profile_id: str | None = None


class AgentProfileDetailResponse(BaseModel):
    name: str
    # The stored profile, secret-free at rest. Typed as the SDK discriminated
    # union (not ``dict``) so the OpenAPI schema matches the ``AgentProfile``
    # the ts-client consumes.
    profile: AgentProfile
    scope: AgentProfileScope = 'org'


class AgentProfileMutationResponse(BaseModel):
    name: str
    message: str


class LaunchOptionBase(BaseModel):
    id: str
    name: str
    scope: AgentProfileScope
    editable: bool


class LaunchLlmProfileOption(LaunchOptionBase):
    model: str | None = None
    base_url: str | None = None
    api_key_set: bool = False
    provider_connection_id: str | None = None
    provider_connection_broken: bool = False


class LaunchMcpServerOption(LaunchOptionBase):
    type: str | None = None
    description: str | None = None
    managed_by: str | None = None
    connected: bool | None = None


class LaunchSecretOption(LaunchOptionBase):
    description: str | None = None


class AgentProfileLaunchOptionsCapabilities(BaseModel):
    agent_profile_scope: AgentProfileScope = 'personal'
    can_reference_org_llm_profiles: bool = True
    can_reference_org_mcp_servers: bool = True
    can_reference_org_secrets: bool = True
    can_create_personal_llm_profiles: bool = True
    can_create_personal_mcp_servers: bool = True
    can_create_personal_secrets: bool = True


class AgentProfileLaunchOptionsResponse(BaseModel):
    llm_profiles: list[LaunchLlmProfileOption]
    mcp_servers: list[LaunchMcpServerOption]
    secrets: list[LaunchSecretOption]
    capabilities: AgentProfileLaunchOptionsCapabilities = Field(
        default_factory=AgentProfileLaunchOptionsCapabilities
    )


class ActivateAgentProfileResponse(BaseModel):
    id: str
    message: str
    # Always False: activation never materializes the profile's settings;
    # agent_settings is resolved at conversation-start, not on activate. Only
    # the ``agent_kind`` discriminator is kept in sync (see
    # ``_sync_member_agent_kind``).
    agent_settings_applied: bool = False


class DeactivateAgentProfileResponse(BaseModel):
    id: str
    message: str


class OrgDefaultAgentProfileResponse(BaseModel):
    org_default_agent_profile_id: str | None
    message: str


class RenameAgentProfileRequest(BaseModel):
    new_name: str = Field(
        ..., min_length=1, max_length=64, pattern=PROFILE_NAME_PATTERN
    )


# ── Helpers ────────────────────────────────────────────────────────────────


async def _get_org(org_id: UUID, user_id: str) -> Org:
    """Load the org, raising 404 if the user is not a member / it is missing."""
    try:
        return await OrgService.get_org_by_id(org_id=org_id, user_id=user_id)
    except OrgNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


async def _get_member(
    session: AsyncSession, org_id: UUID, user_id: str
) -> OrgMember | None:
    result = await session.execute(
        select(OrgMember).filter(
            OrgMember.org_id == org_id, OrgMember.user_id == UUID(user_id)
        )
    )
    return result.scalars().first()


async def _get_org_and_member(
    org_id: UUID, user_id: str
) -> tuple[Org, OrgMember | None]:
    """Fetch the org (raising 404 if missing) and the acting member's row.

    The member is read in its own short-lived session — matches the org read,
    which resolves through ``OrgService.get_org_by_id`` rather than this
    module's session directly.
    """
    org = await _get_org(org_id, user_id)
    async with a_session_maker() as session:
        member = await _get_member(session, org_id, user_id)
    return org, member


@contextlib.asynccontextmanager
async def _agent_profiles_transaction(
    org_id: UUID, user_id: str
) -> AsyncIterator[tuple[AsyncSession, Org, AgentProfiles]]:
    """Yield ``(session, org, agent_profiles)`` for a single locked mutation.

    Mirrors ``org_profiles._org_profiles_transaction``: ``SELECT ... FOR UPDATE``
    on the org row so concurrent profile mutations serialize at the DB level.
    The caller mutates ``agent_profiles`` in place (and may also write the acting
    member's ``active_agent_profile_id`` via the same session); on normal exit
    the helper serializes the collection back onto the org row and commits. This
    DB row lock *is* the store's ``lock()`` — hence the in-memory model's
    re-entrant no-op ``lock()``.

    The collection is written back ONLY when the caller actually changed it.
    """
    await _get_org(org_id, user_id)
    async with a_session_maker() as session:
        result = await session.execute(
            select(Org).filter(Org.id == org_id).with_for_update()
        )
        org = result.scalars().first()
        if org is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Organization {org_id} not found',
            )
        profiles = load_agent_profiles(org)
        # The EncryptedJSON column is the at-rest boundary. expose_secrets=True
        # is now a no-op for AgentProfile (secret-free since #4017), kept for
        # parity with the write-back pattern the LLM-profile router shares.
        before = profiles.model_dump(mode='json', context={'expose_secrets': True})
        yield session, org, profiles
        after = profiles.model_dump(mode='json', context={'expose_secrets': True})
        if after != before:
            org.agent_profiles = after
        await session.commit()


def require_scoped_write_permission():
    """Write permission for a name-keyed endpoint, chosen by its ``scope``.

    ``personal`` writes touch only the acting member's own row, so membership
    (``VIEW_ORG_SETTINGS``, held by every role) is enough; ``org`` writes keep
    the admin-only ``EDIT_ORG_SETTINGS``. Delegates to ``require_permission``
    so effective-org resolution and the super-role fallback stay in one place.
    """

    async def checker(
        request: Request,
        scope: ScopeQuery = 'org',
        user_id: str | None = Depends(get_user_id),
    ) -> str:
        permission = (
            Permission.VIEW_ORG_SETTINGS
            if scope == 'personal'
            else Permission.EDIT_ORG_SETTINGS
        )
        return await require_permission(permission)(request, None, user_id)

    return checker


@contextlib.asynccontextmanager
async def _member_agent_profiles_transaction(
    org_id: UUID, user_id: str
) -> AsyncIterator[tuple[AsyncSession, Org, OrgMember, AgentProfiles]]:
    """Yield ``(session, org, member, personal_profiles)`` for one locked mutation.

    The personal counterpart of ``_agent_profiles_transaction``: ``SELECT ...
    FOR UPDATE`` on the acting member's ``org_member`` row (never the org row,
    so members' edits contend neither with each other nor with admins), with the
    same write-back-only-when-changed contract. ``org`` is an unlocked read for
    callers that need the shared collection (the name-collision guard,
    ``activate``'s id lookup).
    """
    org = await _get_org(org_id, user_id)
    async with a_session_maker() as session:
        result = await session.execute(
            select(OrgMember)
            .filter(OrgMember.org_id == org_id, OrgMember.user_id == UUID(user_id))
            .with_for_update()
        )
        member = result.scalars().first()
        if member is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Organization membership not found',
            )
        profiles = load_member_agent_profiles(member)
        before = profiles.model_dump(mode='json', context={'expose_secrets': True})
        yield session, org, member, profiles
        after = profiles.model_dump(mode='json', context={'expose_secrets': True})
        if after != before:
            member.agent_profiles = after
        await session.commit()


@contextlib.asynccontextmanager
async def _scoped_transaction(
    scope: AgentProfileScope, org_id: UUID, user_id: str
) -> AsyncIterator[tuple[AsyncSession, Org, OrgMember | None, AgentProfiles]]:
    """One locked mutation on the collection ``scope`` addresses.

    ``personal`` locks the acting member's row and yields it; ``org`` locks the
    org row and yields ``None`` for the member.
    """
    if scope == 'personal':
        async with _member_agent_profiles_transaction(org_id, user_id) as (
            session,
            org,
            member,
            profiles,
        ):
            yield session, org, member, profiles
    else:
        async with _agent_profiles_transaction(org_id, user_id) as (
            session,
            org,
            profiles,
        ):
            yield session, org, None, profiles


def _scoped_collection(
    scope: AgentProfileScope, org: Org, member: OrgMember | None
) -> AgentProfiles:
    """The collection ``scope`` addresses, for reads (no lock, no write-back)."""
    if scope == 'personal':
        return load_member_agent_profiles(member) if member else AgentProfiles()
    return load_agent_profiles(org)


def _load_named_profile(
    scope: AgentProfileScope | None, org: Org, member: OrgMember | None, name: str
) -> tuple[AgentProfile, AgentProfileScope]:
    """Resolve ``name`` for a read: one collection when ``scope`` is given,
    else the org's profile of that name with the member's own as fallback."""
    candidates: tuple[AgentProfileScope, ...] = (
        (scope,) if scope is not None else ('org', 'personal')
    )
    for candidate in candidates:
        try:
            return _scoped_collection(candidate, org, member).load(name), candidate
        except FileNotFoundError:
            continue
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Agent profile '{name}' not found",
    )


def _name_exists(profiles: AgentProfiles, name: str) -> bool:
    try:
        profiles.load(name)
    except FileNotFoundError:
        return False
    return True


def _member_seed_agent_settings(org: Org, member: OrgMember):
    org_settings = OrgStore.get_agent_settings_from_org(org)
    member_diff = normalize_member_agent_settings_diff(
        dict(member.agent_settings_diff or {})
    )
    member_diff.pop('mcp_config', None)
    return apply_agent_settings_diff(org_settings, member_diff)


def _default_llm_profile_ref(org: Org) -> str:
    return load_llm_profiles(org).active or DEFAULT_LLM_PROFILE_NAME


def _seed_personal_default_profile(
    org: Org,
    member: OrgMember,
    personal: AgentProfiles,
) -> AgentProfile | None:
    if _name_exists(load_agent_profiles(org), SEED_PROFILE_NAME):
        return None
    profile = build_seed_profile(
        _member_seed_agent_settings(org, member),
        _default_llm_profile_ref(org),
    )
    try:
        saved = save_profile_preserving_identity(
            personal, profile, max_profiles=MAX_AGENT_PROFILES
        )
    except ProfileLimitExceeded:
        logger.warning(
            'Could not seed personal default agent profile for org %s member %s: '
            'profile limit reached',
            org.id,
            member.user_id,
        )
        return None
    except FileExistsError:
        try:
            return personal.load(SEED_PROFILE_NAME)
        except FileNotFoundError:
            return None
    logger.info(
        'Seeded personal default agent profile for org %s member %s (id=%s)',
        org.id,
        member.user_id,
        saved.id,
    )
    return saved


def _profile_by_id(
    profile_id: str | None,
    personal: AgentProfiles,
    org_profiles: AgentProfiles,
) -> AgentProfile | None:
    if profile_id is None:
        return None
    return personal.profiles.get(profile_id) or org_profiles.profiles.get(profile_id)


def _first_available_profile(
    personal: AgentProfiles, org_profiles: AgentProfiles
) -> AgentProfile | None:
    return next(
        (
            profile
            for profile in (
                *personal.profiles.values(),
                *org_profiles.profiles.values(),
            )
        ),
        None,
    )


def _ensure_personal_default_agent_profile(
    org: Org,
    member: OrgMember,
    personal: AgentProfiles,
) -> str | None:
    org_profiles = load_agent_profiles(org)
    active_profile = _profile_by_id(
        member.active_agent_profile_id, personal, org_profiles
    )
    if active_profile is not None:
        return member.active_agent_profile_id

    org_active = org_profiles.profiles.get(org_profiles.active or '')
    if member.active_agent_profile_id is None:
        if org_active is not None:
            return org_profiles.active
        if not _name_exists(personal, SEED_PROFILE_NAME):
            _seed_personal_default_profile(org, member, personal)
        return None

    if org_active is not None:
        member.active_agent_profile_id = org_profiles.active
        _sync_member_agent_kind(org, member, org_active)
        return org_profiles.active

    target: AgentProfile | None = None
    try:
        target = personal.load(SEED_PROFILE_NAME)
    except FileNotFoundError:
        try:
            target = org_profiles.load(SEED_PROFILE_NAME)
        except FileNotFoundError:
            target = _seed_personal_default_profile(org, member, personal)

    if target is None:
        target = _first_available_profile(personal, org_profiles)
    member.active_agent_profile_id = str(target.id) if target is not None else None
    if target is not None:
        _sync_member_agent_kind(org, member, target)
    return member.active_agent_profile_id


def _reject_org_owned_name(org: Org, personal: AgentProfiles, name: str) -> None:
    """409 when the org collection owns ``name`` and this member does not.

    Keeps a personal profile from shadowing an org profile of the same name;
    the personal half of the guard, ``_reject_member_owned_name`` is the org
    half.
    """
    if _name_exists(personal, name):
        return
    if _name_exists(load_agent_profiles(org), name):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent profile '{name}' already exists in this organization",
        )


async def _reject_member_owned_name(
    session: AsyncSession, org_id: UUID, name: str
) -> None:
    """409 when any member's personal collection already uses ``name``.

    The org half of the collision guard: an org profile is listed to every
    member next to their own, and the automation service rejects a merged list
    with duplicate names, so an admin may not publish a name a member already
    uses. Only names are compared; nothing else about a personal profile leaves
    the scan.
    """
    members = (
        (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id,
                    OrgMember.agent_profiles.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if any(
        _name_exists(load_member_agent_profiles(member), name) for member in members
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Agent profile '{name}' already exists in a member's personal profiles"
            ),
        )


async def _enforce_org_profile_constraints(profile: AgentProfile, org_id: UUID) -> None:
    """422 unless ``profile`` runs on org-scoped configuration alone.

    An org profile launches for every member, so it may not lean on what the
    authoring admin has configured personally: ACP backends are per-member
    installs, ``mcp_server_refs`` may only name the organization's own
    ``org``-managed MCP server listings (OHE-3091; ``None`` stays accepted for
    the legacy seeded ``default``), and ``secret_refs`` may only name
    org-shared secrets, which is what the launch path resolves an org profile's
    explicit list against (OHE-3753). ``user``-managed listings are excluded
    for the same reason: they resolve against a member's personal secret.
    """
    if profile.agent_kind != 'openhands':
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Organization agent profiles must use the OpenHands agent',
        )
    if profile.mcp_server_refs:
        listings = await OrgMcpServersStore(org_id).list()
        unknown = sorted(
            set(profile.mcp_server_refs) - org_managed_server_names(listings)
        )
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    'Organization agent profiles can only reference '
                    "the organization's organization-managed MCP servers; "
                    'not organization-managed: ' + ', '.join(unknown)
                ),
            )
    if profile.secret_refs:
        store = await OrgSecretsStore.get_instance(org_id)
        shared = {secret.name for secret in await store.list_shared()}
        unknown = sorted(set(profile.secret_refs) - shared)
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    'Organization agent profiles can only reference '
                    'organization-shared secrets; not shared: ' + ', '.join(unknown)
                ),
            )


async def _reject_unknown_sandbox_spec(
    profile: AgentProfile, sandbox_spec_service: SandboxSpecService
) -> None:
    """422 unless the profile's sandbox spec is one this deployment offers.

    Only a save is checked here. A spec that stops resolving after the save
    is refused at conversation launch (422
    ``agent_profile_sandbox_spec_unavailable``) unless the sandbox backend is
    known unable to apply egress groups (``SandboxService.egress_group_support
    is False``), which keeps the earlier warning and fallback to the default;
    see ``resolve_sandbox_spec``. ``POST
    /api/v1/sandboxes/start-with-agent-profile`` refuses it with that 422 on
    every backend, as it always has.
    """
    if profile.sandbox is None:
        return
    spec_id = profile.sandbox.spec_id
    if await sandbox_spec_service.get_sandbox_spec(spec_id) is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Sandbox spec '{spec_id}' is not available on this deployment",
        )


def _reject_unknown_sandbox_grouping_strategy(profile: AgentProfile) -> None:
    """422 unless the profile's grouping strategy is one this deployment knows."""
    strategy = profile.sandbox_grouping_strategy
    if strategy is not None and strategy not in SandboxGroupingStrategy:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Sandbox grouping strategy '{strategy}' is not supported",
        )


def _reject_unknown_sandbox_permission_level(profile: AgentProfile) -> None:
    """422 unless the profile's permission level is one this deployment knows."""
    level = profile.sandbox_permission_level
    if level is not None and level != FULL_ACCESS and level not in ACCESS_LEVELS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Sandbox permission level '{level}' is not supported",
        )


def _reject_unknown_resource_scopes(profile: AgentProfile) -> None:
    """422 unless the profile's secret and MCP server scopes are ones this
    deployment knows: unset, or the organization's as well as the member's."""
    for label, value in (
        ('Secret scope', profile.secret_scope),
        ('MCP server scope', profile.mcp_server_scope),
    ):
        if value is not None and value != PERSONAL_AND_ORGANIZATION:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"{label} '{value}' is not supported",
            )


def _with_canonical_sandbox_grouping_strategy(profile: AgentProfile) -> AgentProfile:
    """The profile with its sandbox option reduced to one of the two.

    A retired sharing strategy is still accepted, because a client that edits
    a profile sends its stored value back, and is saved as ``GROUP_BY_NEWEST``.
    """
    strategy = profile.sandbox_grouping_strategy
    if strategy is None:
        return profile
    canonical = canonical_sandbox_grouping_strategy(SandboxGroupingStrategy(strategy))
    if canonical is None or canonical.value == strategy:
        return profile
    return profile.model_copy(update={'sandbox_grouping_strategy': canonical.value})


def _validate_profile_body(name: str, body: dict[str, Any]) -> AgentProfile:
    try:
        return validate_agent_profile({**body, 'name': name})
    except ValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=safe_validation_error_detail(e),
        ) from e
    except Exception:
        # SkillValidationError / schema errors are client errors, never a
        # 500; stay generic — these messages can embed the input.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Invalid agent profile',
        )


def _save_with_limit(profiles: AgentProfiles, profile: AgentProfile) -> AgentProfile:
    try:
        return save_profile_preserving_identity(
            profiles, profile, max_profiles=MAX_AGENT_PROFILES
        )
    except ProfileLimitExceeded:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f'Agent profile limit reached ({MAX_AGENT_PROFILES}). '
                'Delete a profile before saving a new one.'
            ),
        )

    except FileExistsError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent profile '{profile.name}' already exists",
        )


def _delete_by_name(profiles: AgentProfiles, name: str) -> str | None:
    """Delete ``name`` (idempotent) and return the removed id, if any."""
    # Capture the id (if present) before deleting so the pointer clear still
    # runs; ``profiles.delete`` is itself a no-op when absent.
    deleted_id: str | None = None
    with contextlib.suppress(FileNotFoundError):
        deleted_id = str(profiles.load(name).id)
    profiles.delete(name)
    return deleted_id


def _rename(profiles: AgentProfiles, name: str, new_name: str) -> None:
    try:
        profiles.rename(name, new_name)
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent profile '{name}' not found",
        )
    except FileExistsError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent profile '{new_name}' already exists",
        )


def _sync_member_agent_kind(org: Org, member: OrgMember, profile: AgentProfile) -> None:
    """Keep the member's composed ``agent_kind`` on ``profile``'s kind.

    Activation is pointer-only, so ``agent_settings_diff`` keeps whatever
    onboarding or ``POST /api/v1/settings`` last wrote, and a plain
    ``SaasSettingsStore.load()`` composes ``agent_kind`` from that diff. After
    an ACP onboarding and a switch back to an OpenHands profile,
    ``GET /api/settings``, the managed-key helpers and profile-less launches
    would otherwise still follow ACP (OHE-3851). Only the discriminator is
    written: the profile's settings are still resolved at conversation-start.
    """
    diff = dict(member.agent_settings_diff or {})
    current_kind = (
        diff.get('agent_kind') or OrgStore.get_agent_settings_from_org(org).agent_kind
    )
    if current_kind == profile.agent_kind:
        return
    # Single assignment so SQLAlchemy tracks the JSON column change.
    member.agent_settings_diff = {**diff, 'agent_kind': profile.agent_kind}


# ── Endpoints ────────────────────────────────────────────────────────────────


def _scoped_id(scope: AgentProfileScope, name: str) -> str:
    return f'{scope}:{name}'


def _llm_option(
    *, scope: AgentProfileScope, name: str, summary: dict[str, Any], editable: bool
) -> LaunchLlmProfileOption:
    return LaunchLlmProfileOption(
        id=_scoped_id(scope, name),
        name=name,
        scope=scope,
        editable=editable,
        model=summary.get('model'),
        base_url=summary.get('base_url'),
        api_key_set=bool(summary.get('api_key_set')),
        provider_connection_id=summary.get('provider_connection_id'),
        provider_connection_broken=bool(summary.get('provider_connection_broken')),
    )


def _mcp_type(server: dict[str, Any]) -> str | None:
    value = server.get('type') or server.get('transport')
    return value if isinstance(value, str) else None


@router.get('/launch-options', response_model=AgentProfileLaunchOptionsResponse)
async def get_agent_profile_launch_options(
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
    settings: Settings | None = Depends(get_user_settings),
) -> AgentProfileLaunchOptionsResponse:
    """Return the resources a personal Agent Profile may reference at launch.

    Agent Canvas owns personal Agent Profiles, but those profiles can launch
    with configuration inherited from the organization. This endpoint gives the
    editor the same personal + org view the launch path can resolve, with scope
    tags so inherited resources can be selectable but read-only.
    """
    org, member = await _get_org_and_member(effective_org_id, user_id)
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Organization member not found',
        )

    # SaaS settings already carry the org catalog with its materialized Default.
    launch_llm_profiles = (
        settings.llm_profiles if settings is not None else load_llm_profiles(org)
    )
    llm_profiles = [
        _llm_option(scope='org', name=name, summary=summary, editable=False)
        for summary in launch_llm_profiles.summaries(managed_proxy_url=LITE_LLM_API_URL)
        if isinstance(name := summary.get('name'), str)
    ]

    mcp_servers: list[LaunchMcpServerOption] = []
    for name, server in member_mcp_config(member).items():
        dumped = server.model_dump(mode='json', context={'expose_secrets': False})
        mcp_servers.append(
            LaunchMcpServerOption(
                id=_scoped_id('personal', name),
                name=name,
                scope='personal',
                editable=True,
                type=_mcp_type(dumped),
                managed_by='user',
            )
        )

    org_mcp = load_org_mcp_servers(org)
    connected: set[str] = set()
    if any(takes_member_oauth_state(entry) for entry in org_mcp.values()):
        connected = await OrgMcpServersStore(effective_org_id).member_connected_names(
            UUID(user_id), org_mcp
        )
    for name, entry in org_mcp.items():
        redacted_server = redacted_org_mcp_server(name, entry)
        mcp_servers.append(
            LaunchMcpServerOption(
                id=_scoped_id('org', name),
                name=name,
                scope='org',
                editable=False,
                type=_mcp_type(redacted_server),
                managed_by=entry.managed_by,
                connected=(
                    name in connected if takes_member_oauth_state(entry) else None
                ),
            )
        )

    secrets: list[LaunchSecretOption] = []
    personal_secrets = await (
        await SaasSecretsStore.get_instance(user_id, effective_org_id)
    ).list_personal()
    secrets.extend(
        LaunchSecretOption(
            id=_scoped_id('personal', name),
            name=name,
            scope='personal',
            editable=True,
            description=description,
        )
        for name, description in personal_secrets
    )
    shared_secrets = await (
        await OrgSecretsStore.get_instance(effective_org_id)
    ).list_shared()
    secrets.extend(
        LaunchSecretOption(
            id=_scoped_id('org', secret.name),
            name=secret.name,
            scope='org',
            editable=False,
            description=secret.description,
        )
        for secret in shared_secrets
    )

    return AgentProfileLaunchOptionsResponse(
        llm_profiles=llm_profiles, mcp_servers=mcp_servers, secrets=secrets
    )


@router.get('', response_model=AgentProfileListResponse)
async def list_agent_profiles(
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> AgentProfileListResponse:
    """List agent profiles and the effective active pointer for this member.

    Returns the member's personal profiles followed by the org's shared ones,
    each summary tagged with its ``scope``. When no org-wide active profile is
    available, the member's personal collection gets a seeded ``default``
    profile, but a missing pointer stays missing so conversation launches keep
    using composed org and member settings until the member activates a profile.
    """
    async with _member_agent_profiles_transaction(effective_org_id, user_id) as (
        _session,
        org,
        member,
        personal,
    ):
        profiles = load_agent_profiles(org)
        active_id = _ensure_personal_default_agent_profile(org, member, personal)
        personal_summaries = personal.list_summaries()
        org_summaries = profiles.list_summaries()

    return AgentProfileListResponse(
        profiles=[
            *(AgentProfileInfo(**s, scope='personal') for s in personal_summaries),
            *(AgentProfileInfo(**s, scope='org') for s in org_summaries),
        ],
        active_agent_profile_id=active_id,
        org_default_agent_profile_id=profiles.active,
    )


@router.get('/{name}', response_model=AgentProfileDetailResponse)
async def get_agent_profile(
    name: ProfileName,
    scope: OptionalScopeQuery = None,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> AgentProfileDetailResponse:
    """Get a stored profile — secret-free at rest, nothing to mask.

    Unlike the LLM-profile GET in ``org_profiles``, there is no
    ``X-Expose-Secrets`` handling here at all: the profile carries only
    references (``llm_profile_ref``, ``mcp_server_refs``) and a
    ``disabled_skills`` deny-list of names.
    """
    org, member = await _get_org_and_member(effective_org_id, user_id)
    profile, found_scope = _load_named_profile(scope, org, member, name)
    return AgentProfileDetailResponse(name=name, profile=profile, scope=found_scope)


@router.post(
    '/{name}',
    response_model=AgentProfileMutationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
)
async def save_agent_profile(
    name: ProfileName,
    body: dict[str, Any],
    scope: ScopeQuery = 'org',
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_scoped_write_permission()),
    sandbox_spec_service: SandboxSpecService = sandbox_spec_service_dependency,
) -> AgentProfileMutationResponse:
    """Create or update an agent profile under ``name`` (path name is authoritative).

    Server-managed id/revision: overwrite keeps the namesake's id and bumps
    revision; create mints a fresh id (``save_profile_preserving_identity``).
    Returns 422 on invalid payloads (secret-safe detail) and, for ``scope=org``,
    on a profile that breaks the org-scope constraints (ACP kind, MCP server
    references, secrets that are not org-shared). 409 when creating a new
    profile would exceed ``MAX_AGENT_PROFILES`` (per collection) or when the
    other side already owns ``name`` (the org collection for a personal save; a
    member's personal collection for an org save). 422 when ``sandbox.spec_id``
    names a sandbox spec this deployment does not offer, or when
    ``sandbox_grouping_strategy`` is not a ``SandboxGroupingStrategy`` value, or
    when ``sandbox_permission_level`` is neither ``full_access`` nor an access
    level, or when ``secret_scope`` or ``mcp_server_scope`` is set to anything
    but ``personal_and_organization``. A retired sharing strategy is saved as
    ``GROUP_BY_NEWEST``.
    """
    # Validation needs no row lock, and the secret-name lookup opens its own
    # session, so both run before the collection is locked.
    profile = _validate_profile_body(name, body)
    await _reject_unknown_sandbox_spec(profile, sandbox_spec_service)
    _reject_unknown_sandbox_grouping_strategy(profile)
    _reject_unknown_sandbox_permission_level(profile)
    _reject_unknown_resource_scopes(profile)
    profile = _with_canonical_sandbox_grouping_strategy(profile)
    if scope == 'org':
        await _enforce_org_profile_constraints(profile, effective_org_id)
    async with _scoped_transaction(scope, effective_org_id, user_id) as (
        session,
        org,
        member,
        profiles,
    ):
        if scope == 'personal':
            _reject_org_owned_name(org, profiles, name)
        elif not _name_exists(profiles, name):
            await _reject_member_owned_name(session, effective_org_id, name)
        saved = _save_with_limit(profiles, profile)
        # An overwrite keeps the id, so editing the active personal profile can
        # change its kind without touching the pointer. Org profiles are
        # OpenHands-only (``_enforce_org_profile_constraints``), so no org hook.
        if member is not None and member.active_agent_profile_id == str(saved.id):
            _sync_member_agent_kind(org, member, saved)

    logger.info("Saved %s agent profile '%s' for org %s", scope, name, effective_org_id)
    return AgentProfileMutationResponse(
        name=name, message=f"Agent profile '{name}' saved"
    )


@router.delete(
    '/{name}',
    response_model=AgentProfileMutationResponse,
    dependencies=[Depends(reject_service_account)],
)
async def delete_agent_profile(
    name: ProfileName,
    scope: ScopeQuery = 'org',
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_scoped_write_permission()),
) -> AgentProfileMutationResponse:
    """Delete a profile (idempotent).

    ``scope=org`` clears every org member's pointer to it and, when it was the
    organization default, the default too; ``scope=personal``
    removes it from the acting member's collection and clears only their own
    pointer. A missing name resolves 200, matching the ts-client
    ``AgentProfilesClient`` contract and the local agent-server
    ``delete_profile`` (canvas's delete mutation has no 404 branch).
    """
    async with _scoped_transaction(scope, effective_org_id, user_id) as (
        session,
        org,
        member,
        profiles,
    ):
        deleted_id = _delete_by_name(profiles, name)
        deleted_active_profile = False
        if deleted_id is None:
            pass
        elif member is not None:
            # Personal: only the owner can point at it.
            deleted_active_profile = member.active_agent_profile_id == deleted_id
            if deleted_active_profile:
                member.active_agent_profile_id = None
        else:
            # Clear the pointer for every member who had this profile active,
            # not just the acting member — activation is per-member, so any
            # other member could be pointing at the now-deleted id.
            await session.execute(
                update(OrgMember)
                .where(
                    OrgMember.org_id == effective_org_id,
                    OrgMember.active_agent_profile_id == deleted_id,
                )
                .values(active_agent_profile_id=None)
            )
        if member is not None and (name == SEED_PROFILE_NAME or deleted_active_profile):
            _ensure_personal_default_agent_profile(org, member, profiles)

    logger.info(
        "Deleted %s agent profile '%s' for org %s", scope, name, effective_org_id
    )
    return AgentProfileMutationResponse(
        name=name, message=f"Agent profile '{name}' deleted"
    )


@router.post(
    '/{name}/rename',
    response_model=AgentProfileMutationResponse,
    dependencies=[Depends(reject_service_account)],
)
async def rename_agent_profile(
    name: ProfileName,
    request: RenameAgentProfileRequest = Body(...),
    scope: ScopeQuery = 'org',
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_scoped_write_permission()),
) -> AgentProfileMutationResponse:
    """Rename a profile atomically.

    The stable id is preserved, so active pointers (keyed on id) survive
    untouched. The new name must not be owned by the other side either (409):
    the org collection for ``scope=personal``, any member's personal collection
    for ``scope=org``.
    """
    async with _scoped_transaction(scope, effective_org_id, user_id) as (
        session,
        org,
        _member,
        profiles,
    ):
        # 404 for a missing source before any 409 about the target.
        if not _name_exists(profiles, name):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Agent profile '{name}' not found",
            )
        if scope == 'personal':
            _reject_org_owned_name(org, profiles, request.new_name)
        else:
            await _reject_member_owned_name(session, effective_org_id, request.new_name)
        _rename(profiles, name, request.new_name)

    return AgentProfileMutationResponse(
        name=request.new_name,
        message=f"Agent profile renamed from '{name}' to '{request.new_name}'",
    )


@router.post(
    '/{profile_id}/activate',
    response_model=ActivateAgentProfileResponse,
    dependencies=[Depends(reject_service_account)],
)
async def activate_agent_profile(
    profile_id: ProfileId,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> ActivateAgentProfileResponse:
    """Activate a profile for the calling member — pointer only.

    Writes the per-member ``OrgMember.active_agent_profile_id`` (no
    ``agent_settings`` materialization; neither collection is touched — the
    transaction helper skips the write-back when nothing mutated; #15044 §3)
    and keeps the member's composed ``agent_kind`` on the profile's kind
    (``_sync_member_agent_kind``). The id may belong to the member's personal
    collection or the org's. Member-facing, so it requires only
    ``VIEW_ORG_SETTINGS`` (each member picks their own active profile). 404 if
    no stored profile has that id.
    """
    not_found = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Agent profile with id '{profile_id}' not found",
    )
    org, member = await _get_org_and_member(effective_org_id, user_id)
    # Lock the row that owns the id, so a concurrent delete of that profile
    # (which clears pointers under the same lock) serializes with this write.
    if profile_id in _scoped_collection('personal', org, member).profiles:
        async with _member_agent_profiles_transaction(effective_org_id, user_id) as (
            _session,
            _org,
            locked_member,
            personal,
        ):
            if profile_id not in personal.profiles:
                raise not_found
            locked_member.active_agent_profile_id = profile_id
            _sync_member_agent_kind(org, locked_member, personal.profiles[profile_id])
    else:
        async with _agent_profiles_transaction(effective_org_id, user_id) as (
            session,
            _org,
            profiles,
        ):
            if profile_id not in profiles.profiles:
                raise not_found
            member_row = await _get_member(session, effective_org_id, user_id)
            if member_row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail='Organization membership not found',
                )
            member_row.active_agent_profile_id = profile_id
            _sync_member_agent_kind(org, member_row, profiles.profiles[profile_id])

    logger.info(
        "Activated agent profile id '%s' for member in org %s",
        profile_id,
        effective_org_id,
    )
    return ActivateAgentProfileResponse(
        id=profile_id, message=f"Agent profile '{profile_id}' activated"
    )


@router.post(
    '/{profile_id}/deactivate',
    response_model=DeactivateAgentProfileResponse,
    dependencies=[Depends(reject_service_account)],
)
async def deactivate_agent_profile(
    profile_id: ProfileId,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> DeactivateAgentProfileResponse:
    """Clear the calling member's default when it points at ``profile_id``.

    The pointer-only counterpart of ``activate``: writes
    ``OrgMember.active_agent_profile_id`` back to ``None`` and touches neither
    collection, so the member's next conversation starts on the composed org
    and member settings. Idempotent when nothing is active (a repeated click
    after success); 409 when the member's default is a different profile, so a
    stale page cannot clear a choice made elsewhere.
    """
    async with _member_agent_profiles_transaction(effective_org_id, user_id) as (
        _session,
        _org,
        locked_member,
        _personal,
    ):
        current = locked_member.active_agent_profile_id
        if current is not None and current != profile_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Agent profile with id '{profile_id}' is not the active profile"
                ),
            )
        locked_member.active_agent_profile_id = None

    logger.info(
        "Deactivated agent profile id '%s' for member in org %s",
        profile_id,
        effective_org_id,
    )
    return DeactivateAgentProfileResponse(
        id=profile_id, message=f"Agent profile '{profile_id}' deactivated"
    )


@router.post(
    '/{profile_id}/org-default',
    response_model=OrgDefaultAgentProfileResponse,
    dependencies=[Depends(reject_service_account)],
)
async def set_org_default_agent_profile(
    profile_id: ProfileId,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> OrgDefaultAgentProfileResponse:
    """Make an organization profile the default for members without their own.

    Pointer only (``org.agent_profiles.active``): the profile is resolved at
    conversation-start like any other. Admin-only (``EDIT_ORG_SETTINGS``). 404
    unless ``profile_id`` is an organization profile; a personal profile can
    never be the default. Legacy organization ACP profiles return 422, matching
    the OpenHands-only organization editor.
    """
    async with _agent_profiles_transaction(effective_org_id, user_id) as (
        _session,
        _org,
        profiles,
    ):
        if profile_id not in profiles.profiles:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Organization agent profile with id '{profile_id}' not found",
            )
        if profiles.profiles[profile_id].agent_kind != 'openhands':
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='Organization defaults require an OpenHands agent profile',
            )
        profiles.active = profile_id

    logger.info(
        "Set organization default agent profile '%s' for org %s",
        profile_id,
        effective_org_id,
    )
    return OrgDefaultAgentProfileResponse(
        org_default_agent_profile_id=profile_id,
        message=f"Agent profile '{profile_id}' is the organization default",
    )


@router.delete(
    '/{profile_id}/org-default',
    response_model=OrgDefaultAgentProfileResponse,
    dependencies=[Depends(reject_service_account)],
)
async def clear_org_default_agent_profile(
    profile_id: ProfileId,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> OrgDefaultAgentProfileResponse:
    """Clear the organization default when it is ``profile_id``.

    Members without their own selection then launch without a profile.
    Idempotent when no default is set; 409 when the default is a different
    profile, so a stale page cannot clear a choice made elsewhere.
    """
    async with _agent_profiles_transaction(effective_org_id, user_id) as (
        _session,
        _org,
        profiles,
    ):
        if profiles.active is not None and profiles.active != profile_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Agent profile with id '{profile_id}' is not the "
                    'organization default'
                ),
            )
        profiles.active = None

    logger.info(
        "Cleared organization default agent profile '%s' for org %s",
        profile_id,
        effective_org_id,
    )
    return OrgDefaultAgentProfileResponse(
        org_default_agent_profile_id=None,
        message='Organization default agent profile cleared',
    )


@router.post('/{name}/materialize', response_model=AgentProfileDiagnostics)
async def materialize_agent_profile(
    name: ProfileName,
    scope: OptionalScopeQuery = None,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> AgentProfileDiagnostics:
    """Dry-run resolve a profile's LLM/MCP references into a diagnostics report.

    Dangling refs are reported in the body (``valid=False``), not raised; the
    only error status is 404 (unknown profile name). ``resolved_settings`` is
    redacted. Delegates entirely to ``resolve_agent_profile_dry_run``.
    """
    org, member = await _get_org_and_member(effective_org_id, user_id)
    profile, found_scope = _load_named_profile(scope, org, member, name)

    if member is not None and uses_personal_only(
        found_scope, profile.mcp_server_refs, profile.mcp_server_scope
    ):
        # The launch leaves the organization's listings out of this profile,
        # so the preview does too (OHE-3842).
        mcp_config = member_mcp_config(member)
    else:
        mcp_config = launch_mcp_config(org, member)
    async with a_session_maker() as session:
        model_name = await get_openhands_default_model_name(session)
    stores = org_launch_stores(
        org,
        mcp_config,
        llm_profiles=materialize_default_llm_profile(
            load_llm_profiles(org), model_name
        ),
        fallback_api_key=member.llm_api_key if member is not None else None,
    )

    try:
        return preview_launch(
            profile,
            stores,
            LaunchRuntime(
                browser_available=True, acp_skill_sourcing='openhands_managed'
            ),
            check_usable=False,
        )
    except Exception as exc:
        # The dry-run is contractually total, but SDK contract drift (e.g. a
        # new required kwarg raising TypeError) must surface as an invalid
        # diagnostics report, not a 500.
        logger.warning(
            "Agent profile dry-run resolve failed for '%s' in org %s: %s",
            name,
            effective_org_id,
            type(exc).__name__,
        )
        return AgentProfileDiagnostics(
            agent_kind=profile.agent_kind,
            valid=False,
            errors=[
                'The profile could not be resolved; repair its configuration or retry.'
            ],
        )
