"""Organization LLM profiles router.

Provides CRUD operations for org-level LLM profiles. Profiles are stored on
the organization and can be activated by members.

Permission model:
- CRUD (create, update, delete, rename): Requires EDIT_ORG_SETTINGS (owner/admin)
- Activate: Requires EDIT_ORG_SETTINGS — the handler also writes the org-wide
  ``profiles.active`` marker, so the permission must match the bigger of the
  two side effects rather than the per-member one.
"""

import contextlib
from typing import Any, AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.settings.llm_profiles import (
    LLMProfiles,
    ProfileAlreadyExistsError,
    ProfileLimitExceededError,
    ProfileNotFoundError,
    StrictLLM,
)
from openhands.app_server.settings.provider_connections import (
    ProviderConnectionNotFoundError,
)
from openhands.app_server.settings.settings_models import (
    _load_persisted_agent_settings,
    agent_llm,
)
from openhands.app_server.utils.llm import MASKED_API_KEY
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.llm import LLM
from openhands.sdk.profiles import (
    ProfileReferenced,
    cascade_rename,
    delete_llm_profile,
    find_referrers,
    rename_llm_profile,
)
from openhands.sdk.profiles.agent_profile_store import PROFILE_NAME_PATTERN
from server import constants
from server.constants import LITE_LLM_API_URL, canonicalize_bundled_proxy_llm
from server.routes.org_models import OrgNotFoundError
from server.routes.org_provider_connections import _load_connections
from server.verified_models.default_profile import (
    DEFAULT_LLM_PROFILE_NAME,
    get_openhands_default_model_name,
    materialize_default_llm_profile,
)
from storage.agent_profile_resolution import (
    OrgLLMProfileMutator,
    load_agent_profiles,
    load_member_agent_profiles,
    load_meta_profiles,
)
from storage.database import a_session_maker
from storage.org import Org
from storage.org_member import OrgMember
from storage.org_service import OrgService
from storage.org_store import OrgStore
from storage.saas_settings_store import managed_llm_key_config_from_model

from ..auth.authorization import Permission, require_permission

router = APIRouter(tags=['Organization Profiles'])


# ── Request/Response Models ────────────────────────────────────────────────


class ProfileInfo(BaseModel):
    """Summary info for a profile (no secrets)."""

    name: str
    model: str | None
    base_url: str | None
    api_key_set: bool
    provider_connection_id: str | None = None


class ProfileListResponse(BaseModel):
    """Response for listing profiles."""

    profiles: list[ProfileInfo]
    active_profile: str | None


class ProfileDetailResponse(BaseModel):
    """Response for getting a single profile's details."""

    name: str
    llm: dict[str, Any]


class ProfileMutationResponse(BaseModel):
    """Response for profile mutations (save, delete, rename)."""

    name: str
    message: str


class ActivateProfileResponse(BaseModel):
    """Response for activating a profile."""

    name: str
    message: str
    llm: dict[str, Any]


class SaveProfileRequest(BaseModel):
    """Request body for saving a profile."""

    include_secrets: bool = True
    llm: StrictLLM | None = None
    # Set when the caller has no new key (UI key field left blank), so an
    # existing profile's stored key survives instead of the snapshotted one.
    preserve_existing_api_key: bool = False
    # Set by the org LLM editor, which patches the visible settings and then
    # snapshots them into the profile without sending an explicit LLM body.
    # Keep the profile's own fields the editor omits while its destination is
    # unchanged. The request name is retained for existing editor builds.
    preserve_existing_extra_headers: bool = False


class RenameProfileRequest(BaseModel):
    """Request body for renaming a profile.

    ``new_name`` is constrained to ``PROFILE_NAME_PATTERN`` because
    ``rename_llm_profile`` (the SDK FK-cascade helper backing this endpoint)
    validates the new name against that same pattern before renaming and
    repointing any referencing Agent Profiles — a name outside it always 422s
    there. Declaring the constraint here makes the schema honest and gives a
    field-level 422 instead of one raised deep inside the handler. ``save``
    (create/update) is intentionally left permissive: it never calls the FK
    helper, so it has no such requirement.
    """

    new_name: str = Field(
        ..., min_length=1, max_length=64, pattern=PROFILE_NAME_PATTERN
    )


# ── Helper Functions ────────────────────────────────────────────────────────


async def _load_profiles_with_live_default(
    org: Org, session: AsyncSession | None = None
) -> LLMProfiles:
    profiles = _load_profiles(org)
    if session is None:
        async with a_session_maker() as live_session:
            model_name = await get_openhands_default_model_name(live_session)
    else:
        model_name = await get_openhands_default_model_name(session)
    return materialize_default_llm_profile(profiles, model_name)


def _resolve_provider_connection(org: Org, llm: LLM) -> LLM:
    """Apply a referenced provider connection's credentials to ``llm``.

    Read-at-use resolution at the single activation choke point, with the
    shared rule (``ProviderConnections.apply``, strict):

    - no ``provider_connection_id`` -> unchanged (byte-identical old path).
    - connection found -> its ``api_key`` / ``base_url`` win (``base_url`` is
      applied as-is, including ``None``).
    - connection missing -> 422, a resolvable config problem (recreate the
      connection or edit the profile).

    The resolved key is then snapshotted into the member's active settings by
    the caller. Rotating a shared key therefore takes effect the next time a
    linked profile is activated — it is not pushed retroactively.
    """
    try:
        return _load_connections(org).apply(llm, strict=True)
    except ProviderConnectionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.profile_detail,
        ) from exc


def _llm_destination(llm: LLM) -> tuple[str, str | None, str | None, str | None]:
    """Identify the provider destination before carrying over private settings."""
    provider = llm.model.split('/', 1)[0]
    base_url = (llm.base_url or '').strip().rstrip('/') or None
    bedrock_endpoint = (llm.aws_bedrock_runtime_endpoint or '').strip().rstrip(
        '/'
    ) or None
    return provider, base_url, llm.provider_connection_id or None, bedrock_endpoint


def _load_profiles(org: Org) -> LLMProfiles:
    """Load LLMProfiles from org row, defaulting to empty if not set."""
    if org.llm_profiles is None:
        return LLMProfiles()
    data = dict(org.llm_profiles)
    raw_profiles = data.get('profiles')
    if isinstance(raw_profiles, dict):
        data['profiles'] = {
            name: canonicalize_bundled_proxy_llm(prof)
            if isinstance(prof, dict)
            else prof
            for name, prof in raw_profiles.items()
        }
    try:
        return LLMProfiles.model_validate(data)
    except ValidationError as exc:
        # Schema drift / partially-invalid stored profiles: degrade to empty
        # rather than 500-ing. Other exceptions (DB decrypt failures, etc.)
        # bubble up so they're surfaced instead of silently masked.
        logger.warning('Failed to load org profiles for %s: %s', org.id, exc)
        return LLMProfiles()


async def _get_org(org_id: UUID, user_id: str) -> Org:
    """Get org, raising 404 if not found."""
    try:
        return await OrgService.get_org_by_id(org_id=org_id, user_id=user_id)
    except OrgNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@contextlib.asynccontextmanager
async def _org_profiles_transaction(
    org_id: UUID, user_id: str
) -> AsyncIterator[tuple[AsyncSession, Org, LLMProfiles]]:
    """Yield ``(session, org, profiles)`` for a single locked mutation.

    Wraps read → mutate → write in one session with ``SELECT ... FOR UPDATE``
    so concurrent profile mutations serialize at the database level instead
    of racing on the ``llm_profiles`` column (last-writer-wins would silently
    drop the loser's changes). The caller mutates ``profiles`` in place; on
    normal exit the helper serializes it back onto the org row and commits.
    Exceptions skip the commit, so partial state never lands — useful for
    multi-write endpoints like activate that also update ``OrgMember``.
    """
    # Membership/access check (perms are enforced by the route's Depends; this
    # is the same org-membership check the read endpoints do via _get_org).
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
        profiles = _load_profiles(org)
        yield session, org, profiles
        org.llm_profiles = profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        await session.commit()


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get('/{org_id}/profiles', response_model=ProfileListResponse)
async def list_profiles(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> ProfileListResponse:
    """List all LLM profiles for this organization."""
    org = await _get_org(org_id, user_id)
    profiles = await _load_profiles_with_live_default(org)
    return ProfileListResponse(
        profiles=[
            ProfileInfo(**p)
            for p in profiles.summaries(managed_proxy_url=LITE_LLM_API_URL)
        ],
        active_profile=profiles.active,
    )


@router.get('/{org_id}/profiles/{name}', response_model=ProfileDetailResponse)
async def get_profile(
    org_id: UUID,
    name: str = Path(..., min_length=1),
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> ProfileDetailResponse:
    """Get details of a specific profile."""
    org = await _get_org(org_id, user_id)
    profiles = await _load_profiles_with_live_default(org)
    llm = profiles.get(name)
    if llm is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{name}' not found",
        )
    return ProfileDetailResponse(
        name=name,
        llm=llm.model_dump(mode='json', context={'expose_secrets': False}),
    )


@router.post('/{org_id}/profiles/{name}', response_model=ProfileMutationResponse)
async def save_profile(
    org_id: UUID,
    name: str = Path(..., min_length=1, max_length=100),
    request: SaveProfileRequest = SaveProfileRequest(),  # noqa: B008
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ProfileMutationResponse:
    """Create or update an LLM profile.

    If ``llm`` is omitted, saves a copy of the current org LLM defaults.
    """
    async with _org_profiles_transaction(org_id, user_id) as (_session, org, profiles):
        existing = profiles.get(name)
        llm: LLM
        if request.llm is not None:
            llm = request.llm
            # Preserve the stored api_key when an update omits it (e.g. a
            # round-tripped GET response) — mirrors the personal profiles route.
            if llm.api_key is None and existing is not None:
                if existing.api_key is not None:
                    llm = llm.model_copy(update={'api_key': existing.api_key})
        else:
            # Snapshot current org LLM settings. Route through the persisted
            # loader so legacy/canonical ``agent_kind`` discriminator values
            # ('llm' vs 'openhands') both validate.
            org_llm = agent_llm(_load_persisted_agent_settings(org.agent_settings))
            if org_llm is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='ACP agents have no LLM settings to save as a profile',
                )
            llm = org_llm
        if request.preserve_existing_api_key and existing is not None:
            # Caller has no new key: keep the profile's stored key (even "no
            # key") instead of the snapshotted one.
            llm = llm.model_copy(update={'api_key': existing.api_key})
        if llm.provider_connection_id:
            # Catch a typo when the link is set or changed. Keeping a link that
            # is already stored stays allowed, so a profile whose connection
            # went missing can still be edited (the UI shows it to unlink).
            relinked = existing is None or (
                existing.provider_connection_id != llm.provider_connection_id
            )
            if relinked and not _load_connections(org).has(llm.provider_connection_id):
                error = ProviderConnectionNotFoundError(llm.provider_connection_id)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        error.org_default_detail
                        if request.llm is None
                        else error.profile_detail
                    ),
                )
            # A linked profile reads its credentials from the connection at
            # activation/load time. Never keep an inline key or base_url
            # underneath the link: a stale key would resurface silently on
            # unlink and misreport ``api_key_set`` (mirrors the SDK
            # ``LLMProfileStore.save``).
            llm = llm.model_copy(update={'api_key': None, 'base_url': None})
        if (
            name == DEFAULT_LLM_PROFILE_NAME
            and constants.uses_bundled_litellm_proxy()
            and llm.model.startswith('openhands/')
            and not llm.base_url
            and not getattr(llm, 'provider_connection_id', None)
        ):
            # An explicit save is a concrete choice, even when Canvas omits the URL.
            llm = llm.model_copy(update={'base_url': constants.LITE_LLM_API_URL})
        include_secrets = request.include_secrets and (
            managed_llm_key_config_from_model(
                llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
            )
            is None
        )
        if (
            request.preserve_existing_extra_headers
            and request.llm is None
            and existing is not None
            and _llm_destination(existing) == _llm_destination(llm)
        ):
            # These fields are excluded from the org form. Keep the values
            # (including empty values) from the profile being edited. Apply
            # include_secrets here too: the profile store only strips api_key.
            llm = llm.model_copy(
                update={
                    'extra_headers': existing.extra_headers,
                    'litellm_extra_body': existing.litellm_extra_body,
                    'capability_overrides': existing.capability_overrides,
                    'aws_access_key_id': (
                        existing.aws_access_key_id if include_secrets else None
                    ),
                    'aws_secret_access_key': (
                        existing.aws_secret_access_key if include_secrets else None
                    ),
                    'aws_session_token': (
                        existing.aws_session_token if include_secrets else None
                    ),
                    'auth_type': existing.auth_type,
                    'subscription_vendor': existing.subscription_vendor,
                }
            )
        try:
            profiles.save(name, llm, include_secrets=include_secrets)
        except ProfileLimitExceededError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    return ProfileMutationResponse(name=name, message=f"Profile '{name}' saved")


@router.delete('/{org_id}/profiles/{name}', response_model=ProfileMutationResponse)
async def delete_profile(
    org_id: UUID,
    name: str = Path(..., min_length=1),
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ProfileMutationResponse:
    """Delete an LLM profile.

    Blocked with 409 if any of the org's Agent Profiles still reference this LLM
    profile by ``llm_profile_ref`` (the SDK ``find_referrers`` FK guard), or if
    a Model Router names it as classifier or class target — all collections
    live on the same org row, so the ``SELECT ... FOR UPDATE`` lock makes the
    referrer checks and the delete atomic. Members' personal Agent Profiles
    (``org_member.agent_profiles``) that reference it are moved, under their
    row locks, to the organization's default LLM profile, since an admin cannot
    see or repoint their profiles. With no other default to move them to, the
    delete is refused with 409.
    """
    async with _org_profiles_transaction(org_id, user_id) as (
        session,
        org,
        profiles,
    ):
        if not profiles.has(name):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile '{name}' not found",
            )
        members_with_profiles = (
            (
                await session.execute(
                    select(OrgMember)
                    .where(
                        OrgMember.org_id == org_id,
                        OrgMember.agent_profiles.is_not(None),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        referencing = []
        for member in members_with_profiles:
            personal = load_member_agent_profiles(member)
            referrers = find_referrers(personal, name)
            if referrers:
                referencing.append((member, personal, referrers))
        if referencing:
            # A reference to a deleted LLM profile fails the member's launch,
            # so move these to the default the org has once this one is gone
            # (the live ``Default`` included).
            remaining = profiles.model_copy(deep=True)
            remaining.delete(name)
            default_ref = materialize_default_llm_profile(
                remaining, await get_openhands_default_model_name(session)
            ).active
            if default_ref is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"LLM profile '{name}' is used by the personal agent "
                        f'profiles of {len(referencing)} member(s), and there '
                        'is no other default LLM profile to move them to. Set '
                        'another LLM profile as the default first.'
                    ),
                )
            for member, personal, referrers in referencing:
                for referrer in referrers:
                    personal.set_llm_profile_ref(referrer, default_ref, old_ref=name)
                member.agent_profiles = personal.model_dump(
                    mode='json', context={'expose_secrets': True}
                )
        # Same FK guard for the org's Model Routers (classifier / class
        # targets name LLM profiles). Only while the feature is on: a hidden
        # router must not block a visible action.
        if constants.is_model_router_enabled():
            router_referrers = load_meta_profiles(org).llm_profile_referrers(name)
            if router_referrers:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"LLM profile '{name}' is still referenced by Model "
                        f'Router(s): {", ".join(router_referrers)}'
                    ),
                )
        agent_profiles = load_agent_profiles(org)
        try:
            delete_llm_profile(agent_profiles, OrgLLMProfileMutator(profiles), name)
        except ProfileReferenced as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        await session.execute(
            update(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.title_llm_profile == name,
            )
            .values(title_llm_profile=None)
        )

    return ProfileMutationResponse(name=name, message=f"Profile '{name}' deleted")


@router.post(
    '/{org_id}/profiles/{name}/activate', response_model=ActivateProfileResponse
)
async def activate_profile(
    org_id: UUID,
    name: str = Path(..., min_length=1),
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ActivateProfileResponse:
    """Activate a profile for the current user.

    Two side effects: updates the org-wide ``profiles.active`` marker and
    writes the profile's LLM into the calling member's
    ``agent_settings_diff``. Both writes share a single transaction so a
    failure in the second can't leave the org marker advanced without the
    member's settings catching up. Because the first effect is org-level
    state, this requires ``EDIT_ORG_SETTINGS`` — matching the CRUD endpoints
    rather than the read-only listing. For personal orgs the owner has the
    permission natively; for team orgs this scopes "set org default profile"
    to admins.
    """
    async with _org_profiles_transaction(org_id, user_id) as (
        session,
        _org,
        profiles,
    ):
        resolved = materialize_default_llm_profile(
            profiles.model_copy(deep=True),
            await get_openhands_default_model_name(session),
        )

        llm = resolved.get(name)
        if llm is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile '{name}' not found",
            )
        # Resolve a linked provider connection into concrete credentials before
        # the key is masked/snapshotted below. No-op for unlinked profiles.
        llm = _resolve_provider_connection(_org, llm)
        if name not in profiles.profiles:
            # Persist the logical Default, not the deployment route resolved above.
            profiles.profiles[name] = LLM(model='openhands/default')
        profiles.active = name

        # Same session as the org write so both side-effects commit atomically.
        # Cast ``user_id``: the column is a real uuid, so bind a UUID.
        member_result = await session.execute(
            select(OrgMember).filter(
                OrgMember.org_id == org_id, OrgMember.user_id == UUID(user_id)
            )
        )
        member = member_result.scalars().first()
        if member is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Organization membership not found',
            )
        # Apply the profile to the calling member. The profile's raw api_key
        # must never land in ``agent_settings_diff`` (a plain, unencrypted JSON
        # column): mask it there and lift the real value into the encrypted
        # ``_llm_api_key`` column, mirroring the main settings path
        # (OrgUpdate._lift_and_mask_llm_api_key / SaasSettingsStore.store). The
        # effective api_key is resolved from ``_llm_api_key`` /
        # ``has_custom_llm_api_key`` at load time, not from the diff — so a
        # profile's key only takes effect if written there.
        llm_dump = llm.model_dump(mode='json', context={'expose_secrets': True})
        profile_api_key = llm_dump.get('api_key')
        # A profile linked to a provider connection is BYOK by construction
        # (``_resolve_provider_connection`` above applied the connection's
        # user-owned key), so the classifier returns None for it. Passing the
        # id through keeps this consistent with ``SaasSettingsStore.store()``,
        # which re-classifies on every later save (#559).
        provider_connection_id = llm_dump.get('provider_connection_id')
        if profile_api_key and profile_api_key != MASKED_API_KEY:
            llm_dump['api_key'] = MASKED_API_KEY
            # Reuse the canonical managed-key detector (same as store()) so a
            # managed model carrying an all-hands.dev proxy URL isn't
            # misclassified as BYOR.
            uses_managed_llm_key = (
                managed_llm_key_config_from_model(
                    llm_dump.get('model'),
                    llm_dump.get('base_url'),
                    provider_connection_id,
                )
                is not None
            )
            member.llm_api_key = profile_api_key
            member.has_custom_llm_api_key = not uses_managed_llm_key
        else:
            # Keyless (typically managed) profile: flip the custom-key flag
            # off. If the member previously held a BYOR key it still sits in
            # the shared _llm_api_key slot, so force-rotate a managed key in
            # place rather than letting the reuse fast-path hand the stale
            # key back (#421).
            had_custom_key = member.has_custom_llm_api_key
            member.has_custom_llm_api_key = False
            if (
                managed_llm_key_config_from_model(
                    llm_dump.get('model'),
                    llm_dump.get('base_url'),
                    provider_connection_id,
                )
                is not None
            ):
                await OrgStore._ensure_managed_llm_key_for_user(
                    session, _org, str(user_id), force=had_custom_key, llm=llm
                )

        member_diff = dict(member.agent_settings_diff or {})
        member_diff['llm'] = llm_dump
        member.agent_settings_diff = member_diff

    return ActivateProfileResponse(
        name=name,
        message=f"Profile '{name}' activated",
        llm=llm.model_dump(mode='json', context={'expose_secrets': False}),
    )


@router.post('/{org_id}/profiles/{name}/rename', response_model=ProfileMutationResponse)
async def rename_profile(
    org_id: UUID,
    name: str = Path(..., min_length=1),
    request: RenameProfileRequest = Body(...),
    user_id: str = Depends(require_permission(Permission.EDIT_ORG_SETTINGS)),
) -> ProfileMutationResponse:
    """Rename an LLM profile, cascading the rename to any Agent Profiles that.

    reference it.

    The SDK ``rename_llm_profile`` renames the LLM profile and repoints every
    ``agent_profiles.*.llm_profile_ref == name`` to ``new_name`` under the org
    row lock, so a referencing Agent Profile never dangles. Both collections are
    written back in the same transaction, and every member's personal Agent
    Profiles (``org_member.agent_profiles``) are repointed the same way.
    """
    async with _org_profiles_transaction(org_id, user_id) as (
        session,
        org,
        profiles,
    ):
        agent_profiles = load_agent_profiles(org)
        # Loading is best-effort (invalid entries are dropped), so only write
        # the collection back when the cascade actually repointed a ref — an
        # unconditional write-back would erase a stored profile that merely
        # failed to parse.
        before = agent_profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        try:
            rename_llm_profile(
                agent_profiles,
                OrgLLMProfileMutator(profiles),
                name,
                request.new_name,
            )
        except ProfileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ProfileAlreadyExistsError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        except ValueError as exc:
            # rename_llm_profile validates new_name against PROFILE_NAME_PATTERN.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        # The cascade may have repointed agent-profile refs — persist them too.
        after = agent_profiles.model_dump(mode='json', context={'expose_secrets': True})
        if after != before:
            org.agent_profiles = after
        # Personal Agent Profiles reference org LLM profiles by name too.
        members = (
            (
                await session.execute(
                    select(OrgMember)
                    .where(
                        OrgMember.org_id == org_id,
                        OrgMember.agent_profiles.is_not(None),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for member in members:
            personal = load_member_agent_profiles(member)
            personal_before = personal.model_dump(
                mode='json', context={'expose_secrets': True}
            )
            cascade_rename(personal, name, request.new_name)
            personal_after = personal.model_dump(
                mode='json', context={'expose_secrets': True}
            )
            if personal_after != personal_before:
                member.agent_profiles = personal_after
        # Model Routers name LLM profiles too (classifier / class targets);
        # repoint them under the same lock so no router dangles after a rename.
        routers = load_meta_profiles(org)
        routers_changed = False
        for config in routers.profiles.values():
            if config.classifier_model == name:
                config.classifier_model = request.new_name
                routers_changed = True
            for item in config.classes:
                if item.model == name:
                    item.model = request.new_name
                    routers_changed = True
        if routers_changed:
            org.meta_profiles = routers.model_dump(mode='json')
        await session.execute(
            update(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.title_llm_profile == name,
            )
            .values(title_llm_profile=request.new_name)
        )

    return ProfileMutationResponse(
        name=request.new_name,
        message=f"Profile renamed from '{name}' to '{request.new_name}'",
    )
