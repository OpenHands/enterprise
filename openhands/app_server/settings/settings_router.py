"""Settings router for OpenHands App Server.

This module provides the V1 API routes for user settings under /api/v1/settings.
"""

import asyncio
import os
from collections import defaultdict
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, ValidationError

from openhands.agent_server.profiles_router import ValidateProfileResponse
from openhands.analytics import get_analytics_service
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    ProviderType,
)
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_store import SecretsStore
from openhands.app_server.settings.llm_profile_validation import (
    check_rate_limit,
    check_stored_key_endpoint,
    check_target,
    get_provider_connections,
    ping_llm,
    stored_key_owner,
)
from openhands.app_server.settings.llm_profiles import (
    ProfileAlreadyExistsError,
    ProfileLimitExceededError,
    ProfileNotFoundError,
    StrictLLM,
    detach_provider_connection,
    has_real_api_key,
    resolve_profile_llm,
)
from openhands.app_server.settings.marketplace_composition import (
    compose_marketplaces,
    duplicate_marketplace_names,
    get_instance_default_marketplaces,
)
from openhands.app_server.settings.provider_connections import (
    ProviderConnectionNotFoundError,
)
from openhands.app_server.settings.settings_models import (
    GETSettingsModel,
    Settings,
)
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.settings.verification_requirement import (
    MEMBER_VERIFICATION_REQUIRED_MESSAGE,
    VerificationRequirementError,
)
from openhands.app_server.shared import server_config
from openhands.app_server.user_auth import (
    get_provider_tokens,
    get_secrets_store,
    get_user_id,
    get_user_settings,
    get_user_settings_store,
    reject_service_account,
)
from openhands.app_server.user_auth.user_auth import UserAuth, get_user_auth
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.llm import (
    MASKED_API_KEY,
    get_provider_api_base,
    is_openhands_model,
    reject_openhands_api_key_as_llm_key,
    resolve_llm_base_url,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.llm import LLM
from openhands.sdk.settings import (
    ConversationSettings,
    OpenHandsAgentSettings,
    export_agent_settings_schema,
)

LITE_LLM_API_URL = os.environ.get(
    'LITE_LLM_API_URL', 'https://llm-proxy.app.all-hands.dev'
)


def _sanitize_cloud_analytics_consent_override(
    payload: dict[str, Any],
) -> JSONResponse | None:
    """Reject attempts to override TOS-derived analytics consent in SaaS."""
    if (
        server_config.app_mode != AppMode.SAAS
        or 'user_consents_to_analytics' not in payload
    ):
        return None

    if payload['user_consents_to_analytics'] is not True:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={'error': 'Analytics consent is controlled by TOS in cloud mode.'},
        )

    payload.pop('user_consents_to_analytics', None)
    return None


def _get_instance_default_marketplaces() -> list[dict[str, Any]]:
    """Instance-level default marketplaces from the environment.

    Thin wrapper over :func:`marketplace_composition.get_instance_default_marketplaces`
    (the single source of truth), kept for import stability.
    """
    return get_instance_default_marketplaces()


def _merge_marketplaces(
    instance_marketplaces: list[dict[str, Any]],
    org_marketplaces: list[dict[str, Any]],
    user_marketplaces: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compose marketplaces across scopes, keyed on ``name`` (additive).

    Thin wrapper over :func:`marketplace_composition.compose_marketplaces`.
    Returns ``(inherited, personal)`` as JSON-ready dicts (instance + org are
    inherited/read-only; user-only names are personal).
    """
    composed = compose_marketplaces(
        instance_marketplaces, org_marketplaces, user_marketplaces
    )
    return (
        [mp.model_dump(mode='json') for mp in composed.inherited],
        [mp.model_dump(mode='json') for mp in composed.personal],
    )


# Create router with /api/v1/settings prefix
router = APIRouter(
    prefix='/settings',
    tags=['Settings'],
    dependencies=get_dependencies(),
)


def _reject_openhands_api_key_payload(payload: dict[str, Any]) -> None:
    """Raise when the payload sets an OpenHands API key as the LLM key."""
    reject_openhands_api_key_as_llm_key(payload.get('llm_api_key'))
    diff = payload.get('agent_settings_diff')
    llm_diff = diff.get('llm') if isinstance(diff, dict) else None
    if isinstance(llm_diff, dict):
        reject_openhands_api_key_as_llm_key(llm_diff.get('api_key'))


def _post_merge_llm_fixups(settings: Settings) -> None:
    """Apply LLM-specific fixups after merging settings.

    Delegates the empty-string → cleared and provider-default inference
    rules to :func:`openhands.app_server.utils.llm.resolve_llm_base_url` so the
    personal-save and enterprise org-defaults paths stay in lockstep.
    """
    if not isinstance(settings.agent_settings, OpenHandsAgentSettings):
        return
    llm = settings.agent_settings.llm
    llm.base_url = resolve_llm_base_url(
        model=llm.model,
        base_url=llm.base_url,
        managed_proxy_url=LITE_LLM_API_URL,
    )


async def _maybe_rotate_stale_managed_key(
    llm: LLM,
    settings_store: SettingsStore,
    user_id: str | None,
) -> LLM:
    """Best-effort verify-and-rotate for stale SaaS managed LiteLLM keys.

    Mirrors ``_maybe_refresh_managed_llm_key`` on the conversation service, but
    runs at *write* time (profile save/activate, settings store) so a user
    saving a profile that carries a dead managed key gets a fresh one
    transparently, instead of discovering the breakage at conversation start.

    Only acts when all of the following hold:
    - The store is a ``SaasSettingsStore`` (SaaS mode).
    - The LLM config routes to the managed OpenHands LiteLLM proxy
      (``managed_llm_key_config_from_model`` is not None).
    - The LLM carries a real (non-empty, non-masked) api_key.

    On an explicit auth failure from ``verify_key``, rotates the member's
    managed key and returns a copy of ``llm`` with the new key. Any error is
    swallowed — this must never block a settings save.
    """
    if user_id is None or not isinstance(llm, LLM) or not has_real_api_key(llm.api_key):
        return llm

    try:
        from storage.lite_llm_manager import (
            LiteLlmManager,  # type: ignore[import-not-found]
        )
        from storage.saas_settings_store import (  # type: ignore[import-not-found]
            ManagedLlmKeyStatus,
            SaasSettingsStore,
            managed_llm_key_config_from_model,
        )
    except ImportError:
        return llm

    if not isinstance(settings_store, SaasSettingsStore):
        return llm

    if (
        managed_llm_key_config_from_model(
            llm.model, llm.base_url, getattr(llm, 'provider_connection_id', None)
        )
        is None
    ):
        return llm

    raw_key = (
        llm.api_key.get_secret_value()
        if isinstance(llm.api_key, SecretStr)
        else str(llm.api_key)
    )
    if not raw_key or raw_key == MASKED_API_KEY:
        return llm

    try:
        if await LiteLlmManager.verify_key(raw_key, user_id):
            return llm
    except Exception:
        logger.warning(
            'settings:managed_key_verify_failed',
            exc_info=True,
            extra={'user_id': user_id, 'model': llm.model},
        )
        return llm

    try:
        # Pass the observed stale key so overlapping refreshes are idempotent:
        # if a concurrent start/write already rotated it, reuse that fresh key
        # instead of rotating again and orphaning a sandbox's key
        # (enterprise#439).
        rotation = await settings_store.rotate_managed_llm_key(only_if_current=raw_key)
    except Exception:
        logger.warning(
            'settings:managed_key_rotate_failed',
            exc_info=True,
            extra={'user_id': user_id, 'model': llm.model},
        )
        return llm

    if rotation.status == ManagedLlmKeyStatus.ROTATED and rotation.new_key:
        logger.info(
            'settings:managed_key_rotated_on_write',
            extra={'user_id': user_id, 'model': llm.model},
        )
        return llm.model_copy(update={'api_key': SecretStr(rotation.new_key)})

    return llm


async def _launch_has_no_default_model(user_auth: UserAuth) -> bool | None:
    """Whether a conversation start would be refused for having no model.

    Applies the conversation-start guard to the same launch view it checks
    (the active Agent Profile resolved), for a launch without a per-request
    model or profile. ``None`` means unknown: the launch view failed to load.
    """
    if server_config.app_mode != AppMode.SAAS:
        return False
    from server.constants import (
        has_install_default_llm_model,
        is_unconfigured_install_llm,
    )

    if has_install_default_llm_model():
        return False
    try:
        launch_settings = await user_auth.get_user_settings(resolve_agent_profile=True)
    except Exception:
        logger.warning('settings:launch_view_unavailable', exc_info=True)
        return None
    if launch_settings is None:
        return None
    agent_settings = launch_settings.agent_settings
    if not isinstance(agent_settings, OpenHandsAgentSettings):
        return False
    llm = agent_settings.llm
    return is_unconfigured_install_llm(
        llm.model,
        llm.base_url,
        llm.api_key,
        getattr(llm, 'provider_connection_id', None),
    )


# NOTE: We use response_model=None for endpoints that return JSONResponse directly.
# This is because FastAPI's response_model expects a Pydantic model, but we're returning
# a response object directly. We document the possible responses using the 'responses'
# parameter and maintain proper type annotations for mypy.
@router.get(
    '',
    response_model=GETSettingsModel,
    responses={
        404: {'description': 'Settings not found', 'model': dict},
        401: {'description': 'Invalid token', 'model': dict},
    },
)
async def load_settings(
    provider_tokens: PROVIDER_TOKEN_TYPE | None = Depends(get_provider_tokens),
    settings_store: SettingsStore = Depends(get_user_settings_store),
    settings: Settings = Depends(get_user_settings),
    secrets_store: SecretsStore = Depends(get_secrets_store),
    user_id: str | None = Depends(get_user_id),
    user_auth: UserAuth = Depends(get_user_auth),
) -> GETSettingsModel | JSONResponse:
    """Load user settings.

    Retrieves the settings for the authenticated user, including LLM configuration,
    provider tokens, and other user preferences.

    Returns:
        GETSettingsModel: The user settings with token data

    Raises:
        404: Settings not found
        401: Invalid token
    """
    try:
        if not settings:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={'error': 'Settings not found'},
            )

        # On initial load, user secrets may not be populated with values migrated from settings store
        user_secrets = await invalidate_legacy_secrets_store(
            settings, settings_store, secrets_store
        )

        # If invalidation is successful, then the returned user secrets holds the most recent values
        git_providers = (
            user_secrets.provider_tokens if user_secrets else provider_tokens
        )

        provider_tokens_set: dict[ProviderType, str | None] = {}
        if git_providers:
            for provider_type, provider_token in git_providers.items():
                if provider_token.token or provider_token.user_id:
                    provider_tokens_set[provider_type] = provider_token.host

        settings_with_token_data = GETSettingsModel(
            **settings.model_dump(
                exclude={'secrets_store'}, context={'expose_secrets': True}
            ),
            llm_api_key_set=settings.llm_api_key_is_set,
            search_api_key_set=settings.search_api_key is not None
            and bool(settings.search_api_key),
            provider_tokens_set=provider_tokens_set,
            no_default_model=await _launch_has_no_default_model(user_auth),
        )

        # ACP settings have no ``llm``: the ACP agent makes its own model calls.
        resp_settings = settings_with_token_data.agent_settings
        if isinstance(settings.agent_settings, OpenHandsAgentSettings) and isinstance(
            resp_settings, OpenHandsAgentSettings
        ):
            llm = settings.agent_settings.llm
            resp_llm = resp_settings.llm
            normalized_base = (llm.base_url or '').rstrip('/')
            normalized_proxy = LITE_LLM_API_URL.rstrip('/')

            # If the base url matches the default for the provider, we don't send it
            # So that the frontend can display basic mode.
            if is_openhands_model(llm.model):
                if normalized_base == normalized_proxy:
                    resp_llm.base_url = None
            elif llm.model and llm.base_url == get_provider_api_base(llm.model):
                resp_llm.base_url = None

            resp_llm.api_key = None
        settings_with_token_data.search_api_key = None
        settings_with_token_data.sandbox_api_key = None

        # Marketplace composition: Instance -> Org -> User (additive, name-keyed).
        # ``inherited`` (instance + org) is read-only; ``personal`` is the user's
        # own set. Composition validates + dedupes defensively so a bad stored row
        # can never break settings loading.
        composed = compose_marketplaces(
            get_instance_default_marketplaces(),
            await settings_store.get_org_marketplaces(user_id),
            settings.registered_marketplaces,
        )
        settings_with_token_data.inherited_marketplaces = composed.inherited
        settings_with_token_data.registered_marketplaces = composed.personal

        return settings_with_token_data
    except Exception as e:
        logger.warning(f'Invalid token: {e}')
        # Get user_id from settings if available
        user_id = getattr(settings, 'user_id', 'unknown') if settings else 'unknown'
        logger.info(
            f'Returning 401 Unauthorized - Invalid token for user_id: {user_id}'
        )
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={'error': 'Invalid token'},
        )


@router.post(
    '',
    response_model=None,
    responses={
        200: {'description': 'Settings stored successfully', 'model': dict},
        422: {
            'description': 'Legacy nested settings keys are not accepted',
            'model': dict,
        },
        500: {'description': 'Error storing settings', 'model': dict},
    },
    dependencies=[Depends(reject_service_account)],
)
async def store_settings(
    payload: dict[str, Any],
    settings_store: SettingsStore = Depends(get_user_settings_store),
    user_id: str | None = Depends(get_user_id),
) -> JSONResponse:
    """Store user settings.

    Accepts a partial payload and deep-merges ``agent_settings_diff`` and
    ``conversation_settings_diff`` with the existing persisted values so that
    saving one settings page never overwrites fields owned by another.

    Returns:
        200: Settings stored successfully
        422: Legacy nested settings keys are rejected
        500: Error storing settings
    """
    legacy_nested_keys = sorted(
        key for key in ('agent_settings', 'conversation_settings') if key in payload
    )
    if legacy_nested_keys:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                'error': 'Use *_diff nested settings payloads instead of legacy keys',
                'keys': legacy_nested_keys,
            },
        )

    cloud_analytics_consent_error = _sanitize_cloud_analytics_consent_override(payload)
    if cloud_analytics_consent_error is not None:
        return cloud_analytics_consent_error

    try:
        _reject_openhands_api_key_payload(payload)
        existing_settings = await settings_store.load()
        settings = existing_settings.model_copy() if existing_settings else Settings()
        settings.update(payload)

        # When the user edits their marketplaces, reject names that duplicate each
        # other or collide with inherited (instance/org) names. Enforcing this on
        # write (the model validator does not run on model_copy/setattr) prevents a
        # bad row that would later break settings loading (self-lockout).
        if 'registered_marketplaces' in payload:
            inherited_names = [
                name
                for mp in (
                    *get_instance_default_marketplaces(),
                    *(await settings_store.get_org_marketplaces(user_id)),
                )
                if (name := mp.get('name'))
            ]
            conflicts = duplicate_marketplace_names(
                settings.registered_marketplaces, inherited_names
            )
            if conflicts:
                raise ValueError(
                    'Marketplace name(s) already in use or duplicated: '
                    + ', '.join(sorted(conflicts))
                )

        _post_merge_llm_fixups(settings)
        if isinstance(settings.agent_settings, OpenHandsAgentSettings):
            rotated = await _maybe_rotate_stale_managed_key(
                settings.agent_settings.llm, settings_store, user_id
            )
            object.__setattr__(settings.agent_settings, 'llm', rotated)
        settings.sync_active_profile_from_settings()

        if existing_settings:
            if 'search_api_key' not in payload and settings.search_api_key is None:
                settings.search_api_key = existing_settings.search_api_key
            if settings.user_consents_to_analytics is None:
                settings.user_consents_to_analytics = (
                    existing_settings.user_consents_to_analytics
                )
            if settings.disabled_skills is None:
                settings.disabled_skills = existing_settings.disabled_skills

        await settings_store.store(settings)

        # Analytics: track settings saved
        try:
            analytics = get_analytics_service()
            if analytics and user_id:
                from openhands.analytics.analytics_context import AnalyticsContext

                ctx = AnalyticsContext(
                    user_id=user_id,
                    consented=settings.user_consents_to_analytics is True,
                    org_id=None,
                    user=None,
                )

                settings_changed = list(payload.keys())
                analytics.track_settings_saved(
                    ctx=ctx,
                    settings_changed=settings_changed,
                )
        except Exception:
            logger.exception('analytics:settings_saved:failed', stack_info=True)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={'message': 'Settings stored'},
        )
    except VerificationRequirementError as e:
        # The org's *Require confirmation* floor: a member may not save weaker
        # verification settings than the organization default. Static public
        # copy only; the exception text is never returned.
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                'error': MEMBER_VERIFICATION_REQUIRED_MESSAGE,
                'code': e.code,
            },
        )
    except ValueError as e:
        # Validation errors (e.g., invalid marketplace data) return 400
        logger.warning(f'Settings validation error: {e}')
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={'error': str(e)},
        )
    except Exception as e:
        logger.warning(f'Something went wrong storing settings: {e}')
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={'error': 'Something went wrong storing settings'},
        )


@router.get('/agent-schema')
async def load_settings_schema() -> dict[str, Any]:
    """Load the schema for settings"""
    return export_agent_settings_schema().model_dump(mode='json')


@router.get('/conversation-schema')
async def load_conversation_settings_schema() -> dict[str, Any]:
    """Load the schema for conversations"""
    return ConversationSettings.export_schema().model_dump(mode='json')


async def invalidate_legacy_secrets_store(
    settings: Settings, settings_store: SettingsStore, secrets_store: SecretsStore
) -> Secrets | None:
    """We are moving `secrets_store` (a field from `Settings` object) to its own dedicated store
    This function moves the values from Settings to Secrets, and deletes the values in Settings
    While this function in called multiple times, the migration only ever happens once
    """
    if len(settings.secrets_store.provider_tokens.items()) > 0:
        user_secrets = Secrets(provider_tokens=settings.secrets_store.provider_tokens)
        await secrets_store.store(user_secrets)

        # Invalidate old tokens via settings store serializer
        invalidated_secrets_settings = settings.model_copy(
            update={'secrets_store': Secrets()}
        )
        await settings_store.store(invalidated_secrets_settings)

        return user_secrets

    return None


# ── LLM Profile endpoints ─────────────────────────────────────────

# Profile name constraints: alphanumerics + . _ - only, 1-64 chars. This
# blocks empty names, path-traversal fragments, slash-in-name routing
# ambiguity, and pathological long inputs. Applied via ``Path`` so FastAPI
# rejects the request before the handler runs.
_NAME_PATTERN = r'^[A-Za-z0-9._-]{1,64}$'
ProfileName = Annotated[
    str,
    Path(min_length=1, max_length=64, pattern=_NAME_PATTERN),
]

# Per-user asyncio lock serializing the read-modify-write cycle for profile
# writes. This eliminates the lost-update race between concurrent
# save/delete/activate calls *within a single worker process*. In
# multi-worker SaaS deployments, DB-level row locks or optimistic
# concurrency tokens are still required for full safety — but this closes
# the single-process hole. The dict grows with distinct user ids; acceptable
# because each lock is tiny and users are bounded per-process in practice.
_user_profile_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _profile_lock_key(user_id: str | None) -> str:
    return user_id or '<anonymous>'


class ProfileInfo(BaseModel):
    """Profile summary returned by the list endpoint.

    ``api_key_set`` follows the same convention as ``llm_api_key_set`` on
    the main settings response — the frontend uses it to show "key stored"
    without exposing (or accidentally round-tripping) a mask string.
    """

    name: str
    model: str | None = None
    base_url: str | None = None
    api_key_set: bool = False
    provider_connection_id: str | None = None


class ProfileListResponse(BaseModel):
    """Response body for listing profiles."""

    profiles: list[ProfileInfo]
    active_profile: str | None = None


class ProfileDetailResponse(BaseModel):
    """Response body for fetching a single profile.

    ``config.api_key`` is always ``None`` in the response; the sibling
    ``api_key_set`` bool reports whether a key is stored. This matches
    the ``/api/v1/settings`` convention and prevents the "GET → edit →
    POST" flow from poisoning the stored key with a mask string.
    """

    name: str
    config: dict[str, Any]
    api_key_set: bool = False


class ProfileMutationResponse(BaseModel):
    """Response body for save/delete operations."""

    name: str
    message: str


class ActivateProfileResponse(BaseModel):
    """Response body for activating a profile."""

    name: str
    message: str
    model: str | None = None


class RenameProfileRequest(BaseModel):
    """Request body for renaming a profile.

    ``new_name`` is validated against the same regex as the path-level
    ``{name}`` param so the two stay in sync.
    """

    new_name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        pattern=_NAME_PATTERN,
    )


class SaveProfileRequest(BaseModel):
    """Request body for saving a profile.

    If ``llm`` is provided, it is used as the profile config; otherwise the
    current ``agent_settings.llm`` is saved. The ``llm`` field is typed as
    :class:`StrictLLM`, which forbids unknown keys — so a typo like
    ``{"llm": {"custom_header": "x"}}`` returns 422 instead of being silently
    dropped.

    **Security note:** when ``llm.api_key`` is included in the request body,
    it is transmitted in plaintext over the wire and present in any request
    log or error trace that captures request bodies. ``SecretStr`` masks it
    in Pydantic reprs, but callers and operators should still avoid logging
    raw request bodies on this endpoint.
    """

    include_secrets: bool = True
    llm: StrictLLM | None = None
    # Set when the caller has no new key (UI key field left blank), so an
    # existing profile's stored key survives instead of the snapshotted active one.
    preserve_existing_api_key: bool = False


@router.get('/profiles', response_model=ProfileListResponse)
async def list_profiles(
    settings: Settings | None = Depends(get_user_settings),
) -> ProfileListResponse:
    """List all saved LLM profiles.

    Returns profile names with basic model info. API keys are never exposed.
    """
    if settings is None:
        return ProfileListResponse(profiles=[], active_profile=None)

    return ProfileListResponse(
        profiles=[
            ProfileInfo(**p)
            for p in settings.llm_profiles.summaries(managed_proxy_url=LITE_LLM_API_URL)
        ],
        active_profile=settings.llm_profiles.active,
    )


@router.get('/profiles/{name}', response_model=ProfileDetailResponse)
async def get_profile(
    name: ProfileName,
    settings: Settings | None = Depends(get_user_settings),
) -> ProfileDetailResponse:
    """Get a specific profile's configuration.

    Returns the full LLM config with ``api_key`` nulled out; the sibling
    ``api_key_set`` flag reports whether a key is stored.
    """
    profile = settings.llm_profiles.get(name) if settings is not None else None
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{name}' not found",
        )

    api_key_set = has_real_api_key(profile.api_key)
    config = profile.model_dump(mode='json')
    config['api_key'] = None  # never echo a mask; use api_key_set instead

    return ProfileDetailResponse(name=name, config=config, api_key_set=api_key_set)


@router.post(
    '/profiles/{name}',
    response_model=ProfileMutationResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
)
async def save_profile(
    name: ProfileName,
    request: Annotated[SaveProfileRequest | None, Body()] = None,
    user_id: str | None = Depends(get_user_id),
    settings_store: SettingsStore = Depends(get_user_settings_store),
) -> ProfileMutationResponse:
    """Save an LLM configuration as a named profile.

    If ``request.llm`` is supplied, it is saved as the profile's config.
    Otherwise the current ``agent_settings.llm`` is snapshotted. Existing
    profiles with the same name are overwritten.

    Runs inside a per-user lock to prevent lost updates between concurrent
    profile writes. Returns 409 if the user is already at the profile
    cap (:data:`MAX_PROFILES_PER_USER`).
    """
    if request is None:
        request = SaveProfileRequest()

    async with _user_profile_locks[_profile_lock_key(user_id)]:
        settings = await settings_store.load()
        if settings is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Settings not found',
            )

        existing = settings.llm_profiles.get(name)
        llm: LLM
        if request.llm is not None:
            llm = request.llm
            # Preserve the existing api_key when the caller omits it on
            # update (e.g. a frontend round-tripping a GET response where
            # the key was nulled out). Mirrors the deep-merge behaviour
            # the main ``POST /api/v1/settings`` relies on.
            if llm.api_key is None and existing is not None:
                if existing.api_key is not None:
                    llm = llm.model_copy(update={'api_key': existing.api_key})
        elif isinstance(settings.agent_settings, OpenHandsAgentSettings):
            llm = settings.agent_settings.llm
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='ACP agents have no LLM settings to save as a profile',
            )
        if request.preserve_existing_api_key and existing is not None:
            # Caller has no new key: keep the profile's stored key (even "no
            # key") instead of the snapshotted active-settings key.
            llm = llm.model_copy(update={'api_key': existing.api_key})

        # Resolve the profile's base_url (provider default / managed proxy)
        # before the managed-key check so the config is classified correctly.
        llm = llm.model_copy(
            update={
                'base_url': resolve_llm_base_url(
                    model=llm.model,
                    base_url=llm.base_url,
                    managed_proxy_url=LITE_LLM_API_URL,
                )
            }
        )
        llm = await _maybe_rotate_stale_managed_key(llm, settings_store, user_id)

        was_active = settings.llm_profiles.active == name
        try:
            settings.llm_profiles.save(
                name, llm, include_secrets=request.include_secrets
            )
        except ProfileLimitExceededError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        if was_active:
            settings.switch_to_profile(name)
        await settings_store.store(settings)

    return ProfileMutationResponse(name=name, message=f"Profile '{name}' saved")


class ValidateProfileRequest(BaseModel):
    """Request body for the pre-save LLM connection check.

    ``llm`` is merged over the caller's stored ``agent_settings.llm`` the way
    ``POST /api/v1/settings`` merges ``agent_settings_diff.llm``, so the
    settings page can send the same diff it is about to save; a full LLM
    config works too. ``preserve_existing_api_key`` has the meaning it has on
    ``SaveProfileRequest``.
    """

    llm: dict[str, Any] = Field(default_factory=dict)
    preserve_existing_api_key: bool = False


@router.post(
    '/profiles/{name}/validate',
    response_model=ValidateProfileResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(reject_service_account)],
    responses={
        422: {
            'description': (
                'Malformed draft, missing provider connection, a draft the '
                'app server does not check (managed models, subscription '
                'sign-in, loopback or link-local base URLs, a stored key sent '
                'to a different endpoint), or no verdict because the provider '
                'timed out or rate-limited the check'
            )
        },
        429: {'description': 'Per-user check limit reached'},
    },
)
async def validate_profile(
    name: ProfileName,
    request: Request,
    body: Annotated[ValidateProfileRequest | None, Body()] = None,
    user_id: str | None = Depends(get_user_id),
    settings: Settings | None = Depends(get_user_settings),
) -> ValidateProfileResponse:
    """Check a draft LLM profile with one bounded 1-token completion, before saving.

    Resolves the credentials a save + activation would use (typed key, the
    profile's stored key, the settings key, or the linked provider
    connection), then pings the provider from the app server. Nothing is
    persisted and the active profile is unchanged. Returns 200 with
    ``valid=false`` and a redacted ``error`` for auth, model and network
    failures; rate limits and timeouts give no verdict (422).
    """
    check_rate_limit(user_id)
    body = body or ValidateProfileRequest()
    stored = settings or Settings()

    draft = stored.model_copy()
    try:
        draft.update({'agent_settings_diff': {'llm': body.llm}})
    except (ValueError, ValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Invalid LLM config: {exc}',
        ) from exc
    if not isinstance(draft.agent_settings, OpenHandsAgentSettings) or not isinstance(
        stored.agent_settings, OpenHandsAgentSettings
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='ACP agents have no LLM settings to validate',
        )
    llm = draft.agent_settings.llm

    existing = stored.llm_profiles.get(name)
    if body.preserve_existing_api_key and existing is not None:
        llm = llm.model_copy(update={'api_key': existing.api_key})
    # Whose stored key the ping would send; ``None`` for a typed key or a
    # provider connection, which carry their own credentials.
    key_owner = (
        None
        if llm.provider_connection_id
        else stored_key_owner(llm, stored.agent_settings.llm, existing)
    )

    try:
        llm = resolve_profile_llm(
            llm,
            managed_proxy_url=LITE_LLM_API_URL,
            connections=await get_provider_connections(request),
            fallback_api_key=stored.agent_settings.llm.api_key,
            strict=True,
        )
    except ProviderConnectionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.profile_detail,
        ) from exc
    llm = detach_provider_connection(llm)

    if LITE_LLM_API_URL and llm.base_url == LITE_LLM_API_URL:
        # The server owns and rotates managed keys on save; a check here could
        # only fail on a stale key the save itself would replace.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='Managed OpenHands models are not checked before saving.',
        )
    await check_target(llm)
    if key_owner is not None:
        check_stored_key_endpoint(llm, key_owner, LITE_LLM_API_URL)
    return await ping_llm(name, llm)


@router.delete(
    '/profiles/{name}',
    response_model=ProfileMutationResponse,
    dependencies=[Depends(reject_service_account)],
)
async def delete_profile(
    name: ProfileName,
    user_id: str | None = Depends(get_user_id),
    settings_store: SettingsStore = Depends(get_user_settings_store),
) -> ProfileMutationResponse:
    """Delete a saved profile.

    Idempotent: returns success even if the profile didn't exist.
    """
    async with _user_profile_locks[_profile_lock_key(user_id)]:
        settings = await settings_store.load()
        if settings is not None and settings.delete_profile(name):
            await settings_store.store(settings)

    return ProfileMutationResponse(name=name, message=f"Profile '{name}' deleted")


@router.post(
    '/profiles/{name}/activate',
    response_model=ActivateProfileResponse,
    dependencies=[Depends(reject_service_account)],
)
async def activate_profile(
    name: ProfileName,
    user_id: str | None = Depends(get_user_id),
    settings_store: SettingsStore = Depends(get_user_settings_store),
) -> ActivateProfileResponse:
    """Switch ``agent_settings.llm`` to use a saved profile.

    Applies the same ``base_url`` fixups as ``POST /api/v1/settings``, so
    activating a profile that omits ``base_url`` still points at the
    provider's default endpoint.
    """
    async with _user_profile_locks[_profile_lock_key(user_id)]:
        settings = await settings_store.load()
        if settings is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile '{name}' not found",
            )

        try:
            settings.switch_to_profile(name)
        except ProfileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

        _post_merge_llm_fixups(settings)
        if isinstance(settings.agent_settings, OpenHandsAgentSettings):
            rotated = await _maybe_rotate_stale_managed_key(
                settings.agent_settings.llm, settings_store, user_id
            )
            object.__setattr__(settings.agent_settings, 'llm', rotated)
        settings.sync_active_profile_from_settings()
        await settings_store.store(settings)

    return ActivateProfileResponse(
        name=name,
        message=f"Switched to profile '{name}'",
        model=settings.llm_profiles.require(name).model,
    )


@router.post(
    '/profiles/{name}/rename',
    response_model=ProfileMutationResponse,
    dependencies=[Depends(reject_service_account)],
)
async def rename_profile(
    name: ProfileName,
    request: RenameProfileRequest,
    user_id: str | None = Depends(get_user_id),
    settings_store: SettingsStore = Depends(get_user_settings_store),
) -> ProfileMutationResponse:
    """Rename a saved profile.

    Preserves the stored LLM config (including the api_key) and the active
    flag if the renamed profile was active. Returns 409 if ``new_name`` is
    already in use by a different profile.
    """
    async with _user_profile_locks[_profile_lock_key(user_id)]:
        settings = await settings_store.load()
        if settings is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Settings not found',
            )
        try:
            settings.llm_profiles.rename(name, request.new_name)
        except ProfileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except ProfileAlreadyExistsError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        if settings.title_llm_profile == name:
            settings.title_llm_profile = request.new_name
        await settings_store.store(settings)

    return ProfileMutationResponse(
        name=request.new_name,
        message=f"Profile '{name}' renamed to '{request.new_name}'",
    )
