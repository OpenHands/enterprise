"""Instance-level Super Admin directory APIs.

Lists organizations and users across the whole deployment, and supports
suspend / resume / remove actions. Every endpoint is gated by
``Permission.MANAGE_SUPER_ADMINS`` (superadmin super role only), except
reading the instance settings, which any signed-in user can do, and the
first-install setup state, which belongs to the first Super Admin.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from openhands.analytics import get_analytics_service, resolve_analytics_context
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.http_session import httpx_verify_option
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import (
    Permission,
    RoleName,
    get_user_org_role,
    require_permission,
)
from server.auth.constants import AUTOMATION_SERVICE_URL
from server.auth.token_manager import TokenManager
from server.constants import (
    OH_RESOLVER_LABEL,
    ROLE_MEMBER,
    ROLE_OWNER,
    ROLE_SERVICE_ACCOUNT,
)
from server.routes.admin_pagination import (
    DEFAULT_PAGE_SIZE,
    LimitQuery,
    PageIdQuery,
    PageMeta,
    SearchQuery,
    page_meta,
    parse_page_offset,
)
from server.routes.admin_users import _operate, _record_lifecycle
from server.routes.org_models import (
    OrgAuthorizationError,
    OrgDatabaseError,
    OrgNotFoundError,
    OrphanedUserError,
)
from server.routes.org_sandbox_access import _policy_values
from server.services.audit_service import (
    CATEGORY_INSTANCE,
    CATEGORY_MEMBER,
    CATEGORY_ORGANIZATION,
    INSTANCE_SETTINGS_UPDATED,
    ORG_DELETED,
    ORG_MEMBER_ADDED,
    ORG_MEMBER_REMOVED,
    ORG_MEMBER_ROLE_CHANGED,
    ORG_MEMBER_STATUS_CHANGED,
    ORG_STATUS_CHANGED,
    ORG_UPDATED,
    TARGET_INSTANCE_SETTING,
    TARGET_ORG,
    TARGET_ORG_MEMBER,
    USER_DELETED,
    USER_DISABLED,
    USER_ENABLED,
    audit_snapshot,
    field_changes,
    record_audit_event,
)
from server.services.email_service import EmailService
from server.services.org_member_service import OrgMemberService
from server.verified_models.default_profile import DEFAULT_LLM_PROFILE_NAME
from storage import sandbox_spec_access_store
from storage.agent_profile_resolution import load_llm_profiles, member_mcp_config
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails
from storage.auth_tokens import AuthTokens
from storage.database import a_session_maker
from storage.instance_operational_settings import (
    InstanceOperationalSettings,
    read_operational_settings,
    update_operational_settings,
)
from storage.instance_settings import InstanceSettings
from storage.instance_settings_store import InstanceSettingsStore
from storage.lite_llm_manager import LiteLlmManager
from storage.oauth_token import OAuthToken
from storage.org import Org
from storage.org_invitation import OrgInvitation
from storage.org_member import OrgMember
from storage.org_member_store import OrgMemberStore
from storage.org_service import OrgService
from storage.org_store import OrgStore
from storage.role import Role
from storage.role_store import RoleStore
from storage.user import ACCOUNT_TYPE_SERVICE, User
from storage.user_store import SuperAdminRevokeResult, UserStore
from utils.identity import display_name_for_user
from utils.sql import escape_ilike

instance_admin_router = APIRouter(prefix='/api/admin', tags=['Admin'])

OrgStatus = Literal['active', 'suspended']
UserAccountStatus = Literal['active', 'inactive']

MAX_LOGO_BYTES = 512 * 1024
_LOGO_DATA_URL = re.compile(r'data:image/(?:png|jpeg|webp);base64,(?P<payload>.*)')

# What every supported provider accepts as an issue label and as a mention.
MAX_RESOLVER_LABEL_LENGTH = 50
RESOLVER_LABEL_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9_-]*$'

# The automation check runs on a page load, so it gives up quickly.
_AUTOMATION_CHECK_TIMEOUT_SECONDS = 5

# Git providers with a built-in issue-to-PR workflow, which the setup guide
# counts as the organization's automation.
_AUTOMATION_GIT_PROVIDERS = (
    ProviderType.GITHUB.value,
    ProviderType.GITLAB.value,
    ProviderType.BITBUCKET.value,
    ProviderType.BITBUCKET_DATA_CENTER.value,
)

# MCP servers the setup guide counts as a Git connection. The integration
# catalog names them after the provider (``github``, or ``github_1`` when that
# name is taken), so the member's own server names are enough to tell.
_GIT_MCP_SERVER_NAMES = ('github', 'gitlab', 'bitbucket')


class AdminOrgResponse(BaseModel):
    """A single organization in the instance directory."""

    id: str
    name: str
    contact_email: str | None = None
    contact_name: str | None = None
    member_count: int = 0
    is_personal: bool = False
    has_sandbox_access_policy: bool = False
    status: OrgStatus = 'active'


class AdminOrgListResponse(PageMeta):
    """One page of the organizations on the instance."""

    items: list[AdminOrgResponse]


class AdminOrgStatusUpdate(BaseModel):
    """Suspend or resume an organization."""

    status: OrgStatus


class AdminMembershipResponse(BaseModel):
    """One org membership for a user in the instance directory."""

    org_id: str
    org_name: str
    role: str
    status: str | None = None


class AdminUserResponse(BaseModel):
    """A single user in the instance directory.

    ``user_id`` is ``None`` for someone invited by email who has not signed
    up yet; such a row carries each pending invitation as an ``invited``
    membership.
    """

    user_id: str | None
    email: str | None = None
    name: str | None = None
    memberships: list[AdminMembershipResponse] = Field(default_factory=list)
    status: UserAccountStatus = 'active'
    is_super_admin: bool = False


class AdminUserListResponse(PageMeta):
    """One page of the users on the instance, then of the pending invitees."""

    items: list[AdminUserResponse]


class AdminUserStatusUpdate(BaseModel):
    """Disable (``inactive``) or re-enable (``active``) a user's sign-in."""

    status: UserAccountStatus


class AdminUserGroupsUpdate(BaseModel):
    """Suspend, resume, remove, or add a user in specific organizations."""

    action: Literal['suspend', 'resume', 'remove', 'add', 'set_role']
    org_ids: list[UUID] = Field(min_length=1)
    role: Literal['owner', 'admin', 'member'] | None = None


class InstanceSettingsResponse(BaseModel):
    """The company name and logo shown across the instance."""

    company_name: str | None = None
    logo: str | None = None


class InstanceSettingsUpdate(BaseModel):
    """Fields left out are unchanged; ``null`` clears a field."""

    company_name: str | None = Field(default=None, max_length=255)
    logo: str | None = None

    @field_validator('logo')
    @classmethod
    def _validate_logo(cls, value: str | None) -> str | None:
        """Accept only a PNG, JPEG, or WebP data URL of at most ``MAX_LOGO_BYTES``."""
        if value is None:
            return value
        match = _LOGO_DATA_URL.fullmatch(value)
        if match is None:
            raise ValueError('logo must be a PNG, JPEG, or WebP data URL')
        if len(base64.b64decode(match['payload'], validate=True)) > MAX_LOGO_BYTES:
            raise ValueError(f'logo must be at most {MAX_LOGO_BYTES // 1024} KB')
        return value


class ResolverLabelResponse(BaseModel):
    """The issue label, and with ``@`` the mention, that starts the resolver."""

    resolver_label: str
    # ``OH_RESOLVER_LABEL``, which each boot stores over ``resolver_label``.
    env_resolver_label: str | None = None


class ResolverLabelUpdate(BaseModel):
    resolver_label: str = Field(
        max_length=MAX_RESOLVER_LABEL_LENGTH, pattern=RESOLVER_LABEL_PATTERN
    )


class SetupGuideSteps(BaseModel):
    """Setup-guide steps done in the guide's organization, read from real data."""

    org_llm: bool = False
    git_provider: bool = False
    mcp_server: bool = False
    automation: bool = False
    invite: bool = False


class SetupStateResponse(BaseModel):
    """First-install wizard and setup-guide state for the signed-in user.

    Only the first Super Admin has a wizard and a guide; everyone else gets
    the defaults. ``guide_steps`` is set while the guide has an organization
    and is not dismissed.
    """

    wizard_pending: bool = False
    guide_org_id: str | None = None
    guide_dismissed: bool = False
    guide_steps: SetupGuideSteps | None = None


class SetupStateUpdate(BaseModel):
    """Fields left out are unchanged; a ``null`` ``guide_org_id`` clears it."""

    wizard_completed: bool = False
    guide_org_id: UUID | None = None
    guide_dismissed: bool = False


def _display_name(user: User) -> str | None:
    return display_name_for_user(
        user.git_user_name, user.email, display_name=user.display_name
    )


def _plain_llm_api_key(settings: object) -> str:
    """Read a LiteLLM key off settings without treating mocks as secrets."""
    agent_settings = getattr(settings, 'agent_settings', None)
    llm = getattr(agent_settings, 'llm', None)
    secret = getattr(llm, 'api_key', None)
    if secret is None or secret == '':
        return ''
    if isinstance(secret, SecretStr):
        return secret.get_secret_value()
    if isinstance(secret, str):
        return secret
    return ''


async def _admin_user_response(user: User) -> AdminUserResponse:
    """Rebuild the admin user payload from current membership rows."""
    membership_pairs = await OrgMemberStore.list_memberships_with_orgs(user.id)
    memberships: list[AdminMembershipResponse] = []
    for org_member, org in membership_pairs:
        role = await RoleStore.get_role_by_id(org_member.role_id)
        memberships.append(
            AdminMembershipResponse(
                org_id=str(org.id),
                org_name=org.name,
                role=role.name if role else 'member',
                status=org_member.status,
            )
        )
    memberships.sort(key=lambda membership: membership.org_name.lower())
    super_role = await RoleStore.get_role_by_id(user.role_id) if user.role_id else None
    return AdminUserResponse(
        user_id=str(user.id),
        email=user.email,
        name=_display_name(user),
        memberships=memberships,
        status='inactive' if user.is_disabled else 'active',
        is_super_admin=super_role is not None
        and super_role.name == RoleName.ADMIN.value,
    )


def _org_status(org: Org) -> OrgStatus:
    value = getattr(org, 'status', None) or 'active'
    return 'suspended' if value == 'suspended' else 'active'


async def _is_personal_workspace(org_id: UUID) -> bool:
    """A personal workspace shares its id with the user who owns it."""
    async with a_session_maker() as session:
        result = await session.execute(select(User.id).where(User.id == org_id))
        return result.scalar_one_or_none() is not None


def _ilike(column, term: str):
    return column.ilike(f'%{escape_ilike(term)}%', escape='\\')


@instance_admin_router.get(
    '/organizations',
    response_model=AdminOrgListResponse,
)
async def list_admin_organizations(
    page_id: PageIdQuery = None,
    limit: LimitQuery = DEFAULT_PAGE_SIZE,
    q: SearchQuery = None,
    include_personal: bool = True,
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminOrgListResponse:
    """List one page of organizations with member counts.

    ``q`` matches the organization name or contact email. A personal workspace
    shares its id with the user who owns it; ``include_personal=false`` leaves
    those out. Requires ``MANAGE_SUPER_ADMINS``.
    """
    offset = parse_page_offset(page_id)
    is_personal = exists(select(User.id).where(User.id == Org.id))
    filters = []
    if not include_personal:
        filters.append(~is_personal)
    if q:
        filters.append(or_(_ilike(Org.name, q), _ilike(Org.contact_email, q)))

    async with a_session_maker() as session:
        total = await session.scalar(select(func.count(Org.id)).where(*filters))
        rows = (
            await session.execute(
                select(Org, is_personal)
                .where(*filters)
                .order_by(Org.name, Org.id)
                .offset(offset)
                .limit(limit)
            )
        ).all()
        member_counts: dict[UUID, int] = {}
        if rows:
            member_counts = dict(
                (
                    await session.execute(
                        select(OrgMember.org_id, func.count())
                        .where(OrgMember.org_id.in_([org.id for org, _ in rows]))
                        .group_by(OrgMember.org_id)
                    )
                )
                .tuples()
                .all()
            )

    return AdminOrgListResponse(
        items=[
            AdminOrgResponse(
                id=str(org.id),
                name=org.name,
                contact_email=org.contact_email,
                contact_name=org.contact_name,
                member_count=member_counts.get(org.id, 0),
                is_personal=personal,
                has_sandbox_access_policy=(
                    org.allowed_sandbox_spec_names is not None
                    or org.default_sandbox_spec_name is not None
                ),
                status=_org_status(org),
            )
            for org, personal in rows
        ],
        **page_meta(total or 0, offset, limit),
    )


@instance_admin_router.patch(
    '/organizations/{org_id}',
    response_model=AdminOrgResponse,
)
async def update_admin_organization_status(
    request: Request,
    org_id: UUID,
    body: AdminOrgStatusUpdate,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminOrgResponse:
    """Suspend or resume an organization. Requires ``MANAGE_SUPER_ADMINS``."""
    if body.status == 'suspended' and await _is_personal_workspace(org_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot suspend a personal workspace',
        )

    previous = await audit_snapshot(OrgStore.get_org_by_id(org_id))
    try:
        org = await OrgStore.set_org_status(org_id, body.status)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if org is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='Organization not found'
        )

    member_count = await OrgMemberStore.get_org_members_count(org_id)
    if previous is None:
        # The organization as it was could not be read: name the status only.
        changes = [{'field': 'status'}]
    else:
        changes = field_changes(
            TARGET_ORG,
            {'status': _org_status(previous)},
            {'status': _org_status(org)},
        )
    if changes:
        await record_audit_event(
            request,
            user_id=caller_user_id,
            org_id=org_id,
            action=ORG_STATUS_CHANGED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_ORG,
            target_id=str(org_id),
            target_name=org.name,
            changes=changes,
        )
    logger.info(
        'admin:organizations:status',
        extra={
            'caller_user_id': caller_user_id,
            'org_id': str(org_id),
            'status': body.status,
        },
    )
    return AdminOrgResponse(
        id=str(org.id),
        name=org.name,
        contact_email=org.contact_email,
        contact_name=org.contact_name,
        member_count=member_count,
        is_personal=False,
        status=_org_status(org),
    )


@instance_admin_router.delete(
    '/organizations/{org_id}/sandbox-access',
    status_code=status.HTTP_204_NO_CONTENT,
)
async def reset_admin_organization_sandbox_access(
    request: Request,
    org_id: UUID,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> Response:
    """Remove a team's saved sandbox policy, even when org editing is disabled."""
    if await _is_personal_workspace(org_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, 'Cannot reset a personal workspace.'
        )
    async with a_session_maker() as session:
        # Locked first, so the policy read here is the one the reset removes.
        await sandbox_spec_access_store.lock_spec_policy_changes(session)
        previous = await sandbox_spec_access_store.get_org_spec_policy(session, org_id)
        if not await sandbox_spec_access_store.reset_org_spec_policy(session, org_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, 'Organization not found.')
        org_name = await session.scalar(select(Org.name).where(Org.id == org_id))
        await session.commit()
    # Both settings are columns of the org, so this is an update of the org.
    changes = field_changes(TARGET_ORG, _policy_values(previous), None)
    if changes:
        await record_audit_event(
            request,
            user_id=caller_user_id,
            org_id=org_id,
            action=ORG_UPDATED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_ORG,
            target_id=str(org_id),
            target_name=org_name,
            changes=changes,
        )
    logger.info(
        'org_sandbox_access:reset',
        extra={'caller_user_id': caller_user_id, 'org_id': str(org_id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _user_matches(term: str):
    """Match name or email, or the name of an organization the user is in."""
    return or_(
        _ilike(User.email, term),
        _ilike(User.git_user_name, term),
        _ilike(User.display_name, term),
        exists(
            select(OrgMember.user_id)
            .join(Org, Org.id == OrgMember.org_id)
            .where(OrgMember.user_id == User.id, _ilike(Org.name, term))
        ),
    )


def _pending_invitee_emails(term: str | None):
    """Distinct emails with a live invitation but no account yet, by email.

    Pending invitations only expire when someone touches them, so the date is
    checked too. ``expires_at`` is stored as naive UTC. Invitation emails are
    stored lower-cased.
    """
    email = func.lower(OrgInvitation.email)
    now = datetime.now(UTC).replace(tzinfo=None)
    query = (
        select(email.label('email'))
        .select_from(OrgInvitation)
        .join(Org, Org.id == OrgInvitation.org_id)
        .where(
            OrgInvitation.status == OrgInvitation.STATUS_PENDING,
            OrgInvitation.expires_at > now,
            ~exists(select(User.id).where(func.lower(User.email) == email)),
        )
        .group_by(email)
        .order_by(email)
    )
    if term:
        query = query.where(or_(_ilike(email, term), _ilike(Org.name, term)))
    return query


@instance_admin_router.get(
    '/directory/users',
    response_model=AdminUserListResponse,
)
async def list_admin_users(
    page_id: PageIdQuery = None,
    limit: LimitQuery = DEFAULT_PAGE_SIZE,
    q: SearchQuery = None,
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminUserListResponse:
    """List one page of users with org memberships.

    Accounts come first, ordered by email, followed by the people who were
    invited by email and have not signed up yet; one offset runs across both.
    ``q`` matches a user's name, email or organization name. Requires
    ``MANAGE_SUPER_ADMINS``.
    """
    offset = parse_page_offset(page_id)
    user_filters = [_user_matches(q)] if q else []
    invitee_query = _pending_invitee_emails(q)

    async with a_session_maker() as session:
        user_total = (
            await session.scalar(select(func.count(User.id)).where(*user_filters)) or 0
        )
        invitee_total = (
            await session.scalar(
                select(func.count()).select_from(invitee_query.subquery())
            )
            or 0
        )

        users: list[User] = []
        if offset < user_total:
            users = list(
                (
                    await session.execute(
                        select(User)
                        .options(joinedload(User.role))
                        .where(*user_filters)
                        .order_by(User.email, User.id)
                        .offset(offset)
                        .limit(limit)
                    )
                )
                .unique()
                .scalars()
            )

        invitee_emails: list[str] = []
        if len(users) < limit and invitee_total:
            invitee_emails = list(
                (
                    await session.execute(
                        invitee_query.offset(max(0, offset - user_total)).limit(
                            limit - len(users)
                        )
                    )
                ).scalars()
            )

        membership_rows = []
        if users:
            membership_rows = (
                await session.execute(
                    select(OrgMember, Org, Role)
                    .join(Org, Org.id == OrgMember.org_id)
                    .join(Role, Role.id == OrgMember.role_id)
                    .where(OrgMember.user_id.in_([user.id for user in users]))
                )
            ).all()
        invitation_rows = []
        if invitee_emails:
            invitation_rows = (
                await session.execute(
                    select(OrgInvitation, Org, Role)
                    .join(Org, Org.id == OrgInvitation.org_id)
                    .join(Role, Role.id == OrgInvitation.role_id)
                    .where(
                        func.lower(OrgInvitation.email).in_(invitee_emails),
                        OrgInvitation.status == OrgInvitation.STATUS_PENDING,
                        OrgInvitation.expires_at
                        > datetime.now(UTC).replace(tzinfo=None),
                    )
                )
            ).all()

    by_user: dict[UUID, list[AdminMembershipResponse]] = {}
    for org_member, org, role in membership_rows:
        by_user.setdefault(org_member.user_id, []).append(
            AdminMembershipResponse(
                org_id=str(org.id),
                org_name=org.name,
                role=role.name,
                status=org_member.status,
            )
        )

    items = [
        AdminUserResponse(
            user_id=str(user.id),
            email=user.email,
            name=_display_name(user),
            memberships=sorted(
                by_user.get(user.id, []), key=lambda m: m.org_name.lower()
            ),
            status='inactive' if user.is_disabled else 'active',
            is_super_admin=user.role is not None
            and user.role.name == RoleName.ADMIN.value,
        )
        for user in users
    ]

    # Each pending invitation is an ``invited`` membership of a row with no
    # ``User`` behind it.
    invited: dict[str, dict[str, AdminMembershipResponse]] = {}
    for invitation, org, role in invitation_rows:
        invited.setdefault(invitation.email.lower(), {}).setdefault(
            str(org.id),
            AdminMembershipResponse(
                org_id=str(org.id),
                org_name=org.name,
                role=role.name,
                status='invited',
            ),
        )
    for email in invitee_emails:
        items.append(
            AdminUserResponse(
                user_id=None,
                email=email,
                name=email.split('@', 1)[0],
                memberships=sorted(
                    invited.get(email, {}).values(), key=lambda m: m.org_name.lower()
                ),
                status='active',
            )
        )

    return AdminUserListResponse(
        items=items, **page_meta(user_total + invitee_total, offset, limit)
    )


@instance_admin_router.get(
    '/directory/users/{user_id}',
    response_model=AdminUserResponse,
)
async def get_admin_user(
    user_id: UUID,
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminUserResponse:
    """Read one user with org memberships. Requires ``MANAGE_SUPER_ADMINS``."""
    user = await UserStore.get_user_by_id(str(user_id))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )
    return await _admin_user_response(user)


@instance_admin_router.patch(
    '/directory/users/{user_id}',
    response_model=AdminUserResponse,
)
async def update_admin_user_status(
    request: Request,
    user_id: UUID,
    body: AdminUserStatusUpdate,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminUserResponse:
    """Disable or re-enable a user's sign-in, sessions and API keys.

    ``inactive`` blocks the user whatever organizations they are in;
    ``active`` restores access. Refuses with ``409`` to disable the last
    enabled Super Admin. Requires ``MANAGE_SUPER_ADMINS``.
    """
    if body.status == 'inactive' and str(user_id) == caller_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot suspend your own account',
        )

    user = await UserStore.get_user_by_id(str(user_id))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )

    disabled = body.status == 'inactive'
    await _operate(
        user_id, 'disable_user' if disabled else 'enable_user', caller_user_id
    )
    await _record_lifecycle(
        request,
        caller_user_id,
        USER_DISABLED if disabled else USER_ENABLED,
        str(user_id),
        user.email,
    )
    user.is_disabled = disabled

    logger.info(
        'admin:users:status',
        extra={
            'caller_user_id': caller_user_id,
            'target_user_id': str(user_id),
            'status': body.status,
        },
    )
    return await _admin_user_response(user)


@instance_admin_router.delete(
    '/directory/users/{user_id}',
    status_code=status.HTTP_200_OK,
)
async def delete_admin_user(
    request: Request,
    user_id: UUID,
    notify: bool = True,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> dict:
    """Delete a user's account and the data they own in every organization.

    Refuses with ``409`` if the user is the last owner of any team org or
    the last Super Admin, and with ``403`` for a service account: it is
    deleted with its org. The account and its rows go in one transaction.
    The personal workspace, the LiteLLM user and the Keycloak account are
    then removed best effort. Requires ``MANAGE_SUPER_ADMINS``.

    A best-effort "your account was deleted" email is sent to the user
    after the deletion succeeds, on by default; pass ``notify=false`` to
    skip it (e.g. for bulk/cleanup jobs). The address is captured before
    the row is removed, so the send can run after it. A Resend outage or a
    missing ``RESEND_API_KEY`` never blocks the deletion.
    """
    if str(user_id) == caller_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot delete your own account',
        )

    user = await UserStore.get_user_by_id(str(user_id))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )
    if user.account_type == ACCOUNT_TYPE_SERVICE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot delete a service account',
        )

    # Capture the address now: delete_user_and_owned_data removes the row,
    # and we only notify once the deletion has actually succeeded.
    notify_email = user.email if notify and user.email else None

    membership_pairs = await OrgMemberStore.list_memberships_with_orgs(user_id)
    team_memberships = [
        (member, org) for member, org in membership_pairs if org.id != user_id
    ]

    blocked: list[str] = []
    for member, org in team_memberships:
        role = await RoleStore.get_role_by_id(member.role_id)
        if role and role.name == ROLE_OWNER:
            if await OrgMemberService._is_last_owner(org.id, user_id):
                blocked.append(org.name)

    if blocked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=('Cannot delete user: last owner of ' + ', '.join(sorted(blocked))),
        )

    # Locks the Super Admin set, so two admins deleting each other cannot
    # leave the instance without one.
    revoked = await UserStore.revoke_super_admin(str(user_id))
    if revoked is SuperAdminRevokeResult.LAST_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Cannot delete the last Super Admin',
        )

    await UserStore.delete_user_and_owned_data(user_id)

    # The account is gone. A failure below only leaves an empty personal
    # workspace, a LiteLLM user or a Keycloak account behind.
    try:
        await OrgStore.delete_org_cascade(user_id)
    except Exception as exc:
        logger.warning(
            'admin:users:delete:personal_workspace_failed',
            extra={'target_user_id': str(user_id), 'error': str(exc)},
        )
    try:
        await LiteLlmManager.delete_user(str(user_id))
    except Exception as exc:
        logger.warning(
            'admin:users:delete:litellm_failed',
            extra={'target_user_id': str(user_id), 'error': str(exc)},
        )
    try:
        await TokenManager().delete_keycloak_user(str(user_id))
    except Exception as exc:
        logger.warning(
            'admin:users:delete:keycloak_failed',
            extra={'target_user_id': str(user_id), 'error': str(exc)},
        )

    # Best-effort notification, sent only after the deletion succeeded so a
    # refused (409/403) or failed request never tells the user their
    # account was deleted when it was not. resend.Emails.send is a blocking
    # HTTP call, so it runs in a thread to avoid stalling the event loop,
    # matching org_invitation_service / org_budget_service. A failure only
    # logs and never blocks the response.
    if notify_email:
        if not EmailService.is_configured():
            logger.warning(
                'admin:users:delete:notify_skipped_email_not_configured',
                extra={'target_user_id': str(user_id)},
            )
        else:
            try:
                await asyncio.to_thread(
                    EmailService.send_account_deletion_email, notify_email
                )
            except Exception as exc:
                logger.warning(
                    'admin:users:delete:notify_email_failed',
                    extra={'target_user_id': str(user_id), 'error': str(exc)},
                )

    await _record_lifecycle(
        request, caller_user_id, USER_DELETED, str(user_id), user.email
    )
    logger.info(
        'admin:users:delete',
        extra={'caller_user_id': caller_user_id, 'target_user_id': str(user_id)},
    )
    return {'message': 'User deleted', 'user_id': str(user_id)}


def _refuse_service_account_changes(org_names: list[str]) -> None:
    """Refuse to change or remove a ``service_account`` membership.

    Service accounts are not people; the directory does not manage them.
    """
    if org_names:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot change a service account in ' + ', '.join(sorted(org_names)),
        )


async def _remove_selected_memberships(user: User, org_ids: list[UUID]) -> None:
    """Remove the user from the selected team orgs, keeping the last owner.

    Refuses service account memberships.
    """
    selected = set(org_ids)
    if user.id in selected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot remove a user from their personal workspace',
        )
    membership_pairs = await OrgMemberStore.list_memberships_with_orgs(user.id)
    team_memberships = [
        (member, org) for member, org in membership_pairs if org.id in selected
    ]
    service_accounts: list[str] = []
    blocked: list[str] = []
    for member, org in team_memberships:
        role = await RoleStore.get_role_by_id(member.role_id)
        if role and role.name == ROLE_SERVICE_ACCOUNT:
            service_accounts.append(org.name)
        elif role and role.name == ROLE_OWNER:
            if await OrgMemberService._is_last_owner(org.id, user.id):
                blocked.append(org.name)
    _refuse_service_account_changes(service_accounts)
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=('Cannot remove user: last owner of ' + ', '.join(sorted(blocked))),
        )
    for _, org in team_memberships:
        await OrgMemberService.remove_member_with_cleanup(org.id, user.id)


async def _set_selected_roles(
    user: User,
    org_ids: list[UUID],
    role_name: str,
) -> None:
    """Change the role on existing memberships without adding new ones.

    Refuses service account memberships and demoting the last owner.
    """
    role = await RoleStore.get_role_by_name(role_name)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Role {role_name!r} not found',
        )
    selected = set(org_ids)
    membership_pairs = await OrgMemberStore.list_memberships_with_orgs(user.id)
    service_accounts: list[str] = []
    blocked: list[str] = []
    for member, org in membership_pairs:
        if org.id not in selected:
            continue
        current = await RoleStore.get_role_by_id(member.role_id)
        if current and current.name == ROLE_SERVICE_ACCOUNT:
            service_accounts.append(org.name)
        elif current and current.name == ROLE_OWNER and role_name != ROLE_OWNER:
            if await OrgMemberService._is_last_owner(org.id, user.id):
                blocked.append(org.name)
    _refuse_service_account_changes(service_accounts)
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=('Cannot change role: last owner of ' + ', '.join(sorted(blocked))),
        )
    for org_id in org_ids:
        existing = await OrgMemberStore.get_org_member(org_id, user.id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Membership not found',
            )
        await OrgMemberStore.update_user_role_in_org(org_id, user.id, role.id)


async def _add_selected_memberships(
    user: User,
    org_ids: list[UUID],
    role_name: str,
) -> None:
    """Add the user to each selected org that they are not already in.

    Refuses service accounts, which belong to one org only, and refuses to
    reactivate a suspended service account membership.
    """
    if user.account_type == ACCOUNT_TYPE_SERVICE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot add a service account to an organization',
        )
    role = await RoleStore.get_role_by_name(role_name)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Role {role_name!r} not found',
        )
    for org_id in org_ids:
        if await _is_personal_workspace(org_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Cannot add users to a personal workspace',
            )
        org = await OrgStore.get_org_by_id(org_id)
        if org is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Organization not found',
            )
        existing = await OrgMemberStore.get_org_member(org_id, user.id)
        if existing is not None:
            # A suspended or invited row is not access. Granting again
            # reactivates it at the chosen role instead of leaving them out.
            if existing.status != 'active':
                current = await RoleStore.get_role_by_id(existing.role_id)
                if current and current.name == ROLE_SERVICE_ACCOUNT:
                    _refuse_service_account_changes([org.name])
                await OrgMemberStore.update_user_role_in_org(
                    org_id, user.id, role.id, status='active'
                )
            continue
        settings = await OrgService.create_litellm_integration(org_id, str(user.id))
        await OrgMemberStore.add_user_to_org(
            org_id=org_id,
            user_id=user.id,
            role_id=role.id,
            llm_api_key=_plain_llm_api_key(settings),
            status='active',
        )


async def _record_membership_changes(
    request: Request,
    caller_user_id: str,
    user: User,
    org_ids: list[UUID],
    before: AdminUserResponse,
    after: AdminUserResponse,
) -> None:
    """Record what a groups update changed in each selected organization.

    Each event is stored under its organization. A membership that kept its
    role and status records nothing.
    """
    old = {membership.org_id: membership for membership in before.memberships}
    new = {membership.org_id: membership for membership in after.memberships}
    for org_id in dict.fromkeys(org_ids):
        was, now = old.get(str(org_id)), new.get(str(org_id))
        changed: list[tuple[str, str]] = []
        if was is None and now is not None:
            changed.append((ORG_MEMBER_ADDED, 'role'))
        elif was is not None and now is None:
            changed.append((ORG_MEMBER_REMOVED, 'role'))
        elif was is not None and now is not None:
            if was.role != now.role:
                changed.append((ORG_MEMBER_ROLE_CHANGED, 'role'))
            if was.status != now.status:
                changed.append((ORG_MEMBER_STATUS_CHANGED, 'status'))
        for action, field in changed:
            await record_audit_event(
                request,
                user_id=caller_user_id,
                org_id=org_id,
                action=action,
                category=CATEGORY_MEMBER,
                target_type=TARGET_ORG_MEMBER,
                target_id=str(user.id),
                target_name=user.email or str(user.id),
                changes=[
                    {
                        'field': field,
                        'old': getattr(was, field, None),
                        'new': getattr(now, field, None),
                    }
                ],
            )


@instance_admin_router.post(
    '/directory/users/{user_id}/groups',
    response_model=AdminUserResponse,
)
async def update_admin_user_groups(
    request: Request,
    user_id: UUID,
    body: AdminUserGroupsUpdate,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminUserResponse:
    """Change a user's membership in one or more organizations.

    ``suspend`` and ``resume`` update only the selected org rows.
    ``remove`` drops those memberships and still refuses to remove the
    last owner of an organization. ``add`` creates the missing memberships.
    ``set_role`` changes the role on existing memberships and refuses to
    demote the last owner. ``remove``, ``set_role`` and ``add`` refuse to
    change a service account membership, and ``add`` refuses to add a
    service account to another org.
    """
    user = await UserStore.get_user_by_id(str(user_id))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )

    before = await audit_snapshot(_admin_user_response(user))

    if body.action in ('suspend', 'resume'):
        membership_status = 'inactive' if body.action == 'suspend' else 'active'
        try:
            await OrgMemberStore.set_all_membership_statuses(
                user_id, membership_status, body.org_ids
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
    elif body.action == 'remove':
        await _remove_selected_memberships(user, body.org_ids)
    elif body.action == 'set_role':
        if body.role is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Role is required',
            )
        await _set_selected_roles(user, body.org_ids, body.role)
    else:
        await _add_selected_memberships(user, body.org_ids, body.role or ROLE_MEMBER)

    logger.info(
        'admin:users:groups',
        extra={
            'caller_user_id': caller_user_id,
            'target_user_id': str(user_id),
            'action': body.action,
            'org_ids': [str(org_id) for org_id in body.org_ids],
        },
    )
    after = await _admin_user_response(user)
    if before is not None:
        await _record_membership_changes(
            request, caller_user_id, user, body.org_ids, before, after
        )
    return after


@instance_admin_router.delete(
    '/organizations/{org_id}',
    status_code=status.HTTP_200_OK,
)
async def delete_admin_organization(
    request: Request,
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> dict:
    """Delete any organization as a super admin.

    Uses the same cleanup path as owner deletion, but authorization is the
    instance-level ``MANAGE_SUPER_ADMINS`` permission rather than org ownership.
    Personal workspaces are refused: deleting one can delete its user.
    """
    if await _is_personal_workspace(org_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot delete a personal workspace',
        )

    logger.info(
        'admin:organizations:delete',
        extra={'caller_user_id': user_id, 'org_id': str(org_id)},
    )
    # A membership is deleted with the organization: read the role first.
    actor_role = await audit_snapshot(get_user_org_role(user_id, org_id))
    try:
        deleted_org = await OrgService.delete_org_with_cleanup(
            user_id=user_id,
            org_id=org_id,
            allow_super_admin=True,
        )
    except OrgNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except OrgAuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except OrphanedUserError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except OrgDatabaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc

    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_DELETED,
        category=CATEGORY_ORGANIZATION,
        target_type=TARGET_ORG,
        target_id=str(org_id),
        target_name=deleted_org.name,
        org_name=deleted_org.name,
        actor_role=actor_role.name if actor_role else None,
    )
    return {
        'message': 'Organization deleted successfully',
        'organization': {
            'id': str(deleted_org.id),
            'name': deleted_org.name,
            'contact_name': deleted_org.contact_name,
            'contact_email': deleted_org.contact_email,
        },
    }


async def _record_settings_update(
    request: Request,
    caller_user_id: str,
    target_id: str,
    target_name: str,
    old: dict,
    new: dict,
) -> None:
    """Record the instance settings a request changed, if any."""
    changes = field_changes(TARGET_INSTANCE_SETTING, old, new)
    if changes:
        await record_audit_event(
            request,
            user_id=caller_user_id,
            # Instance-wide: the settings belong to no organization.
            org_id=None,
            action=INSTANCE_SETTINGS_UPDATED,
            category=CATEGORY_INSTANCE,
            target_type=TARGET_INSTANCE_SETTING,
            target_id=target_id,
            target_name=target_name,
            changes=changes,
        )


def _instance_settings_response(
    settings: InstanceSettings | None,
) -> InstanceSettingsResponse:
    if settings is None:
        return InstanceSettingsResponse()
    return InstanceSettingsResponse(
        company_name=settings.company_name, logo=settings.logo
    )


@instance_admin_router.get(
    '/instance-settings',
    response_model=InstanceSettingsResponse,
)
async def get_instance_settings(
    user_id: str | None = Depends(get_user_id),
) -> InstanceSettingsResponse:
    """Return the instance company name and logo. Any signed-in user can read them."""
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not authenticated',
        )
    async with a_session_maker() as session:
        settings = await session.get(InstanceSettings, 1)
    return _instance_settings_response(settings)


@instance_admin_router.patch(
    '/instance-settings',
    response_model=InstanceSettingsResponse,
)
async def update_instance_settings(
    request: Request,
    body: InstanceSettingsUpdate,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> InstanceSettingsResponse:
    """Update the instance company name and logo. Requires ``MANAGE_SUPER_ADMINS``."""
    changes = body.model_dump(exclude_unset=True)
    async with a_session_maker() as session:
        settings = await session.get(InstanceSettings, 1)
        if settings is None:
            settings = InstanceSettings(id=1)
            session.add(settings)
        previous = {field: getattr(settings, field) for field in changes}
        for field, value in changes.items():
            setattr(settings, field, value)
        await session.commit()

    await _record_settings_update(
        request,
        caller_user_id,
        'instance_settings',
        'Instance settings',
        previous,
        changes,
    )
    logger.info(
        'admin:instance_settings:update',
        extra={'caller_user_id': caller_user_id, 'fields': sorted(changes)},
    )
    return _instance_settings_response(settings)


class AutomationDeploymentTimeouts(BaseModel):
    default_run_duration: int = Field(strict=True, gt=0)
    max_run_duration: int = Field(strict=True, gt=0)


@instance_admin_router.get('/automation-deployment-timeouts')
async def get_automation_deployment_timeouts(
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AutomationDeploymentTimeouts | None:
    service_key = os.getenv('AUTOMATIONS_SERVICE_KEY', '').strip()
    if not AUTOMATION_SERVICE_URL or not service_key:
        return None

    try:
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=_AUTOMATION_CHECK_TIMEOUT_SECONDS
        ) as client:
            response = await client.get(
                f'{AUTOMATION_SERVICE_URL.rstrip("/")}/v1/service/deployment-timeouts',
                headers={'X-Service-API-Key': service_key},
            )
            response.raise_for_status()
            return AutomationDeploymentTimeouts.model_validate(response.json())
    except (httpx.HTTPError, ValueError) as exc:
        logger.info(
            'admin:automation_deployment_timeouts:unavailable',
            extra={'error_type': type(exc).__name__},
        )
        return None


@instance_admin_router.get(
    '/operational-settings', response_model=InstanceOperationalSettings
)
async def get_operational_settings(
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> InstanceOperationalSettings:
    return InstanceOperationalSettings.model_validate(await read_operational_settings())


@instance_admin_router.patch(
    '/operational-settings', response_model=InstanceOperationalSettings
)
async def patch_operational_settings(
    request: Request,
    body: InstanceOperationalSettings,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> InstanceOperationalSettings:
    previous = await audit_snapshot(read_operational_settings())
    try:
        result = await update_operational_settings(body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_input=False, include_context=False)[0]['msg'],
        ) from exc
    if previous is not None:
        await _record_settings_update(
            request,
            caller_user_id,
            'operational_settings',
            'Operational settings',
            previous,
            result.model_dump(exclude_none=True),
        )
    logger.info(
        'admin:operational_settings:update',
        extra={
            'caller_user_id': caller_user_id,
            'fields': sorted(body.model_fields_set),
        },
    )
    return result


def _resolver_label_response(resolver_label: str) -> ResolverLabelResponse:
    return ResolverLabelResponse(
        resolver_label=resolver_label, env_resolver_label=OH_RESOLVER_LABEL or None
    )


@instance_admin_router.get('/resolver-label', response_model=ResolverLabelResponse)
async def get_resolver_label(
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> ResolverLabelResponse:
    """Return the resolver label in use. Requires ``MANAGE_SUPER_ADMINS``."""
    return _resolver_label_response(await InstanceSettingsStore.get_resolver_label())


@instance_admin_router.put('/resolver-label', response_model=ResolverLabelResponse)
async def update_resolver_label(
    request: Request,
    body: ResolverLabelUpdate,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> ResolverLabelResponse:
    """Save the resolver label. Requires ``MANAGE_SUPER_ADMINS``.

    New issue and pull request events use it within seconds, with no restart.
    When ``OH_RESOLVER_LABEL`` is set, the next boot stores that value over it.
    """
    previous = await InstanceSettingsStore.replace_resolver_label(body.resolver_label)
    await _record_settings_update(
        request,
        caller_user_id,
        'resolver_label',
        'Resolver label',
        {'resolver_label': previous},
        {'resolver_label': body.resolver_label},
    )
    logger.info('admin:resolver_label:update', extra={'caller_user_id': caller_user_id})
    return _resolver_label_response(body.resolver_label)


async def _org_has_automation(org_id: UUID, request: Request) -> bool:
    """Ask the automation service whether the organization has an automation.

    Automations live in that service's own database. The caller's own
    credentials are forwarded, so the service authorizes them as it does for
    Agent Canvas.
    """
    if not AUTOMATION_SERVICE_URL:
        return False
    headers = {
        name: value
        for name in ('cookie', 'authorization')
        if (value := request.headers.get(name))
    }
    headers['X-Org-Id'] = str(org_id)
    try:
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=_AUTOMATION_CHECK_TIMEOUT_SECONDS
        ) as client:
            response = await client.get(
                f'{AUTOMATION_SERVICE_URL.rstrip("/")}/v1',
                params={'limit': 1},
                headers=headers,
            )
            response.raise_for_status()
            return response.json().get('total', 0) > 0
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(
            'admin:setup_state:automation_check_failed',
            extra={'org_id': str(org_id), 'error': str(exc)},
        )
        return False


async def _user_has_automation_git_account(
    session: AsyncSession, user_id: UUID
) -> bool:
    """Whether the user signed in with, or linked, a GitHub, GitLab or Bitbucket account.

    Keycloak sign-in and linking keep the account's tokens in ``auth_tokens``;
    OAuth v2 keeps them in ``oauth_tokens``, for the sign-in provider and for
    linked git providers alike. Only a stored row is checked, so loading the
    setup state never refreshes or deletes a token.
    """
    keycloak_token = await session.scalar(
        select(AuthTokens.id)
        .where(
            AuthTokens.keycloak_user_id == str(user_id),
            AuthTokens.identity_provider.in_(_AUTOMATION_GIT_PROVIDERS),
        )
        .limit(1)
    )
    if keycloak_token is not None:
        return True

    # ``provider_type`` lives inside the encrypted ``details`` blob, not a
    # plain column, so this can no longer be a single joined/filtered query
    # -- resolve the matching provider ids in Python first (the provider
    # table is tiny: one row per configured provider, not per user). Not
    # filtered by ``is_idp``: a git provider configured as the sign-in IDP
    # still counts, matching the pre-refactor query (which had no such
    # filter either).
    git_providers = await session.scalars(select(AuthProvider))
    automation_provider_ids = [
        provider.id
        for provider in git_providers
        if isinstance(provider.details, OAuthProviderDetails)
        and provider.details.provider_type.value in _AUTOMATION_GIT_PROVIDERS
    ]
    if not automation_provider_ids:
        return False

    oauth_v2_token = await session.scalar(
        select(OAuthToken.id)
        .where(
            OAuthToken.user_id == user_id,
            OAuthToken.oauth_provider_id.in_(automation_provider_ids),
        )
        .limit(1)
    )
    return oauth_v2_token is not None


def _has_git_mcp_server(server_names: Iterable[str]) -> bool:
    """Whether a GitHub, GitLab or Bitbucket MCP server is among ``server_names``."""
    return any(
        name == provider or name.startswith(f'{provider}_')
        for name in server_names
        for provider in _GIT_MCP_SERVER_NAMES
    )


async def _guide_steps(
    org_id: UUID,
    setup_user_id: UUID,
    request: Request,
    signup_link_minted_at: datetime | None,
) -> SetupGuideSteps:
    """Derive the guide's progress from what the organization really has."""
    # Pending invitations only expire when someone touches them, so check the
    # date too. ``expires_at`` is stored as naive UTC.
    now = datetime.now(UTC).replace(tzinfo=None)
    async with a_session_maker() as session:
        org = await session.get(Org, org_id)
        member = await session.scalar(
            select(OrgMember).where(
                OrgMember.org_id == org_id, OrgMember.user_id == setup_user_id
            )
        )
        member_count = await session.scalar(
            select(func.count())
            .select_from(OrgMember)
            .where(OrgMember.org_id == org_id)
        )
        pending_invitations = await session.scalar(
            select(func.count())
            .select_from(OrgInvitation)
            .where(
                OrgInvitation.org_id == org_id,
                OrgInvitation.status == OrgInvitation.STATUS_PENDING,
                OrgInvitation.expires_at > now,
            )
        )
        has_git_account = await _user_has_automation_git_account(session, setup_user_id)
    # Every org gets a Default profile seeded from its default model, so only
    # a profile someone saved counts as configuring an LLM.
    org_llm = org is not None and any(
        name != DEFAULT_LLM_PROFILE_NAME for name in load_llm_profiles(org).profiles
    )
    # MCP servers belong to each member, so these are the setup user's own.
    mcp_servers = member_mcp_config(member) if member is not None else {}
    return SetupGuideSteps(
        org_llm=org_llm,
        # A linked Git account, or that provider's MCP server with a personal
        # access token, is what the "Connect Git" step asks for (OHE-3901).
        git_provider=has_git_account or _has_git_mcp_server(mcp_servers),
        mcp_server=bool(mcp_servers),
        # A GitHub, GitLab or Bitbucket account already gives the setup user
        # that provider's built-in issue-to-PR workflow.
        automation=has_git_account or await _org_has_automation(org_id, request),
        # A sign-up link minted for a new address is an invitation too; it
        # has no row of its own, so ``create_signup_link`` stamps the instance.
        invite=(member_count or 0) > 1
        or (pending_invitations or 0) > 0
        or signup_link_minted_at is not None,
    )


async def _setup_state_response(
    settings: InstanceSettings | None, user_id: str, request: Request
) -> SetupStateResponse:
    if settings is None or str(settings.setup_user_id) != user_id:
        return SetupStateResponse()
    guide_steps = None
    if settings.guide_org_id and not settings.guide_dismissed:
        guide_steps = await _guide_steps(
            settings.guide_org_id,
            UUID(user_id),
            request,
            settings.signup_link_minted_at,
        )
    return SetupStateResponse(
        wizard_pending=not settings.wizard_completed,
        guide_org_id=str(settings.guide_org_id) if settings.guide_org_id else None,
        guide_dismissed=settings.guide_dismissed,
        guide_steps=guide_steps,
    )


@instance_admin_router.get(
    '/setup-state',
    response_model=SetupStateResponse,
)
async def get_setup_state(
    request: Request,
    user_id: str | None = Depends(get_user_id),
) -> SetupStateResponse:
    """Return the first-install state for the caller. Any signed-in user can read it."""
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not authenticated',
        )
    async with a_session_maker() as session:
        settings = await session.get(InstanceSettings, 1)
    return await _setup_state_response(settings, user_id, request)


@instance_admin_router.patch(
    '/setup-state',
    response_model=SetupStateResponse,
)
async def update_setup_state(
    body: SetupStateUpdate,
    request: Request,
    user_id: str | None = Depends(get_user_id),
) -> SetupStateResponse:
    """Update the first-install state. Only the first Super Admin can."""
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not authenticated',
        )
    changes = body.model_dump(exclude_unset=True)
    async with a_session_maker() as session:
        settings = await session.get(InstanceSettings, 1)
        if settings is None or str(settings.setup_user_id) != user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Only the first Super Admin can change the setup state',
            )
        guide_org_id = changes.get('guide_org_id')
        guide_org = (
            await session.get(Org, guide_org_id) if guide_org_id is not None else None
        )
        if guide_org_id is not None and guide_org is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Organization not found',
            )
        wizard_just_completed = (
            changes.get('wizard_completed') is True and not settings.wizard_completed
        )
        for field, value in changes.items():
            setattr(settings, field, value)
        await session.commit()
        if wizard_just_completed and guide_org is None and settings.guide_org_id:
            guide_org = await session.get(Org, settings.guide_org_id)

    logger.info(
        'admin:setup_state:update',
        extra={'caller_user_id': user_id, 'fields': sorted(changes)},
    )
    if wizard_just_completed:
        await _track_instance_setup_completed(user_id, settings, guide_org)
    return await _setup_state_response(settings, user_id, request)


async def _track_instance_setup_completed(
    user_id: str, settings: InstanceSettings, org: Org | None
) -> None:
    """Best-effort PostHog capture of the first-install wizard finishing.

    Records the company and organization names the Super Admin just chose on
    the event, on their person profile, and on the ``org`` group.
    """
    try:
        analytics = get_analytics_service()
        if not analytics:
            return
        ctx = await resolve_analytics_context(user_id)
        if org is not None:
            ctx.org_id = str(org.id)
        org_name = org.name if org is not None else None
        analytics.track_instance_setup_completed(
            ctx=ctx,
            company_name=settings.company_name,
            org_name=org_name,
            has_company_logo=settings.logo is not None,
        )
        analytics.set_person_properties(
            ctx=ctx,
            properties={
                'company_name': settings.company_name,
                'org_name': org_name,
                'org_id': ctx.org_id,
            },
        )
        if ctx.org_id:
            analytics.group_identify(
                ctx=ctx,
                group_type='org',
                group_key=ctx.org_id,
                properties={
                    'org_name': org_name,
                    'company_name': settings.company_name,
                    'setup_completed_at': datetime.now(UTC).isoformat(),
                },
            )
    except Exception:
        logger.exception('analytics:instance_setup_completed:failed', stack_info=True)
