"""Store class for managing organizations."""

from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from openhands.app_server.settings.settings_models import (
    Settings,
    _load_persisted_agent_settings,
    _load_persisted_conversation_settings,
    agent_llm,
)
from openhands.app_server.settings.verification_requirement import (
    ADMIN_VERIFICATION_REQUIRED_MESSAGE,
    VerificationRequirementError,
)
from openhands.app_server.utils.jsonpatch_compat import deep_merge
from openhands.app_server.utils.llm import is_openhands_model
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.llm.exceptions import LLMContextWindowTooSmallError
from openhands.sdk.llm.llm import LLM
from openhands.sdk.llm.utils.openhands_provider import is_openhands_proxy_base_url
from openhands.sdk.settings import (
    AgentSettingsConfig,
    ConversationSettings,
    OpenHandsAgentSettings,
    apply_agent_settings_diff,
)
from openhands.sdk.tool.defaults import fold_retired_tool_switches
from server import constants
from server.constants import (
    DEFAULT_V1_ENABLED,
    LITE_LLM_API_URL,
    ORG_SETTINGS_VERSION,
    get_default_llm_api_key,
    get_default_llm_base_url,
    get_default_llm_model,
    has_install_default_llm_model,
    is_in_cluster_url,
)
from server.routes.org_models import (
    OrgSettingsValidationError,
    OrgUpdate,
    OrphanedUserError,
)
from storage.agent_profile_resolution import (
    check_org_default_provider_connection,
    org_default_provider_connection_id,
)
from storage.daily_sandbox_usage import DailySandboxUsage
from storage.database import a_session_maker
from storage.lite_llm_manager import (
    LiteLlmManager,
    get_openhands_cloud_key_alias,
    get_org_team_alias,
    is_litellm_enabled,
)
from storage.org import Org
from storage.org_budget_settings import OrgBudgetSettings
from storage.org_budget_threshold import OrgBudgetThreshold
from storage.org_default_settings import apply_configured_org_condenser_default
from storage.org_git_claim import OrgGitClaim
from storage.org_invitation import OrgInvitation
from storage.org_member import OrgMember
from storage.org_user_budget_override import OrgUserBudgetOverride
from storage.user import User
from storage.user_settings import UserSettings


@dataclass(frozen=True)
class OrgCondenserReconciliationResult:
    """Summary of org condenser max-token reconciliation."""

    updated_count: int
    skipped_agent_variant_count: int
    skipped_condenser_variant_count: int
    malformed_repaired_count: int


_ORG_SETTINGS_EXCLUDED_FIELDS = {
    'id',
    'name',
    'contact_name',
    'contact_email',
    'org_version',
    'llm_api_key',
}
_ORG_SETTINGS_FIELDS = {
    normalized
    for column in Org.__table__.columns
    if (normalized := column.name.lstrip('_')) not in _ORG_SETTINGS_EXCLUDED_FIELDS
}


class OrgStore:
    """Store for managing organizations."""

    @staticmethod
    async def _delete_litellm_user_best_effort(user_id: str, org_id: UUID) -> None:
        """Delete the LiteLLM user record without blocking org deletion."""
        try:
            await LiteLlmManager.delete_user(user_id)
        except Exception as exc:
            logger.warning(
                'Failed to delete LiteLLM user during org cascade cleanup',
                extra={'org_id': str(org_id), 'user_id': user_id, 'error': str(exc)},
            )

    @staticmethod
    def get_agent_settings_from_org(org: Org) -> AgentSettingsConfig:
        # Route through the shared SDK loader: it applies persisted-settings
        # migrations (incl. the legacy ``agent_kind: 'llm'`` -> ``'openhands'``
        # rename) and returns the actual variant. ACP settings are returned as
        # ``ACPAgentSettings``, not coerced into the OpenHands shape — that
        # coercion 500s on ACP's nullable ``agent_context``.
        return _load_persisted_agent_settings(dict(org.agent_settings))

    @staticmethod
    def get_conversation_settings_from_org(org: Org) -> ConversationSettings:
        return _load_persisted_conversation_settings(dict(org.conversation_settings))

    @staticmethod
    def sync_agent_settings(org: Org) -> None:
        org.agent_settings = dict(org.agent_settings)

    @staticmethod
    def sync_conversation_settings(org: Org) -> None:
        org.conversation_settings = dict(org.conversation_settings)

    @staticmethod
    async def create_org(
        kwargs: dict,
    ) -> Org:
        """Create a new organization."""
        async with a_session_maker() as session:
            org = Org(**kwargs)
            org.org_version = ORG_SETTINGS_VERSION
            agent_settings = org.agent_settings or {}
            llm_settings = agent_settings.get('llm', {})
            org.agent_settings = deep_merge(
                agent_settings,
                {
                    'llm': {
                        'model': llm_settings.get('model') or get_default_llm_model(),
                        'base_url': llm_settings.get('base_url')
                        or get_default_llm_base_url(),
                    }
                },
            )
            org.agent_settings = apply_configured_org_condenser_default(
                org.agent_settings
            )
            if org.v1_enabled is None:
                org.v1_enabled = DEFAULT_V1_ENABLED
            session.add(org)
            await session.commit()
            await session.refresh(org)
            return org

    @staticmethod
    async def reconcile_applicable_org_condenser_max_tokens(
        session: AsyncSession,
        *,
        max_tokens: int,
        overwrite_existing: bool,
    ) -> OrgCondenserReconciliationResult:
        """Reconcile org-level LLM-summarizing condenser token thresholds."""

        statement = text(
            """
            WITH candidate AS (
                SELECT id, COALESCE(agent_settings::jsonb, '{}'::jsonb) AS settings
                FROM org
            ),
            classified AS (
                SELECT
                    id,
                    settings,
                    CASE
                        WHEN settings ->> 'agent_kind' IS NOT NULL
                             AND settings ->> 'agent_kind' NOT IN ('openhands', 'llm')
                            THEN 'skipped_agent'
                        WHEN jsonb_typeof(settings -> 'condenser') = 'object'
                             AND settings -> 'condenser' ->> 'condenser_kind' IS NOT NULL
                             AND settings -> 'condenser' ->> 'condenser_kind' != 'llm_summarizing'
                            THEN 'skipped_condenser'
                        WHEN settings -> 'condenser' IS NOT NULL
                             AND jsonb_typeof(settings -> 'condenser') IS DISTINCT FROM 'object'
                            THEN 'malformed_applicable'
                        ELSE 'applicable'
                    END AS category
                FROM candidate
            ),
            to_update AS (
                SELECT
                    id,
                    category
                FROM classified
                WHERE category IN ('applicable', 'malformed_applicable')
                  AND (
                    (:overwrite_existing AND settings #> '{condenser,max_tokens}'
                        IS DISTINCT FROM to_jsonb(CAST(:max_tokens AS integer)))
                    OR ((NOT :overwrite_existing) AND NULLIF(
                        settings #> '{condenser,max_tokens}',
                        'null'::jsonb
                    ) IS NULL)
                  )
            ),
            -- Only the condenser subtree is written, built from the target
            -- row itself: under READ COMMITTED an UPDATE that waited on a
            -- concurrent writer evaluates SET against the row it committed, so
            -- the rest of agent_settings (e.g. an unlinked provider connection)
            -- is never replaced by the snapshot ``candidate`` read.
            updated AS (
                UPDATE org AS o
                SET
                    agent_settings = jsonb_set(
                        COALESCE(o.agent_settings::jsonb, '{}'::jsonb),
                        '{condenser}',
                        CASE
                            WHEN jsonb_typeof(o.agent_settings::jsonb -> 'condenser')
                                = 'object'
                                THEN jsonb_set(
                                    o.agent_settings::jsonb -> 'condenser',
                                    '{max_tokens}',
                                    to_jsonb(CAST(:max_tokens AS integer)),
                                    true
                                )
                            ELSE jsonb_build_object(
                                'condenser_kind', 'llm_summarizing',
                                'max_tokens', CAST(:max_tokens AS integer)
                            )
                        END,
                        true
                    )::json,
                    updated_at = now()
                FROM to_update
                WHERE o.id = to_update.id
                  AND (
                    (:overwrite_existing AND o.agent_settings::jsonb #> '{condenser,max_tokens}'
                        IS DISTINCT FROM to_jsonb(CAST(:max_tokens AS integer)))
                    OR ((NOT :overwrite_existing) AND NULLIF(
                        o.agent_settings::jsonb #> '{condenser,max_tokens}',
                        'null'::jsonb
                    ) IS NULL)
                  )
                RETURNING o.id, to_update.category
            )
            SELECT
                (SELECT count(*) FROM updated)::int AS updated_count,
                (SELECT count(*) FROM classified WHERE category = 'skipped_agent')::int
                    AS skipped_agent_variant_count,
                (SELECT count(*) FROM classified WHERE category = 'skipped_condenser')::int
                    AS skipped_condenser_variant_count,
                (SELECT count(*) FROM updated WHERE category = 'malformed_applicable')::int
                    AS malformed_repaired_count
            """
        )
        row = (
            (
                await session.execute(
                    statement,
                    {
                        'max_tokens': max_tokens,
                        'overwrite_existing': overwrite_existing,
                    },
                )
            )
            .mappings()
            .one()
        )
        return OrgCondenserReconciliationResult(
            updated_count=row['updated_count'],
            skipped_agent_variant_count=row['skipped_agent_variant_count'],
            skipped_condenser_variant_count=row['skipped_condenser_variant_count'],
            malformed_repaired_count=row['malformed_repaired_count'],
        )

    @staticmethod
    async def get_org_by_id(org_id: UUID) -> Org | None:
        """Get organization by ID."""
        async with a_session_maker() as session:
            result = await session.execute(select(Org).filter(Org.id == org_id))
            org = result.scalars().first()
        return await OrgStore._validate_org_version(org)

    @staticmethod
    async def enable_byor_export(org_id: UUID) -> Org | None:
        """Persist BYOR export enablement for an organization."""
        return await OrgStore._update_org_kwargs(
            org_id,
            {'byor_export_enabled': True},
        )

    @staticmethod
    async def set_org_status(org_id: UUID, status: str) -> Org | None:
        """Set organization lifecycle status (``active`` or ``suspended``)."""
        if status not in ('active', 'suspended'):
            raise ValueError(f'Invalid organization status: {status!r}')
        return await OrgStore._update_org_kwargs(org_id, {'status': status})

    @staticmethod
    async def get_orgs_by_ids(org_ids: list[UUID]) -> list[Org]:
        """Get multiple organizations by IDs in a single query.

        Args:
            org_ids: List of organization UUIDs to fetch.

        Returns:
            List of Org objects (may be fewer than input if some IDs don't exist).
        """
        if not org_ids:
            return []
        async with a_session_maker() as session:
            result = await session.execute(select(Org).filter(Org.id.in_(org_ids)))
            orgs = list(result.scalars().all())
        # Validate org versions for all returned orgs
        validated_orgs = []
        for org in orgs:
            validated = await OrgStore._validate_org_version(org)
            if validated:
                validated_orgs.append(validated)
        return validated_orgs

    @staticmethod
    async def get_current_org_from_keycloak_user_id(
        keycloak_user_id: str,
    ) -> Org | None:
        async with a_session_maker() as session:
            result = await session.execute(
                select(User)
                .options(joinedload(User.org_members))
                .filter(User.id == UUID(keycloak_user_id))
            )
            user = result.scalars().first()
            if not user:
                logger.warning(f'User not found for ID {keycloak_user_id}')
                return None
            org_id = user.current_org_id
            result = await session.execute(select(Org).filter(Org.id == org_id))
            org = result.scalars().first()
            if not org:
                logger.warning(
                    f'Org not found for ID {org_id} as the current org for user {keycloak_user_id}'
                )
                return None
            return await OrgStore._validate_org_version(org)

    @staticmethod
    async def get_org_by_name(name: str) -> Org | None:
        """Get organization by name."""
        async with a_session_maker() as session:
            result = await session.execute(select(Org).filter(Org.name == name))
            org = result.scalars().first()
        return await OrgStore._validate_org_version(org)

    @staticmethod
    async def get_default_org() -> Org | None:
        """Get the org flagged as the install's bootstrapped default org."""
        async with a_session_maker() as session:
            result = await session.execute(select(Org).filter(Org.is_default))
            org = result.scalars().first()
        return await OrgStore._validate_org_version(org)

    @staticmethod
    async def mark_org_as_default(org_id: UUID) -> Org | None:
        """Flag an org as the install's default org.

        Returns the org on success (or if already flagged). Returns None if
        the org does not exist or another org is already flagged (the partial
        unique index allows at most one default org).
        """
        async with a_session_maker() as session:
            result = await session.execute(select(Org).filter(Org.id == org_id))
            org = result.scalars().first()
            if not org:
                return None
            if not org.is_default:
                org.is_default = True
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    return None
        return org

    @staticmethod
    async def list_team_orgs(limit: int | None = None) -> list[Org]:
        """List orgs that are not personal workspaces (see count_team_orgs)."""
        async with a_session_maker() as session:
            stmt = select(Org).where(~select(User.id).where(User.id == Org.id).exists())
            if limit is not None:
                stmt = stmt.limit(limit)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    @staticmethod
    async def count_team_orgs() -> int:
        """Count orgs that are not personal workspaces.

        A personal workspace shares its id with its user, so team orgs are
        the orgs whose id has no matching user.
        """
        async with a_session_maker() as session:
            result = await session.execute(
                select(func.count())
                .select_from(Org)
                .where(~select(User.id).where(User.id == Org.id).exists())
            )
            return int(result.scalar() or 0)

    @staticmethod
    def _uses_managed_default_llm(org: Org) -> bool:
        """Whether the org's effective LLM is the managed default (not BYOK).

        A version-bump upgrade must only reset an org's ``llm.model``/``base_url``
        when it is still on the managed proxy default. BYOK orgs point at a
        third-party ``base_url`` (or a bare model), so the lazy bump must leave
        them untouched instead of aiming their custom config at the managed proxy.
        """
        llm = dict(org.agent_settings).get('llm') or {}
        model = llm.get('model')
        base_url = llm.get('base_url')

        if not isinstance(model, str):
            return False

        managed_base_url = (LITE_LLM_API_URL or '').rstrip('/')
        normalized_base_url = (
            base_url.rstrip('/') if isinstance(base_url, str) else None
        )

        # No gateway: ``openhands/`` on the public proxy is OpenHands Cloud with
        # the org's own key (BYOK), not a managed default to repair.
        if (
            is_openhands_model(model)
            and not constants.ENABLE_LEGACY_LITELLM
            and is_openhands_proxy_base_url(normalized_base_url)
        ):
            return False

        if normalized_base_url == managed_base_url:
            return True
        # The bundled proxy's URL, left behind after LiteLLM was turned off.
        gateway_off_proxy_url = not constants.ENABLE_LEGACY_LITELLM and (
            normalized_base_url is None or is_in_cluster_url(normalized_base_url)
        )
        # Public OpenHands provider model with no explicit (or a managed-host)
        # base_url is managed.
        if is_openhands_model(model):
            return (
                normalized_base_url is None
                or 'all-hands.dev' in normalized_base_url.lower()
                or gateway_off_proxy_url
            )
        return model.startswith('litellm_proxy/') and gateway_off_proxy_url

    @staticmethod
    def _needs_gateway_off_repair(org: Org) -> bool:
        """Whether the org still defaults to a LiteLLM model the deployment no longer serves."""
        model = (dict(org.agent_settings).get('llm') or {}).get('model')
        return OrgStore._uses_managed_default_llm(org) and (
            model != get_default_llm_model()
        )

    @staticmethod
    def _deployment_default_llm(
        gateway_enabled: bool,
    ) -> tuple[dict[str, Any], str | None]:
        """The deployment default LLM, plus the install key to share when there is no gateway."""
        llm = {'model': get_default_llm_model(), 'base_url': get_default_llm_base_url()}
        return llm, None if gateway_enabled else get_default_llm_api_key()

    @staticmethod
    async def _validate_org_version(org: Org | None) -> Org | None:
        """Check if we need to update org version."""
        gateway_enabled = await is_litellm_enabled()
        gateway_off_repair = not gateway_enabled and bool(
            org and OrgStore._needs_gateway_off_repair(org)
        )
        if org and (org.org_version < ORG_SETTINGS_VERSION or gateway_off_repair):
            org_kwargs: dict[str, Any] = {'org_version': ORG_SETTINGS_VERSION}
            # Only rewrite the default LLM config for orgs still on the managed
            # default; BYOK orgs keep their custom model/base_url on upgrade.
            # Without an install default a version bump keeps the stored model:
            # it may be a deliberate pick, and there is nothing to move it to.
            if OrgStore._uses_managed_default_llm(org) and (
                gateway_off_repair or has_install_default_llm_model()
            ):
                llm, shared_key = OrgStore._deployment_default_llm(gateway_enabled)
                org_kwargs['agent_settings_diff'] = {'llm': llm}
                # The org key outranks members' dead LiteLLM keys.
                if shared_key:
                    org_kwargs['llm_api_key'] = shared_key
            org = await OrgStore._update_org_kwargs(org.id, org_kwargs)
            # One-time, best-effort repair of a stale free-tier LiteLLM team
            # allowlist (the version bump is the once-per-org trigger). A
            # failed repair leaves the org upgraded but still 403ing exactly as
            # before, and is never retried on later loads.
            if org is not None:
                try:
                    await LiteLlmManager.ensure_free_team_models(str(org.id))
                except Exception:
                    logger.warning(
                        'Failed to repair free-tier LiteLLM team allowlist',
                        exc_info=True,
                        extra={'org_id': str(org.id)},
                    )
        return org

    @staticmethod
    async def list_orgs() -> list[Org]:
        """List all organizations."""
        async with a_session_maker() as session:
            result = await session.execute(select(Org))
            orgs = result.scalars().all()
            return list(orgs)

    @staticmethod
    async def get_user_orgs_paginated(
        user_id: UUID,
        page_id: str | None = None,
        limit: int = 100,
        name: str | None = None,
    ) -> tuple[list[Org], str | None]:
        """Get paginated list of organizations for a user.

        Args:
            user_id: User UUID
            page_id: Optional page ID (offset as string) for pagination
            limit: Maximum number of organizations to return
            name: Optional exact organization name filter

        Returns:
            Tuple of (list of Org objects, next_page_id or None)
        """
        async with a_session_maker() as session:
            # Build query joining OrgMember with Org
            query = (
                select(Org)
                .join(OrgMember, Org.id == OrgMember.org_id)
                .filter(OrgMember.user_id == user_id)
                .order_by(Org.name)
            )

            # Apply optional exact name filter
            if name is not None:
                query = query.filter(Org.name == name)

            # Apply pagination offset
            if page_id is not None:
                try:
                    offset = int(page_id)
                    query = query.offset(offset)
                except ValueError:
                    # If page_id is not a valid integer, start from beginning
                    offset = 0
            else:
                offset = 0

            # Fetch limit + 1 to check if there are more results
            query = query.limit(limit + 1)
            result = await session.execute(query)
            orgs = list(result.scalars().all())

            # Check if there are more results
            has_more = len(orgs) > limit
            if has_more:
                orgs = orgs[:limit]

            # Calculate next page ID
            next_page_id = None
            if has_more:
                next_page_id = str(offset + limit)

            # Validate org versions
            validated_orgs = []
            for org in orgs:
                if org:
                    validated = await OrgStore._validate_org_version(org)
                    if validated is not None:
                        validated_orgs.append(validated)

            return validated_orgs, next_page_id

    @staticmethod
    def _merge_and_validate_settings(
        current_settings: dict[str, Any],
        settings_diff: dict[str, Any],
        settings_type: type[OpenHandsAgentSettings] | type[ConversationSettings],
    ) -> AgentSettingsConfig | ConversationSettings:
        """Apply a sparse settings diff to the persisted base and validate it.

        Agent settings delegate to the SDK's :func:`apply_agent_settings_diff`,
        which owns the discriminated-union merge (replace on ``agent_kind``
        change, deep-merge within a variant) and returns the correct variant
        (OpenHands or ACP) rather than a coerced OpenHands shape.
        """
        field_prefix = (
            'agent_settings_diff'
            if settings_type is OpenHandsAgentSettings
            else 'conversation_settings_diff'
        )
        try:
            if settings_type is OpenHandsAgentSettings:
                # Older clients may still send the SDK's retired tool switches.
                return apply_agent_settings_diff(
                    current_settings or {},
                    fold_retired_tool_switches(settings_diff, sparse=True),
                )

            base_settings = _load_persisted_conversation_settings(current_settings)  # type: ignore[assignment]
            merged_settings = deep_merge(
                base_settings.model_dump(mode='json'), settings_diff
            )
            return ConversationSettings.model_validate(merged_settings)
        except LLMContextWindowTooSmallError as e:
            raise OrgSettingsValidationError(
                f'The configured model has a context window of '
                f'{e.context_window:,} tokens, below the minimum of '
                f'{e.min_required:,} tokens OpenHands needs. Choose a model '
                f'with a larger context window, or raise max_input_tokens if '
                f'it is set lower than the model supports.',
                {
                    'field': f'{field_prefix}.llm.max_input_tokens',
                    'context_window': e.context_window,
                    'min_required': e.min_required,
                },
            ) from e
        except ValidationError as e:
            first = e.errors(include_url=False)[0]
            field = '.'.join([field_prefix, *(str(part) for part in first['loc'])])
            raise OrgSettingsValidationError(
                f'{field}: {first["msg"]}', {'field': field}
            ) from e

    @staticmethod
    def _check_verification_transition(org: Org, update_data: OrgUpdate) -> None:
        """Refuse an admin update that leaves "Require confirmation" locking nothing.

        The requirement uses the org's own ``confirmation_mode`` and
        ``security_analyzer`` as the floor, so it needs confirmation on. Only an
        admin update that *asserts* the switch on, or that sets
        ``confirmation_mode``, is checked, after both are applied to ``org`` (one
        PATCH may turn both on together). Version upgrades, repairs and other
        internal writes never pass through here.

        A row already inconsistent (switch on, confirmation off, e.g. written
        directly) imposes no floor on readers (``requirement_from_org_settings``
        returns None) and stays writable: updates that touch neither key go
        through, and turning the switch off is always allowed.
        """
        if org.require_verification_confirmation is not True:
            return
        diff = update_data.conversation_settings_diff or {}
        asserts_switch = update_data.require_verification_confirmation is True
        sets_confirmation = 'confirmation_mode' in diff
        if not (asserts_switch or sets_confirmation):
            return
        conversation = _load_persisted_conversation_settings(
            dict(org.conversation_settings or {})
        )
        if conversation.confirmation_mode is not True:
            raise VerificationRequirementError(ADMIN_VERIFICATION_REQUIRED_MESSAGE)

    @staticmethod
    async def update_org(
        org_id: UUID,
        update_data: OrgUpdate,
        user_id: str | None = None,
    ) -> Optional[Org]:
        """Update organization details from a validated OrgUpdate payload."""
        return await OrgStore._update_org_kwargs(
            org_id,
            update_data.model_update_dict(),
            user_id=user_id,
            update_data=update_data,
        )

    @staticmethod
    async def _update_org_kwargs(
        org_id: UUID,
        org_kwargs: dict[str, Any],
        user_id: str | None = None,
        update_data: OrgUpdate | None = None,
    ) -> Optional[Org]:
        """Internal helper for updating organization fields from raw kwargs."""
        from storage.org_member_store import OrgMemberStore

        org_kwargs = dict(org_kwargs)

        # Pop the diff-style kwargs before the setattr loop — otherwise
        # ``hasattr(org, 'agent_settings')`` is True and the loop would
        # *overwrite* the JSON column instead of deep-merging into it.
        agent_settings_diff = (
            update_data.agent_settings_diff
            if update_data is not None
            else org_kwargs.pop('agent_settings_diff', None)
        )
        conversation_settings_diff = (
            update_data.conversation_settings_diff
            if update_data is not None
            else org_kwargs.pop('conversation_settings_diff', None)
        )

        async with a_session_maker() as session:
            query = select(Org).filter(Org.id == org_id)
            if agent_settings_diff is not None:
                # ``agent_settings`` is rewritten whole from the row read here,
                # so read it under the row lock the provider-connection router
                # holds: a concurrent unlink and connection delete then either
                # commits first and is read back, or waits for this write and
                # is checked against it. Without the lock an unrelated edit (or
                # the version repair) could write back a link read before the
                # unlink.
                query = query.with_for_update()
            result = await session.execute(query)
            org = result.scalars().first()
            if not org:
                return None

            old_name = org.name

            if 'id' in org_kwargs:
                org_kwargs.pop('id')

            for key, value in org_kwargs.items():
                if hasattr(org, key):
                    setattr(org, key, value)

            if agent_settings_diff is not None:
                previous_connection_id = org_default_provider_connection_id(
                    org.agent_settings
                )
                org.agent_settings = OrgStore._merge_and_validate_settings(
                    org.agent_settings,
                    agent_settings_diff,
                    OpenHandsAgentSettings,
                ).model_dump(mode='json', exclude_unset=True)
                check_org_default_provider_connection(org, previous_connection_id)

            if conversation_settings_diff is not None:
                org.conversation_settings = OrgStore._merge_and_validate_settings(
                    org.conversation_settings,
                    conversation_settings_diff,
                    ConversationSettings,
                ).model_dump(mode='json', exclude_unset=True)

            if update_data is not None:
                OrgStore._check_verification_transition(org, update_data)

            if update_data is not None and update_data.touches_org_defaults():
                if user_id is None:
                    raise ValueError(
                        'user_id is required when updating organization defaults'
                    )

                member_updates = update_data.get_member_updates()
                effective_managed_key = (
                    await OrgStore._ensure_managed_llm_key_for_user(
                        session,
                        org,
                        user_id,
                    )
                    if update_data.touches_llm_defaults()
                    else None
                )
                should_reset_custom_key_flag = (
                    update_data.llm_api_key is not None
                    or effective_managed_key is not None
                )
                if member_updates is not None:
                    if should_reset_custom_key_flag:
                        member_updates.has_custom_llm_api_key = False
                    await OrgMemberStore.update_all_members_settings_async(
                        session, org_id, member_updates
                    )

            await session.commit()
            await session.refresh(org)

            # Keep the LiteLLM team_alias in sync with the org's display name so
            # the proxy dashboard stays readable after a rename. Best-effort —
            # never fail an org update because the proxy is briefly unreachable.
            if org.name != old_name:
                try:
                    await LiteLlmManager.update_team(
                        str(org.id),
                        get_org_team_alias(str(org.id), org.name, user_id),
                        None,
                    )
                except Exception:
                    logger.warning(
                        'Failed to propagate org rename to LiteLLM team_alias',
                        extra={'org_id': str(org.id)},
                    )
            return org

    @staticmethod
    def get_kwargs_from_settings(settings: Settings):
        dumped = settings.model_dump(mode='json', context={'expose_secrets': True})
        return {
            field: dumped[field] for field in _ORG_SETTINGS_FIELDS if field in dumped
        }

    @staticmethod
    def get_kwargs_from_user_settings(user_settings: UserSettings):
        kwargs = {
            field: getattr(user_settings, field)
            for field in _ORG_SETTINGS_FIELDS
            if hasattr(user_settings, field)
        }
        kwargs['org_version'] = user_settings.user_version
        return kwargs

    @staticmethod
    async def persist_org_with_owner(
        org: Org,
        org_member: OrgMember | None,
    ) -> Org:
        """Persist organization and optional owner membership in a single transaction.

        Args:
            org: Organization entity to persist
            org_member: Optional organization member entity to persist

        Returns:
            Org: The persisted organization object

        Raises:
            Exception: If database operations fail
        """
        async with a_session_maker() as session:
            session.add(org)
            if org_member is not None:
                session.add(org_member)
            await session.commit()
            await session.refresh(org)
            return org

    @staticmethod
    async def delete_org_cascade(
        org_id: UUID, requester_user_id: str | None = None
    ) -> Org | None:
        """Delete organization and all associated data in cascade, including external LiteLLM cleanup.

        Users that belong to the org being deleted are handled in three ways:

        * Users with a membership in at least one other org have their
          ``current_org_id`` reassigned to one of those alternative orgs.
        * If the *requester themselves* is the only orphaned user (sole member
          of the org being deleted — the personal-org self-service case), the
          requester's user row is cascade-deleted in the same transaction. The
          Keycloak account is left untouched, so on the user's next login
          ``UserStore.create_user`` re-onboards them as a brand-new user. The
          new ``User.id`` and ``Org.id`` are derived from the Keycloak ``sub``
          claim, which is stable across logins, so the re-created personal-org
          identity matches the deleted one (``User.id == Org.id ==
          UUID(keycloak.sub)``) and downstream automations that key on
          ``keycloak_user_id`` continue to resolve correctly.
        * If any orphan is **not** the requester (i.e., a multi-user org where
          another member has no other org), ``OrphanedUserError`` is raised
          and the whole transaction is rolled back. The org owner must
          transfer or remove those members before deletion can proceed —
          we refuse to silently destroy accounts that did not consent.
        * Service accounts of the org are deleted with it (user rows,
          memberships and LiteLLM users). A service account belongs to one
          org only, so it is never an orphan.

        Args:
            org_id: UUID of the organization to delete
            requester_user_id: Keycloak ``sub`` of the user initiating the
                deletion. Required for the sole-orphan personal-org case;
                when ``None`` (e.g., internal callers), any orphan triggers
                ``OrphanedUserError``.

        Returns:
            Org: The deleted organization object, or None if not found

        Raises:
            OrphanedUserError: If any non-requester member of the org would be
                left without any organization by the deletion.
            Exception: If database operations or LiteLLM cleanup fail
        """
        async with a_session_maker() as session:
            # First get the organization to return it
            result = await session.execute(select(Org).filter(Org.id == org_id))
            org = result.scalars().first()
            if not org:
                return None

            try:
                # Preflight orphan check — fail fast before any writes.
                #
                # The orphan SELECT only reads ``user`` and ``org_member``,
                # neither of which is modified by the org-data cleanup
                # below, so we hoist it to the top of the transaction. If
                # the check fails we raise immediately and the rollback
                # has essentially no write work to undo.
                #
                # Running it inside the transaction (rather than as a
                # separate pre-flight call before opening the session) is
                # deliberate: it ensures the orphan computation shares the
                # same snapshot/locks as the destructive writes below, so
                # another session cannot create a new orphan between
                # check-and-act.
                #
                # No row-level lock (``FOR UPDATE``) is acquired here. A
                # concurrent session could in principle insert or remove
                # an ``org_member`` row for the requester between this
                # read and the ``DELETE User`` write below; we accept
                # that as an unlikely edge case for the personal-org
                # self-service path, where the requester is the only
                # actor with permission to mutate their own memberships.
                # Promote to ``FOR UPDATE`` if this code starts running
                # on behalf of multi-actor flows.
                orphaned_result = await session.execute(
                    text("""
                        SELECT u.id
                        FROM "user" u
                        WHERE u.current_org_id = :org_id
                        AND u.account_type != 'service'
                        AND NOT EXISTS (
                            SELECT 1 FROM org_member om
                            WHERE om.user_id = u.id AND om.org_id != :org_id
                        )
                    """),
                    {'org_id': str(org_id)},
                )
                orphaned_user_ids = [str(row[0]) for row in orphaned_result.fetchall()]

                # The org's service accounts go with it.
                service_account_result = await session.execute(
                    text("""
                        SELECT u.id
                        FROM "user" u
                        JOIN org_member om ON om.user_id = u.id
                        WHERE om.org_id = :org_id AND u.account_type = 'service'
                    """),
                    {'org_id': str(org_id)},
                )
                service_account_ids = [
                    str(row[0]) for row in service_account_result.fetchall()
                ]

                # Split the orphaned users into the requester and everyone
                # else. Only the requester is cascade-deleted: by calling
                # DELETE on their own org they've consented to losing their
                # account. Other members have not consented, so if any
                # non-requester would be orphaned we raise OrphanedUserError
                # and let the transaction roll back.
                other_orphans = [
                    uid for uid in orphaned_user_ids if uid != requester_user_id
                ]
                if other_orphans:
                    raise OrphanedUserError(other_orphans)

                requester_orphan_ids = [
                    uid for uid in orphaned_user_ids if uid == requester_user_id
                ]
                # Users whose rows this deletion removes (step 3a).
                deleted_user_ids = requester_orphan_ids + service_account_ids

                # 1. Delete conversation data for organization conversations
                await session.execute(
                    text("""
                    DELETE FROM conversation_metadata
                    WHERE conversation_id IN (
                        SELECT conversation_id FROM conversation_metadata_saas WHERE org_id = :org_id
                    )
                    """),
                    {'org_id': str(org_id)},
                )

                await session.execute(
                    text("""
                    DELETE FROM app_conversation_start_task
                    WHERE app_conversation_id IN (
                        SELECT CAST(conversation_id AS UUID) FROM conversation_metadata_saas WHERE org_id = :org_id
                    )
                    """),
                    {'org_id': str(org_id)},
                )

                # 2. Delete organization-owned data tables (direct org_id foreign keys)
                await session.execute(
                    text('DELETE FROM billing_sessions WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text(
                        'DELETE FROM conversation_metadata_saas WHERE org_id = :org_id'
                    ),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text('DELETE FROM custom_secrets WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text('DELETE FROM api_keys WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text('DELETE FROM slack_conversation WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text('DELETE FROM slack_users WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )
                await session.execute(
                    text('DELETE FROM stripe_customers WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )

                # Budget rows do not use ON DELETE CASCADE. Overrides also
                # reference user.id, so remove them before the sole-requester
                # path can delete that user below.
                await session.execute(
                    delete(OrgUserBudgetOverride).where(
                        OrgUserBudgetOverride.org_id == org_id
                    )
                )
                await session.execute(
                    delete(OrgBudgetThreshold).where(
                        OrgBudgetThreshold.org_id == org_id
                    )
                )
                await session.execute(
                    delete(OrgBudgetSettings).where(OrgBudgetSettings.org_id == org_id)
                )

                # 3. Handle users with this as current_org_id BEFORE deleting
                # memberships. The orphan partition was computed in the
                # preflight check at the top of this try block;
                # ``requester_orphan_ids`` is set iff the requester is a
                # sole-org member of this org.

                # 3a. Cascade-delete the org's service accounts, and the
                # requester if they are a sole-org user
                # (personal-org self-service path). Their personal-org identity
                # is preserved on re-login because UserStore.create_user derives
                # both User.id and Org.id from the Keycloak ``sub`` claim (which
                # is stable across logins), so a re-onboarded user receives the
                # same UUIDs they had before. Downstream systems keyed on
                # ``keycloak_user_id``/``org_id`` continue to resolve correctly.
                #
                # We must remove the user row BEFORE deleting the org row,
                # because ``user.current_org_id`` is a NOT NULL FK to
                # ``org.id``. That in turn requires releasing other inbound
                # FKs to ``user.id`` first: ``org_invitation`` and
                # ``org_git_claim`` cascade on ``org.id`` in the DB schema,
                # but the org row still exists at this point, so we clean
                # those references explicitly here.
                #
                # FK edges on ``user.id`` cleared before ``DELETE User``:
                #   * ``org_invitation.inviter_id``
                #   * ``org_invitation.accepted_by_user_id``
                #   * ``org_git_claim.claimed_by``
                #   * ``daily_conversation_usage.user_id``
                #   * ``org_member.user_id``
                # *** If a future migration adds another table with a
                # FK to ``user.id`` (e.g. ``user_api_key``, ``audit_log``)
                # this block MUST be updated to release it, or the
                # ``DELETE User`` below will raise a runtime FK violation
                # with no obvious pointer back to this site. ***
                if deleted_user_ids:
                    await session.execute(
                        delete(OrgInvitation).where(
                            OrgInvitation.inviter_id.in_(deleted_user_ids)
                            | OrgInvitation.accepted_by_user_id.in_(deleted_user_ids)
                        )
                    )
                    await session.execute(
                        delete(OrgGitClaim).where(
                            OrgGitClaim.claimed_by.in_(deleted_user_ids)
                        )
                    )
                    await session.execute(
                        delete(DailySandboxUsage).where(
                            DailySandboxUsage.user_id.in_(deleted_user_ids)
                        )
                    )
                    # All of these users' memberships are for the org being
                    # deleted (definition of "orphan"; a service account has
                    # one org) and so would be removed by step 4 anyway, but
                    # we have to release them now to drop the user_id FK
                    # before the user rows go away.
                    await session.execute(
                        delete(OrgMember).where(OrgMember.user_id.in_(deleted_user_ids))
                    )
                    await session.execute(
                        delete(User).where(User.id.in_(deleted_user_ids))
                    )

                # 3b. Batch update: reassign current_org_id to an alternative org
                # for any remaining users. Orphan rows are gone at this point, so
                # the subquery is guaranteed to return a non-null org for every
                # row touched by the UPDATE.
                await session.execute(
                    text("""
                        UPDATE "user"
                        SET current_org_id = (
                            SELECT om.org_id FROM org_member om
                            WHERE om.user_id = "user".id AND om.org_id != :org_id
                            LIMIT 1
                        )
                        WHERE "user".current_org_id = :org_id
                    """),
                    {'org_id': str(org_id)},
                )

                # 4. Delete organization memberships (now safe)
                await session.execute(
                    text('DELETE FROM org_member WHERE org_id = :org_id'),
                    {'org_id': str(org_id)},
                )

                # 5. Finally delete the organization.
                # ``AsyncSession.delete`` is a coroutine; without ``await``
                # it is a silent no-op — the ORM never flushes the DELETE
                # and the ``org`` row survives the transaction even though
                # every preceding step committed. Forgetting the ``await``
                # here would leave the next sign-in colliding on
                # ``org_pkey`` in ``UserStore.create_user``, because both
                # the surviving row and the new row are keyed on the same
                # stable Keycloak ``sub``. Awaited explicitly to make that
                # invariant load-bearing rather than incidental.
                await session.delete(org)

                # 6. Clean up LiteLLM team before committing transaction
                logger.info(
                    'Deleting LiteLLM team within database transaction',
                    extra={'org_id': str(org_id)},
                )
                await LiteLlmManager.delete_team(str(org_id))

                for user_id in deleted_user_ids:
                    await OrgStore._delete_litellm_user_best_effort(user_id, org_id)

                # 7. Commit all changes only if everything succeeded
                await session.commit()

                logger.info(
                    'Successfully deleted organization and all associated data including LiteLLM team',
                    extra={'org_id': str(org_id), 'org_name': org.name},
                )

                return org

            except Exception:
                await session.rollback()
                logger.exception(
                    'Failed to delete organization - transaction rolled back',
                    extra={
                        'org_id': str(org_id),
                    },
                    stack_info=True,
                )
                raise

    @staticmethod
    async def get_org_by_id_async(org_id: UUID) -> Org | None:
        """Get organization by ID (async version).

        Note: This method is kept for backwards compatibility but simply
        delegates to get_org_by_id which is now async.
        """
        return await OrgStore.get_org_by_id(org_id)

    @staticmethod
    async def _ensure_managed_llm_key_for_user(
        session,
        updated_org: Org,
        user_id: str,
        *,
        force: bool = False,
        llm: LLM | None = None,
    ) -> str | None:
        """Ensure the acting member has their own managed LLM key.

        ``force`` rotates the slot unconditionally even if the existing key
        looks valid — required when the slot still holds a stale BYOR key,
        which the reuse fast-path below can otherwise hand back as managed.

        ``llm`` overrides the LLM used to classify the key as managed;
        ``activate_profile`` passes the activated profile's LLM so
        classification reflects the profile being switched to, not the org's
        persisted default (which may still point at a prior BYOR profile).
        """
        if llm is not None:
            llm_model = llm.model
            llm_base_url = llm.base_url
            llm_provider_connection_id = getattr(llm, 'provider_connection_id', None)
        else:
            llm_settings = agent_llm(OrgStore.get_agent_settings_from_org(updated_org))
            if llm_settings is None:  # ACP agents make their own model calls
                return None
            llm_model = llm_settings.model
            llm_base_url = llm_settings.base_url
            llm_provider_connection_id = getattr(
                llm_settings, 'provider_connection_id', None
            )
        openhands_type = is_openhands_model(llm_model)
        # Imported locally to avoid a storage-internal circular import.
        from storage.saas_settings_store import managed_llm_key_config_from_model

        config = managed_llm_key_config_from_model(
            llm_model, llm_base_url, llm_provider_connection_id
        )
        if config is None or not config.openhands_type:
            return None

        if not await is_litellm_enabled():
            # LiteLLM is disabled deployment-wide: there is no gateway to
            # verify/rotate/generate a key against. A managed openhands/*
            # model is virtually every existing org's default, so without
            # this guard any org-defaults save would otherwise
            # unconditionally try to mint a key and raise ``ValueError``
            # out of ``LiteLlmManager.generate_key``.
            logger.info(
                'ensure_managed_llm_key_for_user:skipped_litellm_disabled',
                extra={'user_id': user_id, 'org_id': str(updated_org.id)},
            )
            return None

        # _get_effective_llm_api_key checks org.llm_api_key before the member
        # slot, so a stale org-level BYOR key would shadow the rotated member
        # key at launch. Clear it on switch to a managed profile (#421).
        if updated_org.llm_api_key is not None:
            logger.info(
                'Clearing stale org-level BYOR LLM key on switch to managed profile',
                extra={'user_id': user_id, 'org_id': str(updated_org.id)},
            )
            updated_org.llm_api_key = None

        result = await session.execute(
            select(OrgMember).where(
                OrgMember.org_id == updated_org.id,
                OrgMember.user_id == UUID(user_id),
            )
        )
        acting_member = result.scalars().first()
        if acting_member is None:
            logger.error(
                'Acting member row not found during managed LLM key '
                'rotation; skipping managed-key reconciliation.',
                extra={'user_id': user_id, 'org_id': str(updated_org.id)},
            )
            return None

        existing_key = acting_member.llm_api_key
        existing_key_raw = existing_key.get_secret_value() if existing_key else None
        if (
            not force
            and existing_key_raw
            and await LiteLlmManager.verify_existing_key(
                existing_key_raw,
                user_id,
                str(updated_org.id),
                openhands_type=openhands_type,
            )
        ):
            # The key is registered in LiteLLM, but it may still be stale
            # (e.g. revoked server-side). Do a real auth check before reusing it.
            if await LiteLlmManager.verify_key(existing_key_raw, user_id):
                return existing_key_raw
            logger.info(
                'Managed LLM key exists but failed auth verification; '
                'rotating on org-defaults save',
                extra={'user_id': user_id, 'org_id': str(updated_org.id)},
            )

        # One managed key per (user, org) under the same deterministic alias,
        # deleting any prior key first — symmetric across openhands/* and BYOR
        # defaults so switching between them never orphans a key.
        key_alias = get_openhands_cloud_key_alias(user_id, str(updated_org.id))
        await LiteLlmManager.delete_key_by_alias(key_alias=key_alias)
        logger.info(
            'Generated managed LLM key for acting user on org-defaults save',
            extra={'user_id': user_id, 'org_id': str(updated_org.id)},
        )
        generated_key = await LiteLlmManager.generate_key(
            user_id,
            str(updated_org.id),
            key_alias,
            {'type': 'openhands'} if openhands_type else None,
        )
        acting_member.llm_api_key = SecretStr(generated_key)
        return generated_key

    @staticmethod
    async def update_org_defaults_async(
        org_id: UUID,
        update_data: OrgUpdate,
        user_id: str,
    ) -> Org | None:
        """Backward-compatible wrapper for org-defaults updates."""
        return await OrgStore.update_org(org_id, update_data, user_id)
