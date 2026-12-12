from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, NamedTuple
from uuid import UUID

from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import joinedload

from openhands.app_server.settings.llm_profiles import (
    LLMProfiles,
    detach_provider_connection,
    has_real_api_key,
)
from openhands.app_server.settings.meta_profiles import (
    ORG_OWNED_ROUTER_SETTINGS_KEYS,
    referenced_llm_profile_names,
)
from openhands.app_server.settings.settings_editor import (
    SettingsOperation,
    apply_settings_edit,
    denied,
    edit_overlay,
    editable_conversation_path,
    editable_member_agent_path,
    effective_settings,
    retain_changed_leaves,
    sparse_member_overlay,
)
from openhands.app_server.settings.settings_models import (
    MarketplaceScope,
    SandboxGroupingStrategy,
    Settings,
    agent_llm,
    validate_and_convert_marketplaces,
)
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.settings.verification_requirement import (
    LOCKED_CONVERSATION_KEYS,
    VerificationRequirementError,
    clamp_conversation_settings,
    confirmation_strength,
    requirement_from_org_settings,
)
from openhands.app_server.utils import customer_gateway_hooks
from openhands.app_server.utils.llm import is_openhands_model
from openhands.sdk.launch import AgentLaunchError, LaunchStoreError, resolve
from openhands.sdk.llm import LLM
from openhands.sdk.llm.utils.openhands_provider import (
    canonicalize_openhands_llm_payload,
    is_openhands_proxy_base_url,
)
from openhands.sdk.profiles import ProfileNotFound
from openhands.sdk.settings import OpenHandsAgentSettings
from openhands.sdk.tool.defaults import (
    RETIRED_TOOL_SWITCHES,
    drop_retired_tool_switches,
)
from server import constants
from server.auth.token_manager import TokenManager
from server.constants import (
    LITE_LLM_API_URL,
    canonicalize_bundled_proxy_llm,
    is_agent_profiles_enabled,
    is_bundled_proxy_base_url,
    is_install_llm_placeholder,
    is_model_router_enabled,
    should_use_direct_llm_defaults,
)
from server.logger import logger
from server.routes.org_models import (
    MEMBER_PRIVATE_AGENT_KEYS,
    OrgMemberSettingsUpdate,
)
from server.verified_models.default_profile import (
    DEFAULT_LLM_PROFILE_NAME,
    get_openhands_default_model_name,
    materialize_default_llm_payload,
    uses_deployment_default_profile,
)
from storage.agent_profile_resolution import (
    apply_provider_connection,
    load_agent_profiles,
    load_llm_profiles,
    load_member_agent_profiles,
    load_meta_profiles,
    load_provider_connections,
    locate_agent_profile,
    org_launch_stores,
    resolve_org_profile_llm,
)
from storage.database import a_session_maker
from storage.lite_llm_manager import (
    LiteLlmManager,
    get_openhands_cloud_key_alias,
    is_litellm_enabled,
)
from storage.mcp_config import (
    coerce_persisted_mcp_config,
    serialize_mcp_config,
)
from storage.org import Org, OrganizationSettings
from storage.org_mcp_servers import load_org_mcp_servers, org_launch_mcp_servers
from storage.org_member import OrgMember
from storage.org_member_store import OrgMemberStore
from storage.org_store import OrgStore
from storage.role import Role
from storage.user import User
from storage.user_settings import UserSettings
from storage.user_store import UserStore


class ManagedLlmKeyStatus:
    """Outcomes for ``SaasSettingsStore.rotate_managed_llm_key``.

    Kept as plain string constants (not an Enum) so callers can compare
    against the literals without importing a type.
    """

    ROTATED = 'rotated'
    NOT_MANAGED = 'not_managed'
    BYOK = 'byok'
    MISSING_MEMBER = 'missing_member'


@dataclass(frozen=True)
class ManagedLlmKeyConfig:
    """Whether an effective LLM config uses a managed LiteLLM/OpenHands key."""

    openhands_type: bool


@dataclass(frozen=True)
class ManagedLlmKeyRotation:
    """Result of a managed-key rotation attempt."""

    status: str
    old_key: str | None = None
    new_key: str | None = None
    openhands_type: bool = False


class ResolvedAgentProfile(NamedTuple):
    """One launch profile snapshot. Every field is read from the same profile
    object so the launch, its provenance and its new sandbox agree."""

    settings: dict[str, Any]
    profile_id: str
    revision: int
    secret_refs: list[str] | None
    sandbox_spec_id: str | None
    sandbox_grouping_strategy: SandboxGroupingStrategy | None


def managed_llm_key_config_from_model(
    llm_model: str | None,
    llm_base_url: str | None,
    provider_connection_id: str | None = None,
) -> ManagedLlmKeyConfig | None:
    """Classify an effective LLM config as managed.

    Uses the same model/base_url logic as ``store()`` and
    ``OrgStore._ensure_managed_llm_key_for_user``.

    Returns ``None`` when the config is not a managed LiteLLM/OpenHands-provider
    configuration (e.g. member/org BYOK pointing at a third-party base_url).

    An LLM linked to a provider connection (``provider_connection_id`` set) is
    BYOK by construction: the connection always supplies a user-owned key, so
    it is never classified as managed even when its ``base_url`` is the managed
    proxy. Callers that hold an LLM pass the id through so this decision lives
    in one place rather than at each call site.

    With the LiteLLM gateway off, an ``openhands/`` model on the public OpenHands
    proxy is OpenHands Cloud with a user-owned key (BYOK), so it is not managed
    either.
    """
    if provider_connection_id:
        return None
    openhands_type = is_openhands_model(llm_model)
    if (
        openhands_type
        and not constants.ENABLE_LEGACY_LITELLM
        and is_openhands_proxy_base_url(llm_base_url)
    ):
        # No gateway: ``openhands/`` on the public proxy is OpenHands Cloud with
        # the user's own key, not a managed LiteLLM key.
        return None
    normalized_llm_base_url = llm_base_url.rstrip('/') if llm_base_url else None
    normalized_managed_base_url = (
        LITE_LLM_API_URL.rstrip('/') if LITE_LLM_API_URL else None
    )
    uses_openhands_provider_proxy = openhands_type and (
        normalized_llm_base_url is None
        or 'all-hands.dev' in normalized_llm_base_url.lower()
    )
    uses_managed_llm_key = (
        normalized_managed_base_url is not None
        and normalized_llm_base_url == normalized_managed_base_url
    ) or uses_openhands_provider_proxy
    if not uses_managed_llm_key:
        return None
    return ManagedLlmKeyConfig(
        openhands_type=openhands_type and not is_bundled_proxy_base_url(llm_base_url)
    )


def _org_rotation_advisory_lock_key(org_id: str) -> int:
    """Derive a stable signed 64-bit key for a per-org rotation advisory lock.

    Managed-key rotation deletes and re-mints under a single deterministic
    per-org alias, so two concurrent rotations for the same org must not
    interleave (one rotation's delete would orphan the other's freshly-minted
    key). Serializing on ``pg_advisory_xact_lock`` keyed by the org id prevents
    that interleaving; the lock auto-releases at transaction end.
    """
    digest = hashlib.blake2b(org_id.encode('utf-8'), digest_size=8).digest()
    return int.from_bytes(digest, 'big', signed=True)


@dataclass
class SaasSettingsStore(SettingsStore):
    user_id: str
    # When set, overrides the user's `current_org_id` for both `load()` and
    # `store()`. Used to honor a request's effective org (api_key_org_id >
    # X-Org-Id header > user.current_org_id) so an API key minted for org A
    # used by a user whose `current_org_id` later switched to B still
    # reads/writes settings under org A.
    effective_org_id: UUID | None = None

    def _resolve_org_id(self, user: User) -> UUID:
        """Return the effective org id for this request.

        Falls back to the user's current org id. The caller still needs to verify
        that the user is a member of the returned org (handled in load/store by
        the existing org_members lookup).

        `user.current_org_id` is non-nullable on the ORM model, so the result is
        always a UUID.
        """
        return self.effective_org_id or user.current_org_id

    async def _get_user_settings_by_keycloak_id_async(
        self, keycloak_user_id: str, session=None
    ) -> UserSettings | None:
        if session is None:
            async with a_session_maker() as session:
                return await self._get_user_settings_by_keycloak_id_async(
                    keycloak_user_id, session
                )
        result = await session.execute(
            select(UserSettings).filter(
                UserSettings.keycloak_user_id == keycloak_user_id
            )
        )
        return result.scalars().first()

    @staticmethod
    def _get_effective_llm_api_key(
        org: Org,
        org_member: OrgMember,
    ) -> SecretStr | None:
        if org_member.has_custom_llm_api_key:
            return org_member.llm_api_key
        if org.llm_api_key:
            return org.llm_api_key
        # Managed keys are stored on the member row (has_custom=False); fall back to
        # it, but only decrypt when actually set to avoid the empty-value error (#14898).
        if org_member._llm_api_key:
            return org_member.llm_api_key
        return None

    @staticmethod
    def _strip_managed_profile_api_keys(item: Settings) -> None:
        for name, llm in list(item.llm_profiles.profiles.items()):
            if (
                managed_llm_key_config_from_model(
                    llm.model,
                    llm.base_url,
                    getattr(llm, 'provider_connection_id', None),
                )
                is not None
            ):
                item.llm_profiles.save(name, llm, include_secrets=False)

    @staticmethod
    def _get_persisted_agent_settings(item: Settings) -> dict[str, Any]:
        """Dump the agent settings to persist as this member's override."""
        persisted = item.agent_settings.model_dump(
            mode='json',
            exclude={'llm': {'api_key'}},
        )
        # Lives in its own column.
        persisted.pop('mcp_config', None)
        return persisted

    @staticmethod
    def _get_persisted_mcp_config(item: Settings) -> dict[str, Any] | None:
        return serialize_mcp_config(item.agent_settings.mcp_config)

    def _resolve_active_agent_profile(
        self,
        org: Org,
        org_member: OrgMember,
        merged_agent_settings: dict[str, Any],
        effective_llm_api_key: SecretStr | None,
        override_agent_profile_id: str | None = None,
        llm_profiles: LLMProfiles | None = None,
    ) -> ResolvedAgentProfile | None:
        """Resolve one personal or org profile snapshot or reject the launch."""
        raw_envelope = org.agent_profiles
        personal_envelope = org_member.agent_profiles
        for envelope in (personal_envelope, raw_envelope):
            if envelope is not None and (
                not isinstance(envelope, dict)
                or not isinstance(envelope.get('profiles', {}), dict)
            ):
                raise HTTPException(
                    503, detail={'code': 'agent_profile_store_unreadable'}
                )
        active_id = (
            override_agent_profile_id
            if override_agent_profile_id is not None
            else org_member.active_agent_profile_id
            or (raw_envelope or {}).get('active')
        )
        if active_id is None:
            return None
        active_id = str(active_id)
        profile = None
        for envelope, profiles in (
            (personal_envelope, load_member_agent_profiles(org_member)),
            (raw_envelope, load_agent_profiles(org)),
        ):
            if active_id not in (envelope or {}).get('profiles', {}):
                continue
            name = profiles.name_for_id(active_id)
            if name is None:
                raise HTTPException(422, detail={'code': 'agent_profile_unreadable'})
            profile = profiles.load(name)
            break
        if profile is None:
            raise HTTPException(404, detail={'code': 'agent_profile_not_found'})
        try:
            mcp_config = coerce_persisted_mcp_config(
                merged_agent_settings.get('mcp_config') or {}
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, detail={'code': 'invalid_mcp_config'}) from exc
        try:
            launched = resolve(
                profile,
                org_launch_stores(
                    org,
                    mcp_config,
                    llm_profiles=llm_profiles,
                    fallback_api_key=effective_llm_api_key,
                ),
            )
        except AgentLaunchError as exc:
            raise HTTPException(422, detail=exc.to_detail()) from exc
        except (ProfileNotFound, FileNotFoundError) as exc:
            raise HTTPException(
                404, detail={'code': 'agent_profile_not_found'}
            ) from exc
        except LaunchStoreError as exc:
            raise HTTPException(
                503 if exc.retryable else 500,
                detail={'code': 'agent_profile_store_unavailable'},
            ) from exc
        except Exception as exc:
            logger.error('Agent profile resolution failed: %s', type(exc).__name__)
            raise HTTPException(
                503, detail={'code': 'agent_profile_store_unavailable'}
            ) from exc
        grouping_strategy = profile.sandbox_grouping_strategy
        return ResolvedAgentProfile(
            launched.settings.model_dump(mode='json', context={'expose_secrets': True}),
            str(profile.id),
            profile.revision,
            profile.secret_refs,
            profile.sandbox.spec_id if profile.sandbox is not None else None,
            # A saved strategy this deployment no longer knows is skipped, as
            # a retired sandbox spec is; the launch uses the deployment default.
            SandboxGroupingStrategy(grouping_strategy)
            if grouping_strategy in SandboxGroupingStrategy
            else None,
        )

    @staticmethod
    def _apply_org_model_router(
        org: Org,
        agent_settings: dict[str, Any],
        llm_profiles: LLMProfiles | None,
        effective_llm_api_key: SecretStr | None,
    ) -> None:
        """Inline the org's active Model Router into launch ``agent_settings``.

        A cloud sandbox has no meta-profile store, so the SDK can only route
        from the inline ``meta_profile`` / ``meta_profile_llms`` fields of
        ``OpenHandsAgentSettings``. The router is an org-wide launch policy
        (OHE-3508): it is applied after Agent Profile resolution, and the
        routing keys are owned here, so with no active router (or the feature
        off) routing is forced off and a stale profile ``meta_profile_ref``
        cannot enable a tool that has nothing to route with.

        Every LLM profile the router can pick is copied with runnable
        credentials, resolved exactly like the launch LLM (managed-key
        overlay, canonical model names, provider connection). Direct-prompt
        routers may name any saved profile, so all of them are copied.

        Fail-safe by design: any resolution error disables routing for this
        launch only and logs, mirroring ``_resolve_active_agent_profile``.
        """
        for router_key in ORG_OWNED_ROUTER_SETTINGS_KEYS:
            agent_settings.pop(router_key, None)
        agent_settings['enable_classify_and_switch_llm_tool'] = False
        if agent_settings.get('agent_kind') == 'acp' or not is_model_router_enabled():
            return
        active = load_meta_profiles(org).active_profile()
        if active is None:
            return
        name, config = active
        try:
            profiles = llm_profiles or load_llm_profiles(org)
            llm_names = referenced_llm_profile_names(config)
            if config.prompt_template is not None:
                llm_names.update(profiles.profiles)
            connections = load_provider_connections(org)
            resolved_llms: dict[str, Any] = {}
            for llm_name in sorted(llm_names):
                profile_llm = profiles.get(llm_name)
                if profile_llm is None:
                    raise ValueError(
                        f'Model Router {name!r} references missing LLM profile '
                        f'{llm_name!r}'
                    )
                # The agent server has no copy of the org's connections.
                resolved_llms[llm_name] = detach_provider_connection(
                    resolve_org_profile_llm(
                        connections,
                        profile_llm,
                        fallback_api_key=effective_llm_api_key,
                    )
                ).model_dump(mode='json', context={'expose_secrets': True})
        except Exception:
            logger.warning(
                'Failed to inline the active Model Router %r for org %s; '
                'routing is off for this launch',
                name,
                org.id,
                exc_info=True,
            )
            return
        agent_settings['enable_classify_and_switch_llm_tool'] = True
        agent_settings['active_meta_profile'] = name
        agent_settings['meta_profile'] = config.model_dump(mode='json')
        agent_settings['meta_profile_llms'] = resolved_llms

    async def load(
        self,
        *,
        resolve_agent_profile: bool = False,
        override_agent_profile_id: str | None = None,
    ) -> Settings | None:
        """Load persisted settings or a strictly resolved launch snapshot."""
        user = await UserStore.get_user_by_id(self.user_id)
        if not user:
            logger.error(f'User not found for ID {self.user_id}')
            return None

        org_id = self._resolve_org_id(user)
        org_member: OrgMember | None = None
        for om in user.org_members:
            if om.org_id == org_id:
                org_member = om
                break
        if not org_member:
            return None
        org = await OrgStore.get_org_by_id(org_id)
        if not org:
            logger.error(
                f'Org not found for ID {org_id} as the current org for user {self.user_id}'
            )
            return None
        member_mcp_config = org_member.effective_mcp_config

        kwargs = {
            **{
                key: getattr(org, key)
                for key in (
                    OrganizationSettings.model_fields.keys()
                    & Settings.model_fields.keys()
                )
                - {'registered_marketplaces'}
            },
            'search_api_key': org.search_api_key,
            'sandbox_api_key': org.sandbox_api_key,
            **{
                normalized: getattr(user, c.name)
                for c in User.__table__.columns
                if (normalized := c.name.lstrip('_')) in Settings.model_fields
            },
        }
        kwargs['title_llm_profile'] = org_member.title_llm_profile
        merged_agent_settings = OrgStore.resolve_member_agent(
            org, org_member.agent_settings_diff
        )
        if member_mcp_config is not None:
            try:
                merged_agent_settings['mcp_config'] = coerce_persisted_mcp_config(
                    member_mcp_config
                )
            except Exception:
                logger.warning(
                    'Failed to parse member MCP config for user %s; '
                    'continuing without MCP servers',
                    self.user_id,
                    exc_info=True,
                )
                merged_agent_settings['mcp_config'] = {}
        effective_llm_api_key = self._get_effective_llm_api_key(org, org_member)
        llm_dict = merged_agent_settings.get('llm')
        install_placeholder = isinstance(llm_dict, dict) and (
            is_install_llm_placeholder(
                llm_dict.get('model'),
                llm_dict.get('base_url'),
                effective_llm_api_key
                if org_member.has_custom_llm_api_key or org._llm_api_key
                else None,
                llm_dict.get('provider_connection_id'),
            )
        )
        if install_placeholder and isinstance(llm_dict, dict):
            # A provisioned gateway key does not configure the SDK placeholder.
            llm_dict.pop('api_key', None)
        elif effective_llm_api_key is not None:
            merged_agent_settings.setdefault('llm', {})['api_key'] = (
                effective_llm_api_key.get_secret_value()
                if isinstance(effective_llm_api_key, SecretStr)
                else effective_llm_api_key
            )
        elif 'llm' in merged_agent_settings:
            logger.warning(
                f'No effective LLM API key found for user {self.user_id} '
                f'in org {org_id} (org key and member key are both unset)'
            )
        # Canonicalize legacy managed OpenHands LLM payloads before Settings
        # validation so current settings and seeded profiles use the public
        # openhands/ prefix (including bundled-proxy defaults on self-hosted).
        llm_dict = merged_agent_settings.get('llm')
        if isinstance(llm_dict, dict):
            merged_agent_settings['llm'] = canonicalize_bundled_proxy_llm(
                canonicalize_openhands_llm_payload(llm_dict)
            )

        kwargs['agent_settings'] = merged_agent_settings
        org_conversation = OrgStore.get_conversation_settings_from_org(org)
        org_conversation_dump = org_conversation.model_dump(mode='json')
        member_conversation_diff = dict(org_member.conversation_settings_diff)
        # The single place member and org conversation settings meet, so the
        # org's *Require confirmation* floor is applied here, after the merge:
        # every reader (settings GET, conversation start, resume) sees the
        # clamped view. The member's stored diff is left as it is, so their
        # own values apply again once the org turns the requirement off.
        verification_requirement = requirement_from_org_settings(
            org.require_verification_confirmation, org_conversation_dump
        )
        kwargs['conversation_settings'] = clamp_conversation_settings(
            effective_settings(org_conversation, member_conversation_diff).model_dump(
                mode='json'
            ),
            verification_requirement,
        )
        kwargs['org_verification_requirement'] = verification_requirement
        if org.v1_enabled is None:
            kwargs['v1_enabled'] = True
        # Apply defaults if nullable database columns are None in pre-existing rows
        if kwargs.get('git_full_clone') is None:
            kwargs.pop('git_full_clone', None)
        if kwargs.get('enable_sound_notifications') is None:
            kwargs.pop('enable_sound_notifications', None)
        kwargs['user_consents_to_analytics'] = user.user_consents_to_analytics
        user_settings = await self._get_user_settings_by_keycloak_id_async(self.user_id)
        if user_settings:
            kwargs['registered_marketplaces'] = [
                reg.model_copy(update={'scope': MarketplaceScope.PERSONAL})
                for reg in validate_and_convert_marketplaces(
                    user_settings.registered_marketplaces, 'personal settings'
                )
            ]
        # Profiles in SaaS live on the org (managed via
        # /api/organizations/{org_id}/profiles). Surface them through
        # Settings.llm_profiles so the chat-layer endpoints
        # (/api/v1/settings/profiles and /switch_profile) see them without
        # needing a separate code path. Falls back to user.llm_profiles when
        # the org has none — handles older personal accounts whose profiles
        # never moved to the org column.
        if org.llm_profiles:
            profiles_data = dict(org.llm_profiles)
            raw_profiles = profiles_data.get('profiles')
            if isinstance(raw_profiles, dict):
                profiles_data['profiles'] = {
                    name: canonicalize_bundled_proxy_llm(
                        canonicalize_openhands_llm_payload(prof)
                    )
                    if isinstance(prof, dict)
                    else prof
                    for name, prof in raw_profiles.items()
                }
            kwargs['llm_profiles'] = profiles_data
        # When no profiles exist yet, seed a Default profile from the legacy
        # LLM config so users (and orgs) upgrading from pre-llm_profiles
        # settings keep their previous LLM as the active profile instead of
        # landing on an empty profiles UI (mirrors the OSS FileSettingsStore).
        # Covers both pre-migration rows (llm_profiles is None) and
        # already-migrated orgs whose profiles map is empty.
        seeded_default = False
        seeded_payload: dict[str, Any] | None = None
        if not (kwargs.get('llm_profiles') or {}).get('profiles'):
            legacy_llm = merged_agent_settings.get('llm')
            # With no gateway and no install default there is no default LLM:
            # a new org holds the SDK's placeholder model until someone saves
            # an LLM, and the UI saves that LLM as its own profile, so a
            # seeded Default would be a profile nobody added.
            has_default_llm = (
                await is_litellm_enabled() or should_use_direct_llm_defaults()
            )
            if (
                has_default_llm
                and isinstance(legacy_llm, dict)
                and legacy_llm.get('model')
                and not install_placeholder
            ):
                seeded_payload = {
                    'profiles': {'Default': dict(legacy_llm)},
                    'active': 'Default',
                }
                kwargs['llm_profiles'] = seeded_payload
                seeded_default = True
            else:
                # No legacy LLM to seed; drop a None value so the non-nullable
                # Settings.llm_profiles falls back to its default_factory.
                kwargs.pop('llm_profiles', None)

        async with a_session_maker() as session:
            openhands_default_model_name = await get_openhands_default_model_name(
                session
            )
        # Persist the seeded legacy Default only when there is no DB-backed
        # OpenHands default to materialize. When there IS a DB default, the
        # live ``Default`` profile stays derived from
        # ``verified_models.is_default`` rather than a stored snapshot.
        #
        # Note: ``materialize_default_llm_payload`` removes the logical
        # ``Default`` when ``openhands_default_model_name`` is ``None`` (it is
        # a live pointer with no target). The seeded legacy Default is a
        # concrete user model, not a DB-default pointer, so persist the
        # pre-materialize ``seeded_payload`` — otherwise the materialized
        # (Default-stripped) view would be written back and the user's legacy
        # LLM would be lost on the first load after upgrade.
        persist_seeded_default = seeded_default and openhands_default_model_name is None

        live_llm_profiles: LLMProfiles | None = None
        deployment_default_materialized = uses_deployment_default_profile(
            LLMProfiles.model_validate(kwargs.get('llm_profiles') or {})
        )
        profiles_payload = materialize_default_llm_payload(
            kwargs.get('llm_profiles'), openhands_default_model_name
        )
        if profiles_payload is not None:
            kwargs['llm_profiles'] = profiles_payload
            live_llm_profiles = LLMProfiles.model_validate(profiles_payload)
            if live_llm_profiles.active == DEFAULT_LLM_PROFILE_NAME:
                default_llm = live_llm_profiles.require(DEFAULT_LLM_PROFILE_NAME)
                merged_llm = dict(merged_agent_settings.get('llm') or {})
                merged_llm['model'] = default_llm.model
                merged_llm['base_url'] = default_llm.base_url
                if deployment_default_materialized and default_llm.api_key is not None:
                    merged_llm['api_key'] = (
                        default_llm.api_key.get_secret_value()
                        if isinstance(default_llm.api_key, SecretStr)
                        else default_llm.api_key
                    )
                elif (
                    deployment_default_materialized
                    and install_placeholder
                    and effective_llm_api_key is not None
                    and is_bundled_proxy_base_url(default_llm.base_url)
                ):
                    # The placeholder dropped the managed key above; the
                    # deployment default it was replaced with launches with it.
                    merged_llm['api_key'] = effective_llm_api_key.get_secret_value()
                merged_agent_settings['llm'] = merged_llm
                kwargs['agent_settings'] = merged_agent_settings

        # A linked LLM (org default or an activated profile) takes its key and
        # base_url from the shared provider connection at read time, so every
        # member — not only whoever activated the profile — launches with the
        # connection's credentials, and a rotated key applies on the next load.
        composed_llm = merged_agent_settings.get('llm')
        if isinstance(composed_llm, dict) and composed_llm.get(
            'provider_connection_id'
        ):
            merged_agent_settings['llm'] = apply_provider_connection(org, composed_llm)
            kwargs['agent_settings'] = merged_agent_settings

        # Agent Profiles: only on a resolve-requested load (conversation
        # start), resolve the active agent profile and let the result REPLACE
        # the composed agent_settings — the active Agent Profile is the sole
        # launch authority (#15044 §3). Plain loads keep the persisted
        # composed settings so settings round-trips never see (and never
        # write back) a profile's resolved dump.
        resolution_requested = (
            resolve_agent_profile or override_agent_profile_id is not None
        )
        if resolution_requested:
            # Organization MCP server listings (OHE-3091) join the launch view
            # only: a plain load() is the persisted view a settings round-trip
            # writes back, and a member's row must never absorb them. Merged
            # before profile resolution so ``mcp_server_refs`` can name them;
            # a member's own server keeps the bare name on a collision. A
            # user-managed OAuth listing gets this member's own tokens.
            org_listings = load_org_mcp_servers(org)
            if org_listings:
                member_servers = merged_agent_settings.get('mcp_config') or {}
                merged_agent_settings['mcp_config'] = {
                    **org_launch_mcp_servers(org, org_member, org_listings),
                    **member_servers,
                }
                kwargs['org_user_managed_mcp_server_names'] = [
                    name
                    for name, entry in org_listings.items()
                    if entry.managed_by == 'user' and name not in member_servers
                ]
            # A self-hosted instance with Agent Profiles turned off launches
            # the composed settings even while a profile is still activated
            # or requested (OHE-3934); the org MCP servers above and the
            # Model Router below still apply.
            resolved = (
                self._resolve_active_agent_profile(
                    org,
                    org_member,
                    merged_agent_settings,
                    effective_llm_api_key,
                    override_agent_profile_id,
                    live_llm_profiles,
                )
                if await is_agent_profiles_enabled()
                else None
            )
            if resolved is not None:
                resolved_id = resolved.profile_id
                kwargs['agent_settings'] = resolved.settings
                kwargs['active_agent_profile_id'] = resolved_id
                kwargs['active_agent_profile_revision'] = resolved.revision
                kwargs['active_agent_profile_secret_refs'] = resolved.secret_refs
                kwargs['active_agent_profile_sandbox_spec_id'] = (
                    resolved.sandbox_spec_id
                )
                kwargs['active_agent_profile_sandbox_grouping_strategy'] = (
                    resolved.sandbox_grouping_strategy
                )
                # Which collection the launched profile came from, read by
                # conversation-start's secrets setup: an org-scoped profile
                # with an explicit list resolves it against the org-shared
                # secrets only (OHE-3088).
                located = locate_agent_profile(org, org_member, resolved_id)
                if located is not None:
                    kwargs['active_agent_profile_scope'] = located[1]
            # The org's active Model Router applies to every launch, whether it
            # runs the composed settings or a resolved Agent Profile.
            self._apply_org_model_router(
                org,
                kwargs['agent_settings'],
                live_llm_profiles,
                effective_llm_api_key,
            )
            # A custom key is another provider's credential; it must never be
            # the key a managed-proxy LLM launches with. The managed LLM an
            # Agent Profile references (or the composed one) took it as the
            # effective-key fallback above, so drop it from the launch view and
            # let conversation start attach the member's managed key, minting
            # one if needed (``_maybe_refresh_managed_llm_key``). Plain loads
            # keep the composed key for the settings round-trip.
            launch_llm = kwargs['agent_settings'].get('llm')
            if (
                org_member.has_custom_llm_api_key
                and isinstance(launch_llm, dict)
                and managed_llm_key_config_from_model(
                    launch_llm.get('model'),
                    launch_llm.get('base_url'),
                    launch_llm.get('provider_connection_id'),
                )
                is not None
            ):
                logger.info(
                    'saas_settings_store:load:drop_custom_key_for_managed_launch',
                    extra={
                        'user_id': self.user_id,
                        'org_id': str(org_id),
                        'model': launch_llm.get('model'),
                    },
                )
                launch_llm['api_key'] = None

        # ACP agents make their own model calls, and the SDK rejects an ``llm``
        # in ACP settings; the org's LLM and profiles are for the OpenHands agent.
        agent_settings_payload = kwargs.get('agent_settings')
        if (
            isinstance(agent_settings_payload, dict)
            and agent_settings_payload.get('agent_kind') == 'acp'
        ):
            agent_settings_payload.pop('llm', None)

        settings = Settings(**kwargs)
        settings._mcp_config_updated = False
        settings._loaded_agent = self._get_persisted_agent_settings(settings)
        settings._loaded_conversation = settings.conversation_settings.model_dump(
            mode='json'
        )
        settings._member_policy = org.member_settings_denials
        settings._org_marketplace_snapshot = (
            org.updated_at,
            org.registered_marketplaces or [],
        )
        settings._member_revision = self._settings_revision(
            org,
            org_member,
            user_settings.registered_marketplaces if user_settings else None,
        )
        if resolution_requested:
            # Resolved launch views must never be persisted.
            settings._resolved_view = True

        # The legacy seed above is in-memory only. Persist it only when there
        # is no DB-backed OpenHands default to materialize; a live Default
        # profile should stay derived from verified_models.is_default, not from
        # a stored org.llm_profiles snapshot. Persist is best-effort: a
        # transient DB failure here must not block returning settings.
        #
        # Persist the pre-materialize ``seeded_payload`` (the concrete legacy
        # LLM), not ``settings.llm_profiles``: materialize stripped the
        # logical ``Default`` because there is no DB default to point at, so
        # the materialized view has no profile to persist.
        if persist_seeded_default and seeded_payload is not None:
            try:
                seeded_profiles = LLMProfiles.model_validate(seeded_payload)
                await self._persist_seeded_default_profile(org_id, seeded_profiles)
            except Exception:
                logger.warning(
                    'Failed to persist seeded Default profile for org %s',
                    org_id,
                    exc_info=True,
                )

        return settings

    async def _persist_seeded_default_profile(
        self, org_id: UUID, llm_profiles: LLMProfiles
    ) -> None:
        """Backfill the seeded ``Default`` profile onto ``org.llm_profiles``.

        Runs once per org during the pre-llm_profiles → llm_profiles upgrade:
        ``load()`` seeds the profile in memory, and this writes it back so it
        becomes a real stored profile that the org-profiles management API can
        list and mutate. Re-checks emptiness under a row lock so a concurrent
        ``load()`` doesn't double-seed and so a profile a member just created
        through the management API is never clobbered.
        """
        serialized = llm_profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        async with a_session_maker() as session:
            result = await session.execute(
                select(Org).filter(Org.id == org_id).with_for_update()
            )
            org = result.scalars().first()
            if org is None:
                return
            # Only seed while the column is still empty — another request may
            # have populated it between this load() and acquiring the lock.
            if (org.llm_profiles or {}).get('profiles'):
                return
            org.llm_profiles = serialized
            await session.commit()

    @staticmethod
    def _settings_revision(org: Org, member: OrgMember, marketplaces: Any) -> str:
        data = [
            str(org.id),
            str(member.user_id),
            org.agent_settings,
            org.conversation_settings,
            org.member_settings_denials,
            org.registered_marketplaces,
            member.agent_settings_diff,
            member.conversation_settings_diff,
            marketplaces or [],
        ]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _settings_overlays(
        org: Org, member: OrgMember, item: Settings
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        policy = org.member_settings_denials
        parent = OrgStore.get_conversation_settings_from_org(org)
        owned = dict(member.conversation_settings_diff)
        agent = dict(member.agent_settings_diff)

        def authorize_patch(path: list[str], value: Any) -> None:
            if (
                isinstance(value, dict)
                and value
                and path[0] in ('agent_settings', 'conversation_settings')
            ):
                for key, child in value.items():
                    authorize_patch([*path, key], child)
            elif denied(policy, path, 'set') or (
                path in (['registered_marketplaces'], ['agent_settings', 'tools'])
                and any(denied(policy, path, op) for op in list_operations)
            ):
                raise HTTPException(
                    403, detail='Organization policy denies this settings edit'
                )

        list_operations: tuple[SettingsOperation, ...] = ('extend', 'remove', 'inherit')
        for key, value in item._submitted_settings.items():
            if key == 'registered_marketplaces' and any(
                edit.path == [key] for edit in item._member_edits
            ):
                continue  # The materialized list is not a replacement request.
            authorize_patch(
                [
                    key.removesuffix('_diff')
                    if key in ('agent_settings_diff', 'conversation_settings_diff')
                    else key
                ],
                value,
            )

        agent_patch = item._submitted_settings.get('agent_settings_diff')
        if isinstance(agent_patch, dict):
            kind_changed = item._loaded_agent is not None and (
                item.agent_settings.agent_kind != item._loaded_agent.get('agent_kind')
            )
            replacements = []
            if kind_changed:
                replacements.append(['agent_settings'])
            if any(key in agent_patch for key in RETIRED_TOOL_SWITCHES):
                replacements.append(['agent_settings', 'tools'])
            if 'condenser' in agent_patch and (
                not isinstance(condenser := agent_patch['condenser'], dict)
                or 'condenser_kind' in condenser
            ):
                replacements.append(['agent_settings', 'condenser'])
            if any(
                denied(policy, path, op)
                for path in replacements
                for op in ('set', *list_operations)
            ):
                raise HTTPException(
                    403, detail='Organization policy denies this settings edit'
                )

        patch = item._submitted_settings.get('conversation_settings_diff')
        if not item._submitted_settings and not item._member_edits:
            submitted = item.conversation_settings.model_dump(mode='json')
            patch = {
                key: value
                for key, value in submitted.items()
                if item._loaded_conversation is None
                or value != item._loaded_conversation.get(key)
            }
        if isinstance(patch, dict) and patch:
            current = effective_settings(parent, owned)
            updated = sparse_member_overlay(
                parent, owned, apply_settings_edit(current, patch)
            )
            if any(
                denied(policy, ['conversation_settings', key], 'inherit')
                for key in owned.keys() - updated.keys()
            ):
                raise HTTPException(
                    403, detail='Organization policy denies this settings edit'
                )
            owned = updated
        for edit in item._member_edits:
            list_path = edit.path in (
                ['registered_marketplaces'],
                ['agent_settings', 'tools'],
            )
            if denied(policy, edit.path, edit.op) or (
                list_path
                and edit.op == 'set'
                and any(denied(policy, edit.path, op) for op in list_operations)
            ):
                raise HTTPException(
                    403, detail='Organization policy denies this settings edit'
                )
            if edit.path == ['registered_marketplaces']:
                continue
            if f'{edit.path[0]}_diff' in item._submitted_settings:
                raise ValueError(
                    'Do not mix edits and diffs for the same settings block'
                )
            if not (
                editable_conversation_path(edit.path)
                or editable_member_agent_path(edit.path)
            ):
                raise ValueError('Unsupported member settings path')
            if edit.path == ['agent_settings', 'condenser']:
                raise ValueError('Edit individual condenser fields')
            local = edit.model_copy(update={'path': edit.path[1:]})
            if edit.path[0] == 'agent_settings':
                if edit.op != 'inherit':
                    if not isinstance(item.agent_settings, OpenHandsAgentSettings):
                        raise ValueError(
                            'This settings path requires an OpenHands agent'
                        )
                    if local.path[0] == 'condenser' and (
                        local.path[1]
                        not in type(item.agent_settings.condenser).model_fields
                    ):
                        raise ValueError(
                            'Unsupported condenser setting for this variant'
                        )
                agent_parent = OrgStore.get_agent_settings_from_org(org)
                if local.path == ['tools'] and edit.op != 'inherit':
                    if edit.op == 'set' and not isinstance(edit.value, list):
                        raise ValueError('Tools replacements require an array')
                    agent.setdefault('schema_version', agent_parent.schema_version)
                agent = edit_overlay(
                    agent_parent,
                    agent,
                    local,
                    default=OrgStore.default_tool_document()
                    if local.path == ['tools']
                    else None,
                )
            else:
                owned = edit_overlay(parent, owned, local)
        candidate = effective_settings(parent, owned)
        prior = dict(member.conversation_settings_diff)
        requirement = requirement_from_org_settings(
            org.require_verification_confirmation, parent.model_dump(mode='json')
        )
        if (
            requirement is not None
            and any(
                key in (prior.keys() ^ owned.keys()) or prior.get(key) != owned.get(key)
                for key in LOCKED_CONVERSATION_KEYS
            )
            and confirmation_strength(
                candidate.confirmation_mode, candidate.security_analyzer
            )
            < requirement.strength
        ):
            raise VerificationRequirementError(
                'Settings fall below the organization requirement'
            )
        if agent != member.agent_settings_diff:
            OrgStore.resolve_member_agent(org, agent)
        return owned, agent

    async def store(self, item: Settings):
        if item is not None and (
            item._resolved_view
            or item.active_agent_profile_id is not None
            or item.org_user_managed_mcp_server_names is not None
        ):
            # A resolved Agent-Profile launch view (from
            # load(resolve_agent_profile=True) / an override) is the profile's
            # dump, not user-authored settings: persisting it would bake the
            # ref-filtered mcp_config and the referenced LLM profile's key into
            # the member/org rows. Only plain load() results may round-trip.
            raise ValueError(
                'Refusing to persist a resolved Agent-Profile settings view; '
                'store() only accepts persisted settings from a plain load()'
            )
        async with a_session_maker() as session:
            if not item:
                return None
            user = await session.get(User, uuid.UUID(self.user_id))

            if not user:
                # Check if we need to migrate from user_settings
                user_settings = await self._get_user_settings_by_keycloak_id_async(
                    self.user_id
                )
                if user_settings:
                    token_manager = TokenManager()
                    user_info = await token_manager.get_user_info_from_user_id(
                        self.user_id
                    )
                    if not user_info:
                        logger.error(f'User info not found for ID {self.user_id}')
                        return None
                    user = await UserStore.migrate_user(
                        self.user_id, user_settings, user_info
                    )
                    if not user:
                        logger.error(f'Failed to migrate user {self.user_id}')
                        return None
                else:
                    logger.error(f'User not found for ID {self.user_id}')
                    return None

            org_id = self._resolve_org_id(user)

            org = await session.get(Org, org_id, with_for_update=True)
            org_member = (
                await session.get(OrgMember, (org_id, user.id), with_for_update=True)
                if org
                else None
            )
            submitted = item._member_edits or item._submitted_settings
            if org is None or org_member is None:
                if submitted:
                    raise HTTPException(
                        403, detail='Active organization membership required'
                    )
                return None
            if submitted:
                role = await session.get(Role, org_member.role_id)
                if (
                    org.status == 'suspended'
                    or org_member.status == 'inactive'
                    or role is None
                    or role.name == 'service_account'
                ):
                    raise HTTPException(
                        403, detail='Active organization membership required'
                    )
            legacy = None
            if item._member_edits:
                legacy = await self._get_user_settings_by_keycloak_id_async(
                    self.user_id, session
                )
                if item._member_revision != self._settings_revision(
                    org, org_member, legacy.registered_marketplaces if legacy else None
                ):
                    raise HTTPException(
                        409, detail='Settings changed. Reload before editing.'
                    )
            effective_conversation_diff, edited_agent = self._settings_overlays(
                org, org_member, item
            )

            if 'registered_marketplaces' in item._submitted_settings or (
                item._loaded_agent is None and not item._member_edits
            ):
                personal = legacy or await self._get_user_settings_by_keycloak_id_async(
                    self.user_id, session
                )
                if personal is None:
                    personal = UserSettings(keycloak_user_id=self.user_id)
                    session.add(personal)
                personal.registered_marketplaces = [
                    marketplace.model_dump(mode='json')
                    for marketplace in item.registered_marketplaces
                ]

            if item._member_edits and set(item._submitted_settings) <= {
                'registered_marketplaces'
            }:
                org_member.conversation_settings_diff = effective_conversation_diff
                org_member.agent_settings_diff = edited_agent
                await session.commit()
                return None

            # ACP agents make their own model calls: no managed key to provision.
            item_llm = agent_llm(item.agent_settings)
            llm_model = item_llm.model if item_llm else None
            llm_base_url = item_llm.base_url if item_llm else None
            llm_provider_connection_id = getattr(
                item_llm, 'provider_connection_id', None
            )
            managed_config = managed_llm_key_config_from_model(
                llm_model, llm_base_url, llm_provider_connection_id
            )
            logger.info(
                'saas_settings_store:store:managed_llm_config_decision',
                extra={
                    'user_id': self.user_id,
                    'org_id': str(org_id),
                    'model': llm_model,
                    'base_url': llm_base_url or '',
                    'uses_managed_llm_key': managed_config is not None,
                },
            )

            # Checked before any managed-key provisioning: a customer-gateway org never
            # gets a managed LiteLLM key created or reused by a settings save.
            gateway_on = await customer_gateway_hooks.gateway_enabled_for_org(org_id)
            if managed_config is not None and not gateway_on:
                fallback_api_key = (
                    org_member.llm_api_key
                    if not org._llm_api_key
                    and not org_member.has_custom_llm_api_key
                    and org_member._llm_api_key
                    else None
                )
                await self._ensure_api_key(
                    item,
                    str(org_id),
                    openhands_type=managed_config.openhands_type,
                    fallback_api_key=fallback_api_key,
                )
                item.sync_active_profile_from_settings()
                self._strip_managed_profile_api_keys(item)

            # Per-user save (POST /api/v1/settings), callable by any member, so
            # it writes this member's row only. Org-wide defaults go through the
            # permission-gated ``POST /orgs/app``.
            effective_agent_settings_diff = self._get_persisted_agent_settings(item)
            agent_settings_update = {
                key: value
                for key, value in effective_agent_settings_diff.items()
                if key not in MEMBER_PRIVATE_AGENT_KEYS
            }

            kwargs = item.model_dump(context={'expose_secrets': True})
            kwargs.pop('agent_settings', None)
            kwargs.pop('conversation_settings', None)
            kwargs.pop('user_consents_to_analytics', None)
            # Display/launch only. The switch itself is an ``Org`` column,
            # written through the permission-gated org settings PATCH.
            kwargs.pop('org_verification_requirement', None)
            # ``memory_context`` is written exclusively by the
            # MemoryChangeCallbackProcessor; a normal settings save must not
            # clobber it with the (possibly stale) value on the Settings object.
            kwargs.pop('memory_context', None)

            kwargs.pop('registered_marketplaces', None)
            for key, value in kwargs.items():
                if hasattr(user, key):
                    setattr(user, key, value)
                if key in ('search_api_key', 'sandbox_api_key') and (
                    item._loaded_agent is None or key in item._submitted_settings
                ):
                    setattr(org, key, value)

            current_member_llm_api_key = item_llm.api_key if item_llm else None
            if isinstance(current_member_llm_api_key, str):
                current_member_llm_api_key = SecretStr(current_member_llm_api_key)
            org_default_llm_api_key = org.llm_api_key
            org_default_llm_api_key_raw = (
                org_default_llm_api_key.get_secret_value()
                if org_default_llm_api_key
                else None
            )
            current_member_llm_api_key_raw = (
                current_member_llm_api_key.get_secret_value()
                if current_member_llm_api_key
                else None
            )

            # Customer-gateway orgs: inference keys live only in the gateway tables
            # (operator CLI). A save must not fan a key out to other members or
            # persist an entered key or inference bearer into legacy key rows.
            if gateway_on:
                stored = org_member.llm_api_key
                stored_raw = stored.get_secret_value() if stored else None
                if managed_config is None and current_member_llm_api_key_raw not in (
                    None,
                    stored_raw,
                ):
                    raise HTTPException(
                        409,
                        detail={
                            'code': 'customer_gateway_llm_key_managed',
                            'message': 'LLM credentials for this organization are '
                            'managed by its inference gateway administrator.',
                        },
                    )
            else:
                # A non-managed (BYOR) key is the org's key for the shared
                # provider, so it does reach every member row.
                await OrgMemberStore.update_all_members_settings_async(
                    session,
                    org_id,
                    OrgMemberSettingsUpdate(
                        llm_api_key=(
                            current_member_llm_api_key
                            if managed_config is None
                            else None
                        ),
                    ),
                )

            member_mcp_config = org_member.effective_mcp_config
            before = item._loaded_agent
            if any(edit.path[0] == 'agent_settings' for edit in item._member_edits):
                org_member.agent_settings_diff = edited_agent
            elif before is None or before.get(
                'agent_kind'
            ) != agent_settings_update.get('agent_kind'):
                org_member.agent_settings_diff = agent_settings_update
            else:
                owned = drop_retired_tool_switches(org_member.agent_settings_diff)
                for private_key in MEMBER_PRIVATE_AGENT_KEYS:
                    owned.pop(private_key, None)
                if any(
                    key in org_member.agent_settings_diff
                    for key in RETIRED_TOOL_SWITCHES
                ):
                    owned['tools'] = before['tools']
                    owned['schema_version'] = before['schema_version']
                owned = retain_changed_leaves(
                    owned, before, agent_settings_update, item.agent_settings
                )
                if owned.get('tools') == [] and before.get('tools') != []:
                    owned['schema_version'] = agent_settings_update['schema_version']
                org_member.agent_settings_diff = owned
            org_member.conversation_settings_diff = effective_conversation_diff
            org_member.title_llm_profile = item.title_llm_profile
            if item._mcp_config_updated:
                org_member.mcp_config = self._get_persisted_mcp_config(item)
            elif org_member.mcp_config is None and member_mcp_config is not None:
                try:
                    org_member.mcp_config = serialize_mcp_config(member_mcp_config)
                except Exception:
                    logger.warning(
                        'Failed to normalize persisted member MCP config for user %s; '
                        'preserving the encrypted value unchanged',
                        self.user_id,
                        exc_info=True,
                    )
                    org_member.mcp_config = member_mcp_config

            if gateway_on:
                pass
            elif managed_config is not None and current_member_llm_api_key is not None:
                # Managed/proxy key — store on this member but mark as org-managed
                org_member.llm_api_key = current_member_llm_api_key  # type: ignore[assignment]
                org_member.has_custom_llm_api_key = False
            elif current_member_llm_api_key_raw is not None:
                # BYOR: member supplied their own (non-managed) API key
                org_member.llm_api_key = current_member_llm_api_key  # type: ignore[assignment]
                org_member.has_custom_llm_api_key = True
            elif org_default_llm_api_key_raw is not None:
                # No member key, falling back to org default
                org_member.has_custom_llm_api_key = False

            await session.commit()

    @classmethod
    async def get_instance(  # type: ignore[override]
        cls,
        user_id: str,
        effective_org_id: UUID | None = None,
    ) -> SaasSettingsStore:
        """Get a SaasSettingsStore instance for the given user.

        Args:
            user_id: Keycloak user id.
            effective_org_id: Optional org id resolved from the request
                (see SaasUserAuth.get_effective_org_id). When None the
                store falls back to ``user.current_org_id`` to preserve
                legacy behavior for background / non-request callers.

        TODO: This method should be replaced with dependency injection.
        """
        logger.debug(f'saas_settings_store.get_instance::{user_id}')
        return SaasSettingsStore(user_id, effective_org_id=effective_org_id)

    async def get_org_marketplaces(self, user_id: str | None) -> list[dict]:
        """Load raw organization registrations for per-entry marketplace composition."""
        if not user_id:
            return []
        try:
            user = await UserStore.get_user_by_id(user_id)
            if not user:
                return []
            org_id = self.effective_org_id or user.current_org_id
            if not org_id:
                return []
            org = await OrgStore.get_org_by_id(UUID(str(org_id)))
            return (org.registered_marketplaces or []) if org else []
        except Exception:
            logger.exception('Error fetching org marketplaces', stack_info=True)
            return []

    async def _ensure_api_key(
        self,
        item: Settings,
        org_id: str,
        openhands_type: bool = False,
        fallback_api_key: SecretStr | None = None,
    ) -> None:
        """Generate and set the OpenHands API key for the given settings.

        First checks if an existing key exists for the user and verifies it
        is valid in LiteLLM. If valid, reuses it. Otherwise, generates a new key.
        """
        llm = agent_llm(item.agent_settings)
        if llm is None:  # ACP agents make their own model calls
            return
        if not await is_litellm_enabled():
            # LiteLLM is disabled deployment-wide: there is no gateway to
            # generate, verify, or rotate a key against. A managed
            # (openhands/* or LiteLLM-proxy) model is virtually every
            # existing member's default, so without this guard *any*
            # settings save would otherwise unconditionally try to mint a
            # key and raise ``ValueError`` out of
            # ``LiteLlmManager.generate_key`` -- caught by
            # ``store_settings``'s generic exception handler as an opaque
            # 500. Leave the existing key field untouched (whatever it
            # already decrypted to, including an empty key) rather than
            # attempting any LiteLLM call.
            logger.info(
                'saas_settings_store:ensure_api_key:skipped_litellm_disabled',
                extra={'user_id': self.user_id, 'org_id': org_id},
            )
            return

        # A ``SecretStr`` can wrap a Python ``None`` (e.g. a pre-existing
        # member row created before an LLM key was ever assigned, such as a
        # user provisioned while ENABLE_LEGACY_LITELLM was off). ``bool()``/``len()``
        # on that value raises inside pydantic rather than reporting "empty",
        # so route both the settings value and the fallback through
        # ``has_real_api_key`` -- the same "is this actually set" check
        # ``llm_api_key_is_set``/``llm_profiles`` already use -- instead of a
        # bare truthiness check.
        item_api_key = llm.api_key if has_real_api_key(llm.api_key) else None
        llm_api_key = item_api_key or (
            fallback_api_key if has_real_api_key(fallback_api_key) else None
        )
        logger.info(
            'saas_settings_store:ensure_api_key:evaluate',
            extra={
                'user_id': self.user_id,
                'org_id': org_id,
                'openhands_type': openhands_type,
                'has_api_key': llm_api_key is not None,
                'used_fallback_api_key': item_api_key is None
                and llm_api_key is not None,
            },
        )

        if not llm_api_key:
            logger.info(
                'saas_settings_store:ensure_api_key:missing_api_key',
                extra={'user_id': self.user_id, 'org_id': org_id},
            )
            key_alias = get_openhands_cloud_key_alias(self.user_id, org_id)
            await LiteLlmManager.delete_key_by_alias(key_alias=key_alias)
            generated_key = await LiteLlmManager.generate_key(
                self.user_id,
                org_id,
                key_alias,
                {'type': 'openhands'} if openhands_type else None,
            )
            llm.api_key = SecretStr(generated_key)
            logger.info(
                'saas_settings_store:store:generated_openhands_key',
                extra={
                    'user_id': self.user_id,
                    'org_id': org_id,
                    'openhands_type': openhands_type,
                },
            )
            return

        llm.api_key = llm_api_key
        existing_key_valid = await LiteLlmManager.verify_existing_key(
            llm_api_key.get_secret_value(),  # type: ignore[union-attr]
            self.user_id,
            org_id,
            openhands_type=openhands_type,
        )
        logger.info(
            'saas_settings_store:ensure_api_key:verify_existing_key',
            extra={
                'user_id': self.user_id,
                'org_id': org_id,
                'openhands_type': openhands_type,
                'existing_key_valid': existing_key_valid,
            },
        )

        # First, check if our current key is valid
        if not existing_key_valid:
            # Both branches mint one managed key per (user, org) under the same
            # deterministic alias, deleting any prior key first — so switching
            # the default to/from an openhands/* model never orphans a key.
            key_alias = get_openhands_cloud_key_alias(self.user_id, org_id)
            await LiteLlmManager.delete_key_by_alias(key_alias=key_alias)
            generated_key = await LiteLlmManager.generate_key(
                self.user_id,
                org_id,
                key_alias,
                {'type': 'openhands'} if openhands_type else None,
            )

            llm.api_key = SecretStr(generated_key)
            logger.info(
                'saas_settings_store:store:generated_openhands_key',
                extra={
                    'user_id': self.user_id,
                    'org_id': org_id,
                    'openhands_type': openhands_type,
                },
            )

    async def get_current_managed_llm_key(
        self, *, llm: LLM | None = None
    ) -> str | None:
        """Return the acting member's current managed key, if effective config uses it.

        This is intentionally stricter than ``load()``'s effective-key resolution:
        org-level keys and member BYOK/custom keys are treated as non-managed for
        this helper because rotating the member managed key would not affect the
        effective key used at runtime.

        ``llm`` overrides the LLM whose managed-ness gates the lookup. The launch
        LLM can differ from the member's active profile (an Agent Profile's
        ``llm_profile_ref`` or a per-launch ``llm_profile``), so conversation
        start passes the LLM it is about to launch.
        """
        if llm is None:
            settings = await self.load()
            if settings is None:
                return None
            llm = agent_llm(settings.agent_settings)
        if llm is None:  # ACP agents make their own model calls
            return None
        if (
            managed_llm_key_config_from_model(
                llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
            )
            is None
        ):
            return None

        async with a_session_maker() as session:
            result = await session.execute(
                select(User)
                .options(joinedload(User.org_members))
                .filter(User.id == uuid.UUID(self.user_id))
            )
            user = result.scalars().first()
            if user is None:
                return None

            org_id = self._resolve_org_id(user)
            org = await session.get(Org, org_id)
            if org is None or org._llm_api_key:
                return None

            org_member = next(
                (om for om in user.org_members if om.org_id == org_id), None
            )
            if (
                org_member is None
                or org_member.has_custom_llm_api_key
                or not org_member._llm_api_key
            ):
                return None
            return org_member.llm_api_key.get_secret_value()

    async def resolve_valid_managed_llm_key(self) -> str | None:
        """Return a currently-valid managed key for this user/org, rotating if stale.

        Backs the sandbox-facing refresh endpoint: an agent that hits a 401 with
        a stale managed proxy key can re-resolve it and retry in place (#5189).
        Returns the current key when it still verifies, otherwise force-rotates
        and returns the replacement. Returns ``None`` for non-managed / BYOK
        configs and when no valid key can be produced, so the caller surfaces the
        original auth error instead of masking it with a fresh one.
        """
        current = await self.get_current_managed_llm_key()
        if current and await LiteLlmManager.verify_key(current, self.user_id):
            return current

        # Missing or stale managed key: rotate. rotate_managed_llm_key() rejects
        # non-managed / BYOK configs (non-ROTATED status), so this never mints a
        # key for a config that should not have one. Pass only_if_current so an
        # overlapping refresh from another sandbox that already rotated the key
        # is reused instead of rotated again — otherwise two sandboxes could
        # keep resetting each other's freshly-minted key in a loop (#439).
        rotation = await self.rotate_managed_llm_key(only_if_current=current)
        if rotation.status != ManagedLlmKeyStatus.ROTATED or not rotation.new_key:
            return None

        if rotation.old_key and rotation.old_key != rotation.new_key:
            try:
                await LiteLlmManager.delete_key(rotation.old_key)
            except Exception:
                logger.warning(
                    'saas_settings_store:resolve_valid_managed_llm_key:'
                    'delete_old_failed',
                    extra={'user_id': self.user_id},
                    exc_info=True,
                )
        return rotation.new_key

    async def clear_stale_org_level_llm_key_if_managed(self) -> bool:
        """Heal orgs left in the broken state from #421/#425.

        ``org._llm_api_key`` only ever holds a BYOR/org-custom key (managed keys
        live per-member), so it must be ``None`` whenever the active default is
        managed. A prior bug persisted a stale BYOR key there and never cleared
        it on switch-back, shadowing the rotated member key at launch (#421).
        PR #425 prevents *new* occurrences; this restores already-broken orgs.

        Returns ``True`` when it cleared a stale key (caller should rotate the
        member's managed key so the effective key flips off the stale value).
        Legit BYOR-active orgs are never touched — the managed classifier is
        false for them, so the field is left intact.
        """
        settings = await self.load()
        if settings is None:
            return False

        llm = agent_llm(settings.agent_settings)
        if llm is None:  # ACP agents make their own model calls
            return False
        if (
            managed_llm_key_config_from_model(
                llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
            )
            is None
        ):
            return False

        async with a_session_maker() as session:
            result = await session.execute(
                select(User)
                .options(joinedload(User.org_members))
                .filter(User.id == uuid.UUID(self.user_id))
            )
            user = result.scalars().first()
            if user is None:
                return False

            org_id = self._resolve_org_id(user)
            org = await session.get(Org, org_id)
            if org is None or not org._llm_api_key:
                return False

            logger.info(
                'saas_settings_store:clear_stale_org_level_llm_key',
                extra={'user_id': self.user_id, 'org_id': str(org_id)},
            )
            org._llm_api_key = None
            await session.commit()
            return True

    async def rotate_managed_llm_key(
        self,
        *,
        only_if_current: str | None = None,
        llm: LLM | None = None,
        replace_custom_key: bool = False,
    ) -> ManagedLlmKeyRotation:
        """Rotate the managed LiteLLM/OpenHands key for this user/org.

        Centralizes the managed-key lifecycle so callers (e.g. the API-key
        refresh endpoint) don't re-implement it. The effective LLM config is
        resolved through ``load()`` (org defaults merged with the member
        diff, with org-default precedence), so non-managed configs — member
        BYOK or org-level BYOK pointing at a third-party base_url — are
        rejected before any key is generated.

        Concurrency safety (enterprise#439). The mutation runs under a per-org
        transaction advisory lock, so two rotations for the same org serialize
        instead of interleaving. Within the lock the current key is re-read and
        the shared alias is cleared (``delete_key_by_alias``) before the
        replacement is minted under the same alias. The #439 root cause was this
        by-alias delete running *unserialized*: an overlapping rotation wiped a
        key another had just minted and handed to a sandbox, leaving an orphaned
        token (``token_not_found_in_db`` 401). Under the advisory lock the delete
        can no longer race a concurrent rotation's freshly-minted key, and
        ``only_if_current`` (below) stops an overlapping refresh from rotating a
        key already handed to a sandbox. LiteLLM enforces unique key aliases, so
        the alias must be freed before minting; clearing by alias (rather than
        only the specific previous key) also self-heals a divergent alias — e.g.
        after a rotation whose LiteLLM key was minted but whose DB commit failed
        — which would otherwise wedge every future rotation on a unique-alias
        conflict.

        ``only_if_current`` makes stale-key refresh idempotent: pass the key the
        caller observed as stale, and if a concurrent rotation already replaced
        it under the lock, this returns that fresh key instead of rotating again
        (which would delete the key that rotation just handed to a sandbox).
        Leave it ``None`` for an unconditional (forced) rotation.

        The replacement key is persisted on the acting member's row in the
        same session used to load it, so a member that disappears mid-rotation
        is reported explicitly (``MISSING_MEMBER``) rather than silently
        swallowed. The previous key token is returned for best-effort cleanup.

        ``llm`` overrides the LLM used to classify the key as managed, as in
        ``get_current_managed_llm_key``: conversation start passes the launch
        LLM, which an Agent Profile or a per-launch ``llm_profile`` can point at
        a managed profile while the member's active profile is BYOR.

        ``replace_custom_key`` mints a managed key for a member whose slot holds
        a custom key (``has_custom_llm_api_key``) instead of returning ``BYOK``:
        a custom key belongs to another provider and can never serve a managed
        launch. If a concurrent start already replaced it, the managed key now
        in the slot is returned instead of rotating again. An org-level key
        (``org._llm_api_key``) still returns ``BYOK``.
        """
        if llm is None:
            settings = await self.load()
            if settings is None:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.MISSING_MEMBER)
            llm = agent_llm(settings.agent_settings)
        if llm is None:  # ACP agents make their own model calls
            return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.NOT_MANAGED)
        config = managed_llm_key_config_from_model(
            llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
        )
        if config is None:
            return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.NOT_MANAGED)

        old_key: str | None = None
        new_key: str | None = None
        org_id_str: str | None = None
        async with a_session_maker() as session:
            result = await session.execute(
                select(User)
                .options(joinedload(User.org_members))
                .filter(User.id == uuid.UUID(self.user_id))
            )
            user = result.scalars().first()
            if user is None:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.MISSING_MEMBER)

            org_id = self._resolve_org_id(user)
            org_id_str = str(org_id)

            # Serialize managed-key rotation per org. The lock is held until the
            # transaction ends (commit/rollback), covering the read of the
            # current key through the persist of the new one.
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:lock_key)'),
                {'lock_key': _org_rotation_advisory_lock_key(org_id_str)},
            )
            # Re-read under the lock so a concurrent rotation's committed key is
            # visible (READ COMMITTED); the rows above were loaded before it.
            session.expire_all()
            result = await session.execute(
                select(User)
                .options(joinedload(User.org_members))
                .filter(User.id == uuid.UUID(self.user_id))
            )
            user = result.scalars().first()
            if user is None:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.MISSING_MEMBER)

            org = await session.get(Org, org_id)
            if org is None:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.MISSING_MEMBER)
            if org._llm_api_key:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.BYOK)

            org_member = next(
                (om for om in user.org_members if om.org_id == org_id), None
            )
            if org_member is None:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.MISSING_MEMBER)

            if org_member.has_custom_llm_api_key and not replace_custom_key:
                return ManagedLlmKeyRotation(status=ManagedLlmKeyStatus.BYOK)

            existing_key = org_member.llm_api_key if org_member._llm_api_key else None
            old_key = existing_key.get_secret_value() if existing_key else None

            # Idempotency: a concurrent rotation already replaced the key we were
            # asked to refresh. Reuse it rather than rotating again (which would
            # delete the key that rotation just handed to a sandbox). Likewise a
            # custom key a concurrent start already replaced with a managed one.
            if (
                only_if_current is not None
                and old_key is not None
                and old_key != only_if_current
            ) or (
                replace_custom_key and old_key and not org_member.has_custom_llm_api_key
            ):
                logger.info(
                    'saas_settings_store:rotate_managed_llm_key:skipped_concurrent',
                    extra={'user_id': self.user_id, 'org_id': org_id_str},
                )
                return ManagedLlmKeyRotation(
                    status=ManagedLlmKeyStatus.ROTATED,
                    old_key=old_key,
                    new_key=old_key,
                    openhands_type=config.openhands_type,
                )

            # Delete-then-generate under the lock. LiteLLM requires unique key
            # aliases, so the shared alias must be freed before the replacement
            # is minted under the same alias. ``delete_key_by_alias`` is safe
            # here because the per-org advisory lock serializes rotations (the
            # #439 root cause was this by-alias delete running unserialized) and
            # ``only_if_current`` above stops an overlapping refresh from
            # deleting a key already handed to a sandbox. Clearing by alias
            # (rather than only the specific previous key) also self-heals a
            # divergent alias — e.g. after a rotation whose LiteLLM key was
            # minted but whose DB commit failed — which would otherwise wedge
            # every future rotation on a unique-alias conflict.
            key_alias = get_openhands_cloud_key_alias(self.user_id, org_id_str)
            try:
                await LiteLlmManager.delete_key_by_alias(key_alias=key_alias)
            except Exception:
                logger.warning(
                    'saas_settings_store:rotate_managed_llm_key:old_key_cleanup_failed',
                    extra={'user_id': self.user_id, 'org_id': org_id_str},
                    exc_info=True,
                )

            generated_key = await LiteLlmManager.generate_key(
                self.user_id,
                org_id_str,
                key_alias,
                {'type': 'openhands'} if config.openhands_type else None,
            )
            new_key = generated_key

            org_member.llm_api_key = SecretStr(generated_key)
            org_member.has_custom_llm_api_key = False
            await session.commit()

            logger.info(
                'saas_settings_store:rotate_managed_llm_key:rotated',
                extra={'user_id': self.user_id, 'org_id': org_id_str},
            )

        return ManagedLlmKeyRotation(
            status=ManagedLlmKeyStatus.ROTATED,
            old_key=old_key,
            new_key=new_key,
            openhands_type=config.openhands_type,
        )
