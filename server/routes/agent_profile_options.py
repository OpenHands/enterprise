from __future__ import annotations

import contextlib
from typing import Any, AsyncIterator, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.secrets.secrets_models import CustomSecretScope
from openhands.app_server.settings.llm_profiles import (
    LLMProfiles,
    ProfileAlreadyExistsError,
    ProfileLimitExceededError,
    ProfileNotFoundError,
    StrictLLM,
    has_real_api_key,
)
from openhands.app_server.user_auth import reject_service_account
from openhands.app_server.utils.llm import resolve_llm_base_url
from openhands.sdk.profiles import (
    ProfileReferenced,
    delete_llm_profile,
    rename_llm_profile,
)
from openhands.sdk.profiles.agent_profile_store import PROFILE_NAME_PATTERN
from server.auth.authorization import (
    Permission,
    authorize_permission,
    require_permission,
)
from server.auth.org_context import EFFECTIVE_ORG_ID
from server.constants import LITE_LLM_API_URL, is_model_router_enabled
from server.routes.agent_profiles import AgentProfileInfo
from server.routes.org_models import OrgNotFoundError
from server.routes.org_profiles import _load_profiles_with_live_default
from storage.agent_profile_resolution import (
    OrgLLMProfileMutator,
    load_agent_profiles,
    load_member_agent_profiles,
    load_member_llm_profiles,
    load_meta_profiles,
)
from storage.database import a_session_maker
from storage.mcp_config import coerce_persisted_mcp_config
from storage.org import Org
from storage.org_mcp_servers import org_managed_server_names
from storage.org_mcp_servers_store import OrgMcpServersStore
from storage.org_member import OrgMember
from storage.org_secrets_store import OrgSecretsStore
from storage.org_service import OrgService
from storage.saas_secrets_store import SaasSecretsStore, _resolve_unique_name
from storage.saas_settings_store import managed_llm_key_config_from_model

router = APIRouter(prefix='/api/v1/agent-profile', tags=['Agent Profile Options'])

ResourceScope = Literal['personal', 'organization']


class SelectableResource(BaseModel):
    name: str
    scope: ResourceScope
    description: str | None = None
    source_name: str | None = None
    writable: bool = False
    deletable: bool = False


class LlmProfileOption(BaseModel):
    name: str
    scope: ResourceScope
    model: str | None = None
    base_url: str | None = None
    api_key_set: bool = False
    provider_connection_id: str | None = None
    writable: bool = False
    deletable: bool = False


class McpServerOption(BaseModel):
    name: str
    scope: ResourceScope
    description: str | None = None
    managed_by: Literal['user', 'org'] | None = None
    connected: bool | None = None
    writable: bool = False
    deletable: bool = False


class MetaProfileOption(BaseModel):
    name: str
    scope: Literal['organization'] = 'organization'
    classifier_model: str | None = None
    num_classes: int = 0
    active: bool = False
    writable: bool = False
    deletable: bool = False


class AgentProfileOptionsCapabilities(BaseModel):
    can_manage_personal_agent_profiles: bool = True
    can_manage_org_agent_profiles: bool = False
    can_manage_personal_secrets: bool = True
    can_manage_org_secrets: bool = False
    can_manage_personal_mcp: bool = True
    can_manage_org_mcp: bool = False
    can_manage_org_llm_profiles: bool = False
    can_manage_model_routers: bool = False


class AgentProfileOptionsResponse(BaseModel):
    agent_profiles: list[AgentProfileInfo]
    active_agent_profile_id: str | None = None
    llm_profiles: list[LlmProfileOption]
    secrets: list[SelectableResource]
    mcp_servers: list[McpServerOption]
    org_mcp_server_names: list[str]
    org_managed_mcp_server_names: list[str]
    model_routers: list[MetaProfileOption]
    capabilities: AgentProfileOptionsCapabilities


async def _get_org_and_member(org_id: UUID, user_id: str) -> tuple[Org, OrgMember]:
    try:
        org = await OrgService.get_org_by_id(org_id=org_id, user_id=user_id)
    except OrgNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    async with a_session_maker() as session:
        result = await session.execute(
            select(OrgMember).filter(
                OrgMember.org_id == org_id,
                OrgMember.user_id == UUID(user_id),
            )
        )
        member = result.scalars().first()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Organization membership not found',
        )
    return org, member


async def _can(request: Request, user_id: str, permission: Permission) -> bool:
    try:
        await authorize_permission(request, user_id, permission)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            return False
        raise
    return True


def _llm_options(
    *,
    personal: LLMProfiles,
    organization: LLMProfiles,
    can_manage_org: bool,
) -> list[LlmProfileOption]:
    # Launch resolves the org's profile on a name collision; list it the same way.
    options = [
        LlmProfileOption(scope='personal', writable=True, deletable=True, **summary)
        for summary in personal.summaries(managed_proxy_url=LITE_LLM_API_URL)
        if not organization.has(summary['name'])
    ]
    for summary in organization.summaries(managed_proxy_url=LITE_LLM_API_URL):
        options.append(
            LlmProfileOption(
                scope='organization',
                writable=can_manage_org,
                deletable=can_manage_org,
                **summary,
            )
        )
    return options


async def _secret_options(
    *,
    user_id: str,
    org_id: UUID,
    can_manage_org: bool,
) -> list[SelectableResource]:
    from storage.encrypt_utils import get_jwt_service

    personal = await SaasSecretsStore(
        user_id,
        get_jwt_service(),
        effective_org_id=org_id,
    ).list_personal()
    shared = await (await OrgSecretsStore.get_instance(org_id)).list_shared()

    options: list[SelectableResource] = []
    taken: set[str] = set()
    for name, description in sorted(personal):
        effective_name = _resolve_unique_name(name, taken)
        options.append(
            SelectableResource(
                name=effective_name,
                source_name=name,
                description=description,
                scope=CustomSecretScope.PERSONAL.value,
                writable=True,
                deletable=True,
            )
        )
        taken.add(effective_name)
    for secret in sorted(shared, key=lambda item: item.name):
        effective_name = _resolve_unique_name(secret.name, taken)
        options.append(
            SelectableResource(
                name=effective_name,
                source_name=secret.name,
                description=secret.description,
                scope=CustomSecretScope.ORGANIZATION.value,
                writable=can_manage_org,
                deletable=can_manage_org,
            )
        )
        taken.add(effective_name)
    return options


def _member_mcp_options(member: OrgMember) -> list[McpServerOption]:
    raw = member.effective_mcp_config
    if not raw:
        return []
    try:
        config = coerce_persisted_mcp_config(raw)
    except Exception:
        return []
    return [
        McpServerOption(
            name=name,
            scope='personal',
            description=str(server.transport) if server.transport else None,
            managed_by='user',
            writable=True,
            deletable=True,
        )
        for name, server in sorted(config.items())
    ]


async def _mcp_options(
    *,
    org_id: UUID,
    member: OrgMember,
    can_manage_org: bool,
) -> tuple[list[McpServerOption], list[str], list[str]]:
    options = _member_mcp_options(member)
    taken = {option.name for option in options}
    listings = await OrgMcpServersStore(org_id).list()
    org_names = sorted(listings)
    org_managed_names = sorted(org_managed_server_names(listings))
    connected_names = await OrgMcpServersStore(org_id).member_connected_names(
        member.user_id, listings
    )
    for name, entry in sorted(listings.items()):
        if name in taken:
            continue
        options.append(
            McpServerOption(
                name=name,
                scope='organization',
                description=str(entry.server.url) if entry.server.url else None,
                managed_by=entry.managed_by,
                connected=(name in connected_names)
                if entry.managed_by == 'user'
                else None,
                writable=can_manage_org,
                deletable=can_manage_org,
            )
        )
    return options, org_names, org_managed_names


def _meta_profile_options(org: Org, can_manage: bool) -> list[MetaProfileOption]:
    if not is_model_router_enabled():
        return []
    routers = load_meta_profiles(org)
    return [
        MetaProfileOption(
            name=item['name'],
            classifier_model=item.get('classifier_model'),
            num_classes=item.get('num_classes') or 0,
            active=item['name'] == routers.active,
            writable=can_manage,
            deletable=can_manage,
        )
        for item in routers.summaries()
    ]


@router.get('/options', response_model=AgentProfileOptionsResponse)
async def get_agent_profile_options(
    request: Request,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> AgentProfileOptionsResponse:
    org, member = await _get_org_and_member(effective_org_id, user_id)

    can_edit_org = await _can(request, user_id, Permission.EDIT_ORG_SETTINGS)
    can_manage_org_secrets = await _can(request, user_id, Permission.MANAGE_ORG_SECRETS)
    can_manage_org_mcp = await _can(request, user_id, Permission.MANAGE_ORG_MCP)

    personal_profiles = load_member_agent_profiles(member)
    org_profiles = load_agent_profiles(org)
    active_id = member.active_agent_profile_id or org_profiles.active
    agent_profiles = [
        *(
            AgentProfileInfo(**summary, scope='personal')
            for summary in personal_profiles.list_summaries()
        ),
        *(
            AgentProfileInfo(**summary, scope='org')
            for summary in org_profiles.list_summaries()
        ),
    ]

    organization_llm_profiles = await _load_profiles_with_live_default(org)
    personal_llm_profiles = load_member_llm_profiles(member)
    mcp_servers, org_mcp_names, org_managed_mcp_names = await _mcp_options(
        org_id=effective_org_id,
        member=member,
        can_manage_org=can_manage_org_mcp,
    )

    return AgentProfileOptionsResponse(
        agent_profiles=agent_profiles,
        active_agent_profile_id=active_id,
        llm_profiles=_llm_options(
            personal=personal_llm_profiles,
            organization=organization_llm_profiles,
            can_manage_org=can_edit_org,
        ),
        secrets=await _secret_options(
            user_id=user_id,
            org_id=effective_org_id,
            can_manage_org=can_manage_org_secrets,
        ),
        mcp_servers=mcp_servers,
        org_mcp_server_names=org_mcp_names,
        org_managed_mcp_server_names=org_managed_mcp_names,
        model_routers=_meta_profile_options(org, can_edit_org),
        capabilities=AgentProfileOptionsCapabilities(
            can_manage_org_agent_profiles=can_edit_org,
            can_manage_org_secrets=can_manage_org_secrets,
            can_manage_org_mcp=can_manage_org_mcp,
            can_manage_org_llm_profiles=can_edit_org,
            can_manage_model_routers=can_edit_org and is_model_router_enabled(),
        ),
    )


# ── Personal LLM profiles ──────────────────────────────────────────────────
#
# Stored on the acting member's ``org_member`` row, so they exist only in this
# org and go away with the membership. Only the member's personal Agent
# Profiles launch with them, and a name the org already uses is refused: the
# org's profile always wins.

PersonalLlmProfileName = Path(
    ..., min_length=1, max_length=64, pattern=PROFILE_NAME_PATTERN
)


class PersonalLlmProfileDetail(BaseModel):
    name: str
    config: dict[str, Any]
    api_key_set: bool


class SavePersonalLlmProfileRequest(BaseModel):
    llm: StrictLLM
    # Set when the caller has no new key, so the stored key survives.
    preserve_existing_api_key: bool = False


class RenamePersonalLlmProfileRequest(BaseModel):
    new_name: str = Field(
        ..., min_length=1, max_length=64, pattern=PROFILE_NAME_PATTERN
    )


class PersonalLlmProfileMutation(BaseModel):
    name: str
    message: str


@contextlib.asynccontextmanager
async def _member_llm_profiles_transaction(
    org_id: UUID, user_id: str
) -> AsyncIterator[tuple[AsyncSession, OrgMember, LLMProfiles, LLMProfiles]]:
    """Yield ``(session, member, personal, organization)`` for one locked mutation.

    Locks the acting member's row. Writes ``personal`` back only when it changed,
    so a stored collection that failed to parse is not erased by a no-op.
    """
    org, _ = await _get_org_and_member(org_id, user_id)
    organization = await _load_profiles_with_live_default(org)
    async with a_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember)
                .filter(OrgMember.org_id == org_id, OrgMember.user_id == UUID(user_id))
                .with_for_update()
            )
        ).scalar_one()
        personal = load_member_llm_profiles(member)
        before = personal.model_dump(mode='json', context={'expose_secrets': True})
        yield session, member, personal, organization
        after = personal.model_dump(mode='json', context={'expose_secrets': True})
        if after != before:
            member.llm_profiles = after
        await session.commit()


def _reject_org_owned_llm_profile_name(organization: LLMProfiles, name: str) -> None:
    if organization.has(name):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The organization already has an LLM profile named '{name}'",
        )


@router.get('/llm-profiles/{name}', response_model=PersonalLlmProfileDetail)
async def get_personal_llm_profile(
    name: str = PersonalLlmProfileName,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> PersonalLlmProfileDetail:
    _, member = await _get_org_and_member(effective_org_id, user_id)
    llm = load_member_llm_profiles(member).get(name)
    if llm is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Personal LLM profile '{name}' not found",
        )
    config = llm.model_dump(mode='json')
    config['api_key'] = None
    return PersonalLlmProfileDetail(
        name=name, config=config, api_key_set=has_real_api_key(llm.api_key)
    )


@router.post(
    '/llm-profiles/{name}',
    response_model=PersonalLlmProfileMutation,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
)
async def save_personal_llm_profile(
    request: SavePersonalLlmProfileRequest,
    name: str = PersonalLlmProfileName,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> PersonalLlmProfileMutation:
    """Create or replace one of the member's personal LLM profiles.

    The body must carry the full LLM config: nothing is copied from the org's
    settings or profiles, so a personal profile never holds an org credential.
    """
    llm = request.llm
    if llm.provider_connection_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Personal LLM profiles cannot use an organization provider connection',
        )
    async with _member_llm_profiles_transaction(effective_org_id, user_id) as (
        _session,
        _member,
        personal,
        organization,
    ):
        _reject_org_owned_llm_profile_name(organization, name)
        existing = personal.get(name)
        if existing is not None and (
            request.preserve_existing_api_key or llm.api_key is None
        ):
            llm = llm.model_copy(update={'api_key': existing.api_key})
        llm = llm.model_copy(
            update={
                'base_url': resolve_llm_base_url(
                    model=llm.model,
                    base_url=llm.base_url,
                    managed_proxy_url=LITE_LLM_API_URL,
                )
            }
        )
        # A managed model launches with the member's managed key, never a stored one.
        include_secrets = (
            managed_llm_key_config_from_model(llm.model, llm.base_url, None) is None
        )
        try:
            personal.save(name, llm, include_secrets=include_secrets)
        except ProfileLimitExceededError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
    return PersonalLlmProfileMutation(name=name, message=f"Profile '{name}' saved")


@router.delete(
    '/llm-profiles/{name}',
    response_model=PersonalLlmProfileMutation,
    dependencies=[Depends(reject_service_account)],
)
async def delete_personal_llm_profile(
    name: str = PersonalLlmProfileName,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> PersonalLlmProfileMutation:
    """Delete a personal LLM profile. Idempotent; 409 while one of the member's
    personal Agent Profiles still references it."""
    async with _member_llm_profiles_transaction(effective_org_id, user_id) as (
        _session,
        member,
        personal,
        _organization,
    ):
        if personal.has(name):
            try:
                delete_llm_profile(
                    load_member_agent_profiles(member),
                    OrgLLMProfileMutator(personal),
                    name,
                )
            except ProfileReferenced as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=str(exc)
                ) from exc
    return PersonalLlmProfileMutation(name=name, message=f"Profile '{name}' deleted")


@router.post(
    '/llm-profiles/{name}/rename',
    response_model=PersonalLlmProfileMutation,
    dependencies=[Depends(reject_service_account)],
)
async def rename_personal_llm_profile(
    request: RenamePersonalLlmProfileRequest,
    name: str = PersonalLlmProfileName,
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> PersonalLlmProfileMutation:
    """Rename a personal LLM profile and repoint the member's personal Agent
    Profiles that reference it."""
    async with _member_llm_profiles_transaction(effective_org_id, user_id) as (
        _session,
        member,
        personal,
        organization,
    ):
        _reject_org_owned_llm_profile_name(organization, request.new_name)
        agent_profiles = load_member_agent_profiles(member)
        before = agent_profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        try:
            rename_llm_profile(
                agent_profiles,
                OrgLLMProfileMutator(personal),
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
        after = agent_profiles.model_dump(mode='json', context={'expose_secrets': True})
        if after != before:
            member.agent_profiles = after
    return PersonalLlmProfileMutation(
        name=request.new_name,
        message=f"Profile renamed from '{name}' to '{request.new_name}'",
    )
