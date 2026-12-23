"""Superadmin-only user lifecycle endpoints. Retry DELETE after a 503."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from server.auth.authorization import Permission, require_permission
from server.licensing.limits import UserLimitReachedError
from server.logger import logger
from server.services.admin_user_lifecycle_service import (
    AdminUserLifecycleService,
    LastSuperAdminError,
    LifecycleCleanupError,
    ServiceAccountDeleteError,
)
from server.services.audit_service import (
    CATEGORY_USER,
    TARGET_USER,
    USER_DISABLED,
    USER_ENABLED,
    record_audit_event,
)
from storage.user_data_cleanup import UserCleanupConflict

admin_user_router = APIRouter(prefix='/api/admin/users', tags=['Admin'])


class UserLifecycleResponse(BaseModel):
    user_id: str
    email: str | None = None


async def _operate(
    user_id: UUID, operation: str, caller_user_id: str
) -> UserLifecycleResponse:
    try:
        result = await getattr(AdminUserLifecycleService(), operation)(str(user_id))
    except (LastSuperAdminError, UserCleanupConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ServiceAccountDeleteError, UserLimitReachedError) as exc:
        raise HTTPException(403, str(exc)) from exc
    except LifecycleCleanupError as exc:
        raise HTTPException(503, str(exc)) from exc
    if result is None:
        raise HTTPException(404, 'User not found')
    logger.info(
        'admin_users:lifecycle',
        extra={
            'caller_user_id': caller_user_id,
            'target_user_id': str(user_id),
            'operation': operation,
        },
    )
    return UserLifecycleResponse(user_id=result.user_id, email=result.email)


async def _record_lifecycle(
    request: Request,
    caller_user_id: str,
    action: str,
    user_id: str,
    email: str | None,
) -> None:
    """Record that a Super Admin enabled, disabled or deleted an account."""
    await record_audit_event(
        request,
        user_id=caller_user_id,
        # Instance-wide: an account belongs to no organization.
        org_id=None,
        action=action,
        category=CATEGORY_USER,
        target_type=TARGET_USER,
        target_id=user_id,
        target_name=email or user_id,
    )


@admin_user_router.post('/{user_id}/disable')
async def disable_user(
    request: Request,
    user_id: UUID,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> UserLifecycleResponse:
    result = await _operate(user_id, 'disable_user', caller_user_id)
    await _record_lifecycle(
        request, caller_user_id, USER_DISABLED, result.user_id, result.email
    )
    return result


@admin_user_router.post('/{user_id}/enable')
async def enable_user(
    request: Request,
    user_id: UUID,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> UserLifecycleResponse:
    result = await _operate(user_id, 'enable_user', caller_user_id)
    await _record_lifecycle(
        request, caller_user_id, USER_ENABLED, result.user_id, result.email
    )
    return result
