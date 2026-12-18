"""Quota status, increase requests, and org-level quota management API."""

import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import (
    Permission,
    get_api_key_org_id_from_request,
    require_permission,
)
from server.auth.org_context import EFFECTIVE_ORG_ID, REJECT_X_ORG_ID_PATH_MISMATCH
from server.services.audit_service import (
    CATEGORY_ORGANIZATION,
    CATEGORY_USER,
    ORG_UPDATED,
    TARGET_ORG,
    TARGET_USER,
    USER_UPDATED,
    field_changes,
    record_audit_event,
)
from server.services.daily_sandbox_quota_service import (
    EXEMPT_LIMIT,
    DailySandboxQuotaService,
)
from server.services.quota_increase_request_service import (
    QuotaIncreaseRequestService,
)
from storage.database import a_session_maker
from storage.org import Org
from storage.quota_increase_request import QuotaIncreaseRequest
from storage.user import User

quota_router = APIRouter(
    prefix='/api/quota', tags=['Quota'], dependencies=get_dependencies()
)
# REJECT_X_ORG_ID_PATH_MISMATCH is a no-op on the routes here that carry no
# ``{org_id}`` segment, so it can be attached once at the router level.
quota_admin_router = APIRouter(
    prefix='/api/admin/quota',
    tags=['Admin'],
    dependencies=[*get_dependencies(), REJECT_X_ORG_ID_PATH_MISMATCH],
)


class QuotaStatusResponse(BaseModel):
    daily_limit: int | None
    used_today: int
    remaining: int | None
    reset_at: str
    work_email: str | None
    work_email_verified: bool
    latest_request_status: str | None
    latest_request_requested_limit: int | None


class CreateQuotaIncreaseRequest(BaseModel):
    work_email: str
    requested_limit: int
    reason: str | None = None


class QuotaIncreaseRequestResponse(BaseModel):
    id: int
    status: str
    work_email: str
    baseline_limit: int
    requested_limit: int
    reason: str | None
    created_at: str


class VerifyQuotaIncreaseResponse(BaseModel):
    status: str
    daily_limit: int


@quota_router.get('/status', response_model=QuotaStatusResponse)
async def get_quota_status(
    user_id: str = Depends(get_user_id),
    effective_org_id: UUID = EFFECTIVE_ORG_ID,
) -> QuotaStatusResponse:
    """Return the authenticated user's daily sandbox quota status.

    Scoped to the request's effective org (``X-Org-Id`` / API-key binding),
    so a user in several orgs sees the quota of the org they are actually
    working in.
    """
    async with a_session_maker() as session:
        quota_service = DailySandboxQuotaService(session)
        status_result = await quota_service.get_status(user_id, effective_org_id)

        request_service = QuotaIncreaseRequestService(session)
        latest = await request_service.get_latest_for_user(user_id)

        user = await session.scalar(select(User).where(User.id == UUID(user_id)))

    return QuotaStatusResponse(
        daily_limit=status_result.daily_limit,
        used_today=status_result.used_today,
        remaining=status_result.remaining,
        reset_at=status_result.reset_at,
        work_email=user.work_email if user else None,
        work_email_verified=(
            user.work_email_verified_at is not None if user else False
        ),
        latest_request_status=latest.status if latest else None,
        latest_request_requested_limit=latest.requested_limit if latest else None,
    )


@quota_router.post('/increase-request', status_code=status.HTTP_410_GONE)
async def create_quota_increase_request() -> None:
    """The self-service quota request flow has moved to the external form."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail='Quota increase requests must be submitted through the external form.',
    )


@quota_router.get('/verify', status_code=status.HTTP_410_GONE)
async def verify_quota_increase() -> None:
    """Legacy self-service verification is no longer available."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail='Quota increase requests must be submitted through the external form.',
    )


@quota_admin_router.get('/requests', response_model=list[QuotaIncreaseRequestResponse])
async def list_pending_quota_requests(
    _: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> list[QuotaIncreaseRequestResponse]:
    """List all pending quota increase requests (admin only)."""
    async with a_session_maker() as session:
        service = QuotaIncreaseRequestService(session)
        requests = await service.list_pending_requests()

    return [
        QuotaIncreaseRequestResponse(
            id=r.id,
            status=r.status,
            work_email=r.work_email,
            baseline_limit=r.baseline_limit,
            requested_limit=r.requested_limit,
            reason=r.reason,
            created_at=r.created_at.isoformat() if r.created_at else '',
        )
        for r in requests
    ]


async def _record_user_quota(
    request: Request,
    caller_user_id: str,
    user_id: UUID,
    email: str | None,
    old: int | None,
    new: int | None,
) -> None:
    """Record a change of a user's global daily sandbox limit, if it changed."""
    changes = field_changes(
        TARGET_USER, {'daily_sandbox_limit': old}, {'daily_sandbox_limit': new}
    )
    if changes:
        await record_audit_event(
            request,
            user_id=caller_user_id,
            # Instance-wide: the limit applies in every organization.
            org_id=None,
            action=USER_UPDATED,
            category=CATEGORY_USER,
            target_type=TARGET_USER,
            target_id=str(user_id),
            target_name=email or str(user_id),
            changes=changes,
        )


@quota_admin_router.post(
    '/requests/{request_id}/approve', response_model=QuotaIncreaseRequestResponse
)
async def approve_quota_request(
    request_id: int,
    http_request: Request,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> QuotaIncreaseRequestResponse:
    """Approve a quota increase request (admin only)."""
    async with a_session_maker() as session:
        # Read for the audit log: the user of a request that is still pending,
        # with the limit the approval replaces. Approving again changes nothing.
        pending = (
            await session.execute(
                select(User.id, User.email, User.daily_sandbox_limit)
                .join(QuotaIncreaseRequest, QuotaIncreaseRequest.user_id == User.id)
                .where(
                    QuotaIncreaseRequest.id == request_id,
                    QuotaIncreaseRequest.status == QuotaIncreaseRequest.STATUS_PENDING,
                )
            )
        ).one_or_none()
        service = QuotaIncreaseRequestService(session)
        request = await service.approve_request(
            request_id=request_id,
            approved_by_user_id=caller_user_id,
        )

    if pending:
        await _record_user_quota(
            http_request,
            caller_user_id,
            pending.id,
            pending.email,
            pending.daily_sandbox_limit,
            request.requested_limit,
        )
    return QuotaIncreaseRequestResponse(
        id=request.id,
        status=request.status,
        work_email=request.work_email,
        baseline_limit=request.baseline_limit,
        requested_limit=request.requested_limit,
        reason=request.reason,
        created_at=request.created_at.isoformat() if request.created_at else '',
    )


@quota_admin_router.post(
    '/requests/{request_id}/reject', response_model=QuotaIncreaseRequestResponse
)
async def reject_quota_request(
    request_id: int,
    _: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> QuotaIncreaseRequestResponse:
    """Reject a pending quota increase request (admin only).

    Gives admins a way to clear a pending request without granting it,
    unblocking the user to submit a new one.
    """
    async with a_session_maker() as session:
        service = QuotaIncreaseRequestService(session)
        request = await service.reject_request(request_id=request_id)

    return QuotaIncreaseRequestResponse(
        id=request.id,
        status=request.status,
        work_email=request.work_email,
        baseline_limit=request.baseline_limit,
        requested_limit=request.requested_limit,
        reason=request.reason,
        created_at=request.created_at.isoformat() if request.created_at else '',
    )


def _send_verification_email(email: str, token: str) -> None:
    """Send a verification email with the signed link.

    Uses the existing Resend EmailService. Logs and swallows errors so
    the request is still persisted even if email delivery fails.
    """
    try:
        from server.services.email_service import EmailService

        if not EmailService.is_configured():
            logger.warning(
                'Email service not configured; skipping quota verification email'
            )
            return

        web_host = (
            os.environ.get('WEB_HOST', 'https://app.all-hands.dev').strip().rstrip('/')
        )
        if not web_host.startswith(('http://', 'https://')):
            web_host = f'https://{web_host}'
        verify_url = f'{web_host}/api/quota/verify?token={token}'

        import resend

        resend.api_key = os.environ.get('RESEND_API_KEY')
        from_email = os.environ.get(
            'RESEND_FROM_EMAIL', 'OpenHands <no-reply@openhands.dev>'
        )
        resend.Emails.send(
            {
                'from': from_email,
                'to': [email],
                'subject': 'Verify your OpenHands quota increase request',
                'html': f"""
                <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                    <p>Hi,</p>
                    <p>You requested an increase to your daily sandbox quota on OpenHands.</p>
                    <p>Click the button below to verify your work email and activate your new limit:</p>
                    <p style="margin: 30px 0;">
                        <a href="{verify_url}"
                           style="background-color: #c9b974; color: #0D0F11; padding: 8px 16px;
                                  text-decoration: none; border-radius: 8px; display: inline-block;
                                  font-size: 14px; font-weight: 600;">
                            Verify Email & Activate Quota
                        </a>
                    </p>
                    <p style="color: #666; font-size: 14px;">
                        Or copy and paste this link into your browser:<br>
                        <a href="{verify_url}" style="color: #c9b974; font-weight: 600;">{verify_url}</a>
                    </p>
                    <p style="color: #666; font-size: 14px;">
                        This link expires in 1 hour.
                    </p>
                    <p style="color: #666; font-size: 14px;">
                        If you didn't request this, you can safely ignore this email.
                    </p>
                    <hr style="border: none; border-top: 1px solid #eee; margin: 30px 0;">
                    <p style="color: #999; font-size: 12px;">
                        Best,<br>The OpenHands Team
                    </p>
                </div>
                """,
            }
        )
        logger.info('Quota verification email sent', extra={'email': email})
    except Exception:
        logger.exception(
            'Failed to send quota verification email', extra={'email': email}
        )


async def _capture_quota_event(
    user_id: str, work_email: str, requested_limit: int
) -> None:
    """Capture a PostHog event and set work_email as a person property."""
    try:
        from openhands.analytics import get_analytics_service, resolve_analytics_context

        analytics = get_analytics_service()
        if analytics is None:
            return

        ctx = await resolve_analytics_context(user_id)
        # Set work_email as a person property
        analytics.set_person_properties(ctx, {'work_email': work_email})
        # Capture the request event
        analytics.capture(
            ctx,
            event='quota increase requested',
            properties={
                'work_email': work_email,
                'requested_limit': requested_limit,
            },
        )
    except Exception:
        logger.exception('Failed to capture quota increase analytics event')


class OrgQuotaUpdateRequest(BaseModel):
    daily_sandbox_limit: int | None = Field(
        description=(
            'NULL to inherit the deployment default, -1 to exempt the org '
            'entirely, or a positive integer for an org-specific limit.'
        ),
    )

    @field_validator('daily_sandbox_limit')
    @classmethod
    def _reject_meaningless_limits(cls, value: int | None) -> int | None:
        """Allow only NULL, the exemption sentinel, and positive limits.

        0 and values below -1 are rejected rather than stored: they are not
        meaningful quotas, but they resolve to a limit the org can never
        satisfy, silently blocking every member with no error anywhere. A
        mistyped '-11' for '-1' would otherwise do the exact opposite of the
        intended exemption.
        """
        if value is None or value == EXEMPT_LIMIT or value > 0:
            return value
        raise ValueError(
            f'daily_sandbox_limit must be null (inherit), {EXEMPT_LIMIT} '
            f'(exempt), or a positive integer; got {value}'
        )


class OrgQuotaResponse(BaseModel):
    org_id: str
    org_name: str
    daily_sandbox_limit: int | None


@quota_admin_router.put('/orgs/{org_id}/quota', response_model=OrgQuotaResponse)
async def set_org_quota(
    org_id: UUID,
    body: OrgQuotaUpdateRequest,
    request: Request,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> OrgQuotaResponse:
    """Set or clear an org-level daily sandbox limit override.

    Requires the instance-level ``MANAGE_ORG_QUOTA`` permission, which is
    granted only to the superadmin super role. Going through
    ``require_permission`` (rather than checking the super role inline) also
    enforces the API-key organization binding, so a key bound to one org
    cannot edit another org's quota.

    Set to -1 to exempt the org entirely (unlimited).
    Set to NULL to inherit the deployment default.
    Set to a positive integer for an org-specific limit.
    """
    async with a_session_maker() as session:
        org = await session.scalar(select(Org).where(Org.id == org_id))
        if org is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='Organization not found',
            )
        previous_limit = org.daily_sandbox_limit
        org.daily_sandbox_limit = body.daily_sandbox_limit
        await session.commit()

        # The limit is a column of the org, so this is an update of the org.
        changes = field_changes(
            TARGET_ORG,
            {'daily_sandbox_limit': previous_limit},
            {'daily_sandbox_limit': body.daily_sandbox_limit},
        )
        if changes:
            await record_audit_event(
                request,
                user_id=caller_user_id,
                org_id=org_id,
                action=ORG_UPDATED,
                category=CATEGORY_ORGANIZATION,
                target_type=TARGET_ORG,
                target_id=str(org_id),
                target_name=org.name,
                changes=changes,
            )
        logger.info(
            'org_quota:set',
            extra={
                'caller_user_id': caller_user_id,
                'org_id': str(org.id),
                'daily_sandbox_limit': org.daily_sandbox_limit,
                'exempt': org.daily_sandbox_limit == EXEMPT_LIMIT,
            },
        )

        return OrgQuotaResponse(
            org_id=str(org.id),
            org_name=org.name,
            daily_sandbox_limit=org.daily_sandbox_limit,
        )


class UserQuotaUpdateRequest(OrgQuotaUpdateRequest):
    daily_sandbox_limit: int | None = Field(
        strict=True,
        le=2147483647,
        description=(
            'NULL to inherit the organization or deployment default, -1 to '
            'exempt the user entirely, or a positive integer for a user-specific limit.'
        ),
    )


class UserQuotaResponse(BaseModel):
    user_id: str
    daily_sandbox_limit: int | None


@quota_admin_router.get('/users/{user_id}/quota', response_model=UserQuotaResponse)
async def get_user_quota(
    user_id: UUID,
    request: Request,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> UserQuotaResponse:
    """Read the stored global override rather than the resolved effective limit."""
    if await get_api_key_org_id_from_request(request) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Organization-bound API keys cannot read global user quotas',
        )
    async with a_session_maker() as session:
        user = await session.scalar(select(User).where(User.id == user_id))
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='User not found',
            )
        return UserQuotaResponse(
            user_id=str(user.id), daily_sandbox_limit=user.daily_sandbox_limit
        )


@quota_admin_router.put('/users/{user_id}/quota', response_model=UserQuotaResponse)
async def set_user_quota(
    user_id: UUID,
    body: UserQuotaUpdateRequest,
    request: Request,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_ORG_QUOTA)),
) -> UserQuotaResponse:
    """Set or clear a user's global override without a quota increase request.

    Requires instance superadmin permission and cookie or unbound API-key
    authentication: an org-bound key must not change a cross-org setting.
    This does not verify the user's work email or change request statuses.
    """
    if await get_api_key_org_id_from_request(request) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Organization-bound API keys cannot change global user quotas',
        )

    async with a_session_maker() as session:
        user = await session.scalar(select(User).where(User.id == user_id))
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='User not found',
            )
        previous_limit = user.daily_sandbox_limit
        user.daily_sandbox_limit = body.daily_sandbox_limit
        await session.commit()

        await _record_user_quota(
            request,
            caller_user_id,
            user.id,
            user.email,
            previous_limit,
            body.daily_sandbox_limit,
        )
        logger.info(
            'user_quota:set',
            extra={
                'caller_user_id': caller_user_id,
                'user_id': str(user.id),
                'daily_sandbox_limit': user.daily_sandbox_limit,
                'exempt': user.daily_sandbox_limit == EXEMPT_LIMIT,
            },
        )

        return UserQuotaResponse(
            user_id=str(user.id),
            daily_sandbox_limit=user.daily_sandbox_limit,
        )
