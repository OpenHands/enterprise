"""Resolve which OpenHands organization workspace a resolver conversation should be created in.

This module provides a reusable utility for routing resolver conversations
(GitHub, GitLab, Bitbucket, Slack, etc.) to the correct OpenHands organization
workspace.

On OpenHands Cloud the workspace is the one that claimed the repository's Git
organization. A self-hosted install is one company, so nobody has to claim
there: the conversation goes to the organization the person last worked in.
A claim that already exists still decides, so an upgrade changes nothing for
an install that uses them.
"""

from uuid import UUID

from sqlalchemy import select

from openhands.app_server.app_conversation.app_conversation_models import (
    ConversationTrigger,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.org_access import OrgNotUsableError, assert_org_usable_for_product
from server.constants import DEPLOYMENT_MODE
from storage.database import a_session_maker
from storage.default_org_service import get_default_org_config
from storage.org import Org
from storage.org_git_claim_store import OrgGitClaimStore
from storage.org_member_store import OrgMemberStore
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas

# Conversations a person starts themselves in the app, as opposed to ones a
# mention, an automation or an API client starts for them.
_STARTED_IN_APP_TRIGGERS = (
    ConversationTrigger.GUI.value,
    ConversationTrigger.SUGGESTED_TASK.value,
)


def git_org_claims_required() -> bool:
    """Whether a Git organization must be claimed for its mentions and Git
    events to reach a team organization.

    Claims keep a company's repositories apart from personal workspaces on
    OpenHands Cloud. A self-hosted install is one company, so a claim is
    optional there: one that exists is still honored, and without one the
    work goes to the user's own organization (mentions) or is broadcast to
    every organization's automations (Git events). A broadcast reaches only
    automations created or changed since this version, so that an upgrade
    starts none.
    """
    return DEPLOYMENT_MODE != 'self_hosted'


async def _usable_orgs(user_id: UUID) -> list[Org]:
    """Organizations the user can start a conversation in."""
    orgs = [
        org
        for member, org in await OrgMemberStore.list_memberships_with_orgs(user_id)
        if org.status != 'suspended' and member.status != 'inactive'
    ]
    team_orgs = [org for org in orgs if org.id != user_id]
    # A hidden personal workspace cannot be opened in the app, so a mention
    # should not start work there either.
    if team_orgs and get_default_org_config().hide_personal_workspaces:
        return team_orgs
    return orgs


async def _last_org_worked_in(user_id: UUID, org_ids: list[UUID]) -> UUID | None:
    """The org, among ``org_ids``, of the user's latest conversation started in the app."""
    async with a_session_maker() as session:
        result = await session.execute(
            select(StoredConversationMetadataSaas.org_id)
            .join(
                StoredConversationMetadata,
                StoredConversationMetadata.conversation_id
                == StoredConversationMetadataSaas.conversation_id,
            )
            .where(
                StoredConversationMetadataSaas.user_id == user_id,
                StoredConversationMetadataSaas.org_id.in_(org_ids),
                StoredConversationMetadata.trigger.in_(_STARTED_IN_APP_TRIGGERS),
            )
            .order_by(StoredConversationMetadata.created_at.desc().nulls_last())
            .limit(1)
        )
        return result.scalar_one_or_none()


async def resolve_org_for_user(keycloak_user_id: str) -> UUID | None:
    """Determine the org for a self-hosted user's resolver conversation.

    The user's only organization, or, when they belong to several, the one
    where they last started a conversation in the app. Someone who has not
    started one yet gets their current organization.

    Returns None on OpenHands Cloud, where the caller's own default applies.
    """
    if git_org_claims_required():
        return None

    try:
        user_id = UUID(keycloak_user_id)
        orgs = await _usable_orgs(user_id)
        if len(orgs) <= 1:
            return orgs[0].id if orgs else None

        org_ids = [org.id for org in orgs]
        org_id = await _last_org_worked_in(user_id, org_ids)
        if org_id is None:
            member = await OrgMemberStore.get_org_member_for_current_org(user_id)
            if member is not None and member.org_id in org_ids:
                org_id = member.org_id
        if org_id is None:
            # The current org is hidden or suspended: prefer the install's
            # default org, then the first by name, so the choice is stable.
            org_id = min(orgs, key=lambda org: (not org.is_default, org.name)).id

        logger.info(
            f'[OrgResolver] Routing conversation to org {org_id} '
            f'(user {keycloak_user_id} belongs to {len(orgs)} orgs)',
        )
        return org_id
    except Exception:
        logger.exception(
            f'[OrgResolver] Error resolving org for user {keycloak_user_id}',
            stack_info=True,
        )
        return None


async def org_note_for_reply(keycloak_user_id: str, org_id: UUID | None) -> str:
    """Words naming the org a resolver conversation was started in.

    Returns e.g. `` in the Platform organization`` to append to the reply when
    the user belongs to several organizations on a self-hosted install, where
    nothing else tells them which one was picked. Empty otherwise.
    """
    if org_id is None or git_org_claims_required():
        return ''

    try:
        orgs = await _usable_orgs(UUID(keycloak_user_id))
        if len(orgs) < 2:
            return ''
        name = next((org.name for org in orgs if org.id == org_id), None)
        return f' in the {name} organization' if name else ''
    except Exception:
        logger.exception(
            f'[OrgResolver] Error naming org {org_id} for user {keycloak_user_id}',
            stack_info=True,
        )
        return ''


async def resolve_org_for_repo(
    provider: str,
    full_repo_name: str,
    keycloak_user_id: str | None = None,
) -> UUID | None:
    """Determine the OpenHands org_id for a resolver conversation.

    If the repo's git organization is claimed by an OpenHands org, returns the
    claiming org's ID. When keycloak_user_id is provided, also verifies the user
    is a member of that org.

    On a self-hosted install a claim is optional. When there is none for the
    repo, or the user is not a member of the claiming org, the user's own
    organization is returned; see resolve_org_for_user.

    Raises:
        OrgNotUsableError: If the claimed org (or the user's membership) is
            suspended — callers should abort starting a conversation rather
            than falling back to a personal workspace.

    Args:
        provider: Git provider name ("github", "gitlab", "bitbucket")
        full_repo_name: Full repository name (e.g., "OpenHands/foo")
        keycloak_user_id: The user's Keycloak UUID string (optional). If provided,
            membership is verified before returning the org_id.

    Returns:
        The org_id if the repo's org is claimed (and user is a member when
        keycloak_user_id is provided). Otherwise the user's own organization
        on a self-hosted install, else None
    """
    org_id = await _resolve_claimed_org(provider, full_repo_name, keycloak_user_id)
    if org_id is None and keycloak_user_id is not None:
        # None on OpenHands Cloud, where the caller's own default applies.
        return await resolve_org_for_user(keycloak_user_id)
    return org_id


async def _resolve_claimed_org(
    provider: str,
    full_repo_name: str,
    keycloak_user_id: str | None,
) -> UUID | None:
    """The org that claimed the repo's git organization, if the user may use it.

    Raises OrgNotUsableError for a suspended org or membership.
    """
    git_org = full_repo_name.split('/')[0].lower()

    try:
        claim = await OrgGitClaimStore.get_claim_by_provider_and_git_org(
            provider, git_org
        )
        if not claim:
            logger.debug(
                f'[OrgResolver] No claim found for {provider}/{git_org}',
            )
            return None

        # Suspended orgs must not receive resolver conversations. Do not fall
        # back to personal workspace — that would silently reroute work.
        # Instance super admins are intentionally not exempt here: webhooks
        # must not start agent runs for suspended orgs.
        await assert_org_usable_for_product(
            claim.org_id,
            user_id=keycloak_user_id,
            allow_instance_super_admin=False,
        )

        # Skip membership check if no user_id provided
        if keycloak_user_id is None:
            logger.info(
                f'[OrgResolver] Resolved org {claim.org_id} '
                f'for {provider}/{git_org} (no user membership check)',
            )
            return claim.org_id

        member = await OrgMemberStore.get_org_member(
            claim.org_id, UUID(keycloak_user_id)
        )
        if not member:
            logger.debug(
                f'[OrgResolver] User {keycloak_user_id} is not a member of org '
                f'{claim.org_id} (claimed {provider}/{git_org}). '
                f'Falling back to personal workspace.',
            )
            return None

        logger.info(
            f'[OrgResolver] Routing conversation to org {claim.org_id} '
            f'for {provider}/{git_org} (user {keycloak_user_id})',
        )
        return claim.org_id
    except OrgNotUsableError:
        logger.info(
            f'[OrgResolver] Refusing suspended org/membership for {provider}/{git_org}',
        )
        raise
    except Exception:
        logger.exception(
            f'[OrgResolver] Error resolving org for {provider}/{git_org}',
            stack_info=True,
        )
        return None
