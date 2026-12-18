"""Instance-level super-admin management.

Exposes a small, explicit API for managing *super admins* — users whose
``user.role_id`` references the ``admin`` role row and therefore hold the
instance-level ``superadmin`` super role (see ``server.auth.authorization``
for the super-role model).

Every endpoint here is gated by the dedicated
``Permission.MANAGE_SUPER_ADMINS`` permission, which is granted **only** to
the ``superadmin`` super role — no org-scoped role can reach these routes.
In other words: only a super admin can create or remove other super admins.

Safety invariants:
  * The API refuses to remove the **last** remaining super admin (enforced
    atomically in ``UserStore.revoke_super_admin``), so an installation can
    never be locked out of instance administration.
  * The API also refuses to let a super admin revoke *their own* access via
    ``DELETE /api/admin/super-admins/{user_id}`` -- even when other super
    admins exist -- so nobody can accidentally lock themselves out and file
    a support ticket to get back in. Another super admin must perform the
    revocation.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import joinedload

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import (
    Permission,
    RoleName,
    get_user_super_role,
    has_permission,
    require_permission,
)
from server.auth.constants import ENABLE_SUPER_ADMIN
from server.constants import DEPLOYMENT_MODE, USER_PROVISIONING_ENABLED
from server.routes.admin_pagination import (
    DEFAULT_PAGE_SIZE,
    LimitQuery,
    PageIdQuery,
    PageMeta,
    page_meta,
    parse_page_offset,
)
from server.routes.admin_users import _operate, _record_lifecycle
from server.services.audit_service import (
    CATEGORY_INSTANCE,
    SUPER_ADMIN_GRANTED,
    SUPER_ADMIN_REVOKED,
    TARGET_USER,
    USER_DELETED,
    audit_snapshot,
    record_audit_event,
)
from storage.database import a_session_maker
from storage.user import User
from storage.user_store import SuperAdminRevokeResult, UserStore

super_admin_router = APIRouter(prefix='/api/admin/super-admins', tags=['Admin'])


async def _list_access_guard(
    request: Request,
    user_id: str | None = Depends(get_user_id),
) -> str:
    """Auth guard for ``list_super_admins`` (OHE-3196).

    Any authenticated user may list super-admins, so non-superadmins can
    discover who their instance administrators are, when either:

    - ``USER_PROVISIONING_ENABLED`` is on (managed-users / enterprise mode), or
    - ``ENABLE_SUPER_ADMIN`` is on and ``DEPLOYMENT_MODE`` is ``self_hosted``
      (the Super Admin dashboard flag is also on in multi-tenant cloud, where
      the roster must stay hidden from other tenants).

    Otherwise the listing stays superadmin-only via ``MANAGE_SUPER_ADMINS``.

    The settings are read at request time (not import time) so tests can flip
    them by patching this module's constants.
    """
    if USER_PROVISIONING_ENABLED or (
        ENABLE_SUPER_ADMIN and DEPLOYMENT_MODE == 'self_hosted'
    ):
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='User not authenticated',
            )
        return user_id
    # Flag off: defer to the full permission check (handles 401 + 403 and
    # the org/super-role resolution). ``require_permission`` returns a
    # closure; call it directly with the already-resolved request/user_id.
    return await require_permission(Permission.MANAGE_SUPER_ADMINS)(
        request=request, user_id=user_id
    )


class GrantSuperAdminRequest(BaseModel):
    """Identify the user to promote to super admin.

    Provide exactly one of ``user_id`` or ``email``. ``email`` is a
    convenience for installers/operators who key on email rather than the
    Keycloak ``sub``; it is resolved to a user id before the grant.
    """

    user_id: str | None = Field(
        default=None,
        description='Target user id (Keycloak sub / UUID string).',
    )
    email: str | None = Field(
        default=None,
        description='Target user email. Resolved to a user id before granting.',
    )

    @model_validator(mode='after')
    def _exactly_one_identifier(self) -> 'GrantSuperAdminRequest':
        if bool(self.user_id) == bool(self.email):
            raise ValueError('Provide exactly one of "user_id" or "email".')
        return self


class SuperAdminResponse(BaseModel):
    """A single super admin."""

    user_id: str
    email: str | None = None


class SuperAdminListResponse(PageMeta):
    """One page of the current super admins."""

    items: list[SuperAdminResponse]


def _to_response(user) -> SuperAdminResponse:
    return SuperAdminResponse(user_id=str(user.id), email=user.email)


def _is_super_admin(user: User | None) -> bool:
    return (
        user is not None
        and user.role is not None
        and user.role.name == RoleName.ADMIN.value
    )


async def _find_user(user_id: UUID) -> User | None:
    """The user with their super role, read for the audit log."""
    async with a_session_maker() as session:
        return await session.get(User, user_id, options=[joinedload(User.role)])


async def _audit(
    request: Request, user_id: str, action: str, target_id: str, email: str | None
) -> None:
    await record_audit_event(
        request,
        user_id=user_id,
        # Instance-wide: the super role belongs to no organization.
        org_id=None,
        action=action,
        category=CATEGORY_INSTANCE,
        target_type=TARGET_USER,
        target_id=target_id,
        target_name=email or target_id,
    )


class SuperAdminStatusResponse(BaseModel):
    """Whether the authenticated caller holds the instance-level super-admin role."""

    is_super_admin: bool


@super_admin_router.get('/me', response_model=SuperAdminStatusResponse)
async def get_my_super_admin_status(
    user_id: str | None = Depends(get_user_id),
) -> SuperAdminStatusResponse:
    """Let any authenticated user learn whether *they* are a super admin.

    Unlike every other endpoint in this module, this is not gated by
    ``MANAGE_SUPER_ADMINS`` -- it only discloses the caller's own status,
    which is self-information, not an instance-admin capability. The
    frontend uses it to decide whether to show instance-wide admin
    affordances (e.g. the org-members page's "all users" view, reachable
    regardless of organization selection) without requiring the caller to
    already be a member of an organization.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='User not authenticated',
        )
    super_role = await get_user_super_role(user_id)
    is_super_admin = bool(
        super_role
        and has_permission(super_role, Permission.MANAGE_SUPER_ADMINS, is_super=True)
    )
    return SuperAdminStatusResponse(is_super_admin=is_super_admin)


@super_admin_router.get('', response_model=SuperAdminListResponse)
async def list_super_admins(
    page_id: PageIdQuery = None,
    limit: LimitQuery = DEFAULT_PAGE_SIZE,
    _: str = Depends(_list_access_guard),
) -> SuperAdminListResponse:
    """List the current super admins, one page at a time.

    Auth is flag-gated (OHE-3196): when ``USER_PROVISIONING_ENABLED`` is on,
    or ``ENABLE_SUPER_ADMIN`` is on in a self-hosted install, any authenticated
    user may call this so non-superadmins can discover their instance
    administrators. Otherwise it requires ``MANAGE_SUPER_ADMINS``
    (superadmin-only), as before.
    """
    offset = parse_page_offset(page_id)
    users, total = await UserStore.list_super_admins_paginated(
        offset=offset, limit=limit
    )
    return SuperAdminListResponse(
        items=[_to_response(u) for u in users],
        **page_meta(total, offset, limit),
    )


@super_admin_router.post(
    '',
    response_model=SuperAdminResponse,
    status_code=status.HTTP_201_CREATED,
)
async def grant_super_admin(
    request: Request,
    body: GrantSuperAdminRequest,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> SuperAdminResponse:
    """Grant the super-admin role to an existing user.

    Idempotent: granting to a user who is already a super admin succeeds and
    returns their record. Requires ``MANAGE_SUPER_ADMINS``.
    """
    if body.email:
        target = await UserStore.get_user_by_email(body.email)
        if target is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='No user found with that email',
            )
        target_user_id = str(target.id)
    else:
        # Validator guarantees exactly one of user_id/email is truthy, so
        # (email falsy) implies user_id is a non-empty string here. Branch on
        # truthiness -- not ``is not None`` -- to stay consistent with the
        # validator, otherwise an empty-string ``email`` would wrongly take
        # the email branch and 404.
        target_user_id = body.user_id  # type: ignore[assignment]

    try:
        # Read first: a grant to a current super admin records nothing.
        previous = await audit_snapshot(_find_user(UUID(target_user_id)))
        user = await UserStore.grant_super_admin(target_user_id)
    except ValueError as exc:
        # Malformed user_id (not a UUID) or missing seeded admin role.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )

    if not _is_super_admin(previous):
        await _audit(
            request, caller_user_id, SUPER_ADMIN_GRANTED, target_user_id, user.email
        )
    logger.info(
        'super_admins:grant',
        extra={'caller_user_id': caller_user_id, 'target_user_id': target_user_id},
    )
    return _to_response(user)


@super_admin_router.delete('/{user_id}', response_model=SuperAdminResponse)
async def revoke_super_admin(
    request: Request,
    user_id: str,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> SuperAdminResponse:
    """Revoke the super-admin role from another user.

    Refuses with ``403 Forbidden`` if the caller targets their own user id --
    self-revocation is never allowed, regardless of how many other super
    admins exist, so a super admin can never accidentally lock themselves
    out (and then need a support call to get back in). Ask another super
    admin to revoke your access instead.

    Refuses with ``409 Conflict`` if the target is the only remaining super
    admin. Requires ``MANAGE_SUPER_ADMINS``.
    """
    if user_id == caller_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Cannot revoke your own super admin access',
        )
    try:
        result = await UserStore.revoke_super_admin(user_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    if result is SuperAdminRevokeResult.NOT_FOUND:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
        )
    if result is SuperAdminRevokeResult.NOT_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='User is not a super admin',
        )
    if result is SuperAdminRevokeResult.LAST_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Cannot remove the last remaining super admin',
        )

    target = await audit_snapshot(_find_user(UUID(user_id)))
    await _audit(
        request,
        caller_user_id,
        SUPER_ADMIN_REVOKED,
        user_id,
        target.email if target else None,
    )
    logger.info(
        'super_admins:revoke',
        extra={'caller_user_id': caller_user_id, 'target_user_id': user_id},
    )
    return SuperAdminResponse(user_id=user_id)


# ── Instance-wide user directory ("no organization selected") ─────────────
#
# Powers the org-members page's "all users" view: when a super admin has no
# organization selected (e.g. they aren't a member of any -- see
# ``server.routes.orgs.list_user_orgs``, which only returns memberships),
# the frontend falls back to this instead of ``GET /{org_id}/members``.

admin_users_router = APIRouter(prefix='/api/admin/users', tags=['Admin'])


class AdminUserResponse(BaseModel):
    """A single instance user, for the "no organization selected" admin view."""

    user_id: str
    email: str | None = None
    is_super_admin: bool = False


class AdminUserPage(BaseModel):
    """Paginated response for ``GET /api/admin/users``."""

    items: list[AdminUserResponse]
    current_page: int = 1
    per_page: int = 10


def _to_admin_user_response(user: User) -> AdminUserResponse:
    is_super_admin = user.role is not None and user.role.name == RoleName.ADMIN.value
    return AdminUserResponse(
        user_id=str(user.id), email=user.email, is_super_admin=is_super_admin
    )


@admin_users_router.get('', response_model=AdminUserPage)
async def list_all_users(
    page_id: Annotated[
        str | None,
        Query(title='Optional offset (as a string) from a previous page'),
    ] = None,
    limit: Annotated[
        int, Query(title='The max number of results in the page', gt=0, le=100)
    ] = 10,
    email: Annotated[
        str | None,
        Query(
            title='Filter users by partial, case-insensitive email match',
            min_length=1,
            max_length=255,
        ),
    ] = None,
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> AdminUserPage:
    """List every user on the instance, regardless of organization.

    Requires ``MANAGE_SUPER_ADMINS`` (super-admin only) -- this is the
    instance-wide counterpart to ``GET /{org_id}/members``.
    """
    offset = 0
    if page_id is not None:
        try:
            offset = int(page_id)
            if offset < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Invalid page_id format',
            )

    users, _has_more = await UserStore.list_users_paginated(
        offset=offset, limit=limit, email_filter=email
    )
    current_page = (offset // limit) + 1
    return AdminUserPage(
        items=[_to_admin_user_response(u) for u in users],
        current_page=current_page,
        per_page=limit,
    )


@admin_users_router.get('/count', response_model=int)
async def count_all_users(
    email: Annotated[
        str | None,
        Query(
            title='Filter users by partial, case-insensitive email match',
            min_length=1,
            max_length=255,
        ),
    ] = None,
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> int:
    """Count every user on the instance, regardless of organization."""
    return await UserStore.count_users(email_filter=email)


@admin_users_router.delete('/{user_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    request: Request,
    user_id: UUID,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> None:
    """Delete an account after transferring shared resources and removing its personal workspace."""
    result = await _operate(user_id, 'delete_user', caller_user_id)
    await _record_lifecycle(
        request, caller_user_id, USER_DELETED, result.user_id, result.email
    )
