"""API routes for organization invitations."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse

from openhands.analytics import get_analytics_service
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.routes.idp import signup_link_url_for_invitation
from server.routes.org_invitation_models import (
    AcceptInvitationRequest,
    AcceptInvitationResponse,
    BatchInvitationResponse,
    EmailMismatchError,
    InsufficientPermissionError,
    InvitationCreate,
    InvitationExpiredError,
    InvitationFailure,
    InvitationInvalidError,
    InvitationResponse,
    PendingInvitationsResponse,
    UserAlreadyMemberError,
)
from server.services.audit_service import (
    CATEGORY_MEMBER,
    ORG_INVITATION_REVOKED,
    ORG_MEMBER_INVITED,
    TARGET_ORG_INVITATION,
    record_audit_event,
    record_invitation_accepted,
)
from server.services.org_invitation_service import OrgInvitationService
from server.services.smtp_email_service import SMTPEmailService
from server.utils.rate_limit_utils import (
    RATE_LIMIT_ORG_INVITATION_USER_SECONDS,
    check_rate_limit_by_user_id,
)
from storage.default_org_service import get_default_org_config
from storage.org_invitation import OrgInvitation
from storage.org_invitation_store import OrgInvitationStore
from storage.org_store import OrgStore
from storage.role_store import RoleStore

# Router for invitation operations on an organization (requires org_id).
# Every route under this prefix has ``{org_id}`` in its path, so we
# attach REJECT_X_ORG_ID_PATH_MISMATCH at the router level — a request
# with a conflicting ``X-Org-Id`` is rejected before any handler runs.
invitation_router = APIRouter(
    prefix='/api/organizations/{org_id}/members',
    dependencies=[REJECT_X_ORG_ID_PATH_MISMATCH],
)

# Router for accepting invitations (no org_id in path; the target org
# is encoded in the invitation token). X-Org-Id has no meaning here
# and must not influence which invitation is accepted, so the guard
# is intentionally NOT attached.
accept_router = APIRouter(prefix='/api/organizations/members/invite')


@invitation_router.post(
    '/invite',
    response_model=BatchInvitationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_invitation(
    org_id: UUID,
    invitation_data: InvitationCreate,
    request: Request,
    user_id: str = Depends(get_user_id),
):
    """Create organization invitations for multiple email addresses.

    Sends emails to invitees with secure links to join the organization.
    Supports batch invitations - some may succeed while others fail.

    Permission rules:
    - Only owners and admins can create invitations
    - Admins can only invite with 'member' or 'admin' role (not 'owner')
    - Owners can invite with any role

    Args:
        org_id: Organization UUID
        invitation_data: Invitation details (emails array, role)
        request: FastAPI request
        user_id: Authenticated user ID (from dependency)

    Returns:
        BatchInvitationResponse: Lists of successful and failed invitations

    Raises:
        HTTPException 400: Invalid role or organization not found
        HTTPException 403: User lacks permission to invite
        HTTPException 429: Rate limit exceeded
    """
    # Rate limit invitation creation per user (default: 6s between requests, i.e.
    # 10 invitations per minute; configurable via
    # RATE_LIMIT_ORG_INVITATION_USER_SECONDS).
    await check_rate_limit_by_user_id(
        request=request,
        key_prefix='org_invitation_create',
        user_id=user_id,
        user_rate_limit_seconds=RATE_LIMIT_ORG_INVITATION_USER_SECONDS,
    )

    try:
        successful, failed = await OrgInvitationService.create_invitations_batch(
            org_id=org_id,
            emails=[str(email) for email in invitation_data.emails],
            role_name=invitation_data.role,
            inviter_id=UUID(user_id),
        )
        for invitation in successful:
            await record_audit_event(
                request,
                user_id=user_id,
                org_id=org_id,
                action=ORG_MEMBER_INVITED,
                category=CATEGORY_MEMBER,
                target_type=TARGET_ORG_INVITATION,
                target_id=str(invitation.id),
                target_name=invitation.email,
                changes=[
                    {'field': 'role', 'old': None, 'new': invitation_data.role.lower()}
                ],
            )

        logger.info(
            'Batch organization invitations created',
            extra={
                'org_id': str(org_id),
                'total_emails': len(invitation_data.emails),
                'successful': len(successful),
                'failed': len(failed),
                'inviter_id': user_id,
            },
        )

        # Analytics: track team members invited
        try:
            analytics = get_analytics_service()
            if analytics and user_id:
                from openhands.analytics.analytics_context import AnalyticsContext
                from storage.user_store import UserStore

                user_obj = await UserStore.get_user_by_id(user_id)
                ctx = AnalyticsContext(
                    user_id=user_id,
                    consented=user_obj.user_consents_to_analytics is True
                    if user_obj
                    else False,
                    org_id=str(org_id),
                    user=user_obj,
                )
                analytics.track_team_members_invited(
                    ctx=ctx,
                    invited_count=len(invitation_data.emails),
                    successful_count=len(successful),
                    failed_count=len(failed),
                    role=invitation_data.role,
                )
        except Exception:
            logger.exception('analytics:team_members_invited:failed', stack_info=True)

        successful_responses = [
            await InvitationResponse.from_invitation(inv) for inv in successful
        ]
        return BatchInvitationResponse(
            successful=successful_responses,
            failed=[
                InvitationFailure(email=email, error=error) for email, error in failed
            ],
            email_delivery_configured=SMTPEmailService.is_configured(),
        )

    except InsufficientPermissionError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except Exception as e:
        logger.exception(
            'Unexpected error creating batch invitations',
            extra={
                'org_id': str(org_id),
            },
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='An unexpected error occurred',
        ) from e


@invitation_router.get(
    '/invite',
    response_model=PendingInvitationsResponse,
)
async def list_pending_invitations(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.INVITE_USER_TO_ORGANIZATION)),
):
    """List an organization's pending invitations, including invite links.

    Gated on the invite permission (admins/owners): responses include each
    invitation's acceptance link so inviters can share it directly when no
    email provider is configured.
    """
    try:
        from storage.org_invitation_store import OrgInvitationStore

        invitations = await OrgInvitationStore.get_pending_invitations_for_org(org_id)
        items = [await InvitationResponse.from_invitation(inv) for inv in invitations]
        return PendingInvitationsResponse(
            items=items,
            email_delivery_configured=SMTPEmailService.is_configured(),
            auto_add_enabled=await _org_auto_adds_users(org_id),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            'Error listing pending invitations',
            extra={'org_id': str(org_id)},
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to list pending invitations',
        )


async def _org_auto_adds_users(org_id: UUID) -> bool:
    """Whether sign-in alone already makes users members of this org."""
    config = get_default_org_config()
    if not (config.enabled and config.auto_add_users):
        return False
    default_org = await OrgStore.get_default_org()
    return default_org is not None and default_org.id == org_id


@invitation_router.delete(
    '/invite/{invitation_id}',
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_invitation(
    request: Request,
    org_id: UUID,
    invitation_id: int,
    user_id: str = Depends(require_permission(Permission.INVITE_USER_TO_ORGANIZATION)),
):
    """Revoke a pending invitation, invalidating its token and invite link.

    Gated on the invite permission (admins/owners), same as creating and
    listing invitations.

    Raises:
        HTTPException 404: Unknown invitation, or it belongs to another org
        HTTPException 409: Invitation is not pending (already accepted/expired)
    """
    try:
        revoked = await OrgInvitationService.revoke_invitation(org_id, invitation_id)
    except InvitationInvalidError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except Exception:
        logger.exception(
            'Error revoking invitation',
            extra={'org_id': str(org_id), 'invitation_id': invitation_id},
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to revoke invitation',
        )

    if revoked is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Invitation not found',
        )
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_INVITATION_REVOKED,
        category=CATEGORY_MEMBER,
        target_type=TARGET_ORG_INVITATION,
        target_id=str(revoked.id),
        target_name=revoked.email,
    )


@accept_router.get('/accept')
async def accept_invitation_redirect(
    token: str,
    request: Request,
):
    """Redirect invitation acceptance to the frontend, or to IDP onboarding.

    This endpoint is accessed via the link in the invitation email.
    It redirects to the home page with the invitation token, allowing the
    frontend to handle the acceptance flow once the user is signed in.

    This approach works with SameSite='strict' cookies because:
    - Cross-site navigation (clicking email link) doesn't send cookies
    - But same-origin POST requests (from frontend) DO send cookies

    When sign-in runs through the integrated password IDP, an invitee with
    no account yet could never get past it (account creation there is
    admin-only), so a pending invitation for such an email is redirected to
    that IDP's set-password form instead, which accepts the invitation once
    the password is set. See ``signup_link_url_for_invitation``.

    Args:
        token: The invitation token from the email link
        request: FastAPI request

    Returns:
        RedirectResponse: Redirect to home page with invitation_token query
        param, or to the integrated IDP's set-password form
    """
    base_url = str(request.base_url).rstrip('/')

    try:
        invitation = await OrgInvitationStore.get_invitation_by_token(token)
        if (
            invitation is not None
            and invitation.status == OrgInvitation.STATUS_PENDING
            and not OrgInvitationStore.is_token_expired(invitation)
        ):
            signup_url = await signup_link_url_for_invitation(
                request, invitation.email, token, invitation.expires_at
            )
            if signup_url:
                logger.info(
                    'Invitation accept: redirecting new user to IDP sign-up',
                    extra={'token_prefix': token[:10] + '...'},
                )
                return RedirectResponse(signup_url, status_code=302)
    except Exception:
        # The frontend flow below is always a safe fallback, so failing to
        # resolve the IDP detour must not break the invitation link.
        logger.exception(
            'Invitation accept: failed to resolve IDP sign-up detour',
            extra={'token_prefix': token[:10] + '...'},
            stack_info=True,
        )

    logger.info(
        'Invitation accept: redirecting to frontend for acceptance',
        extra={'token_prefix': token[:10] + '...'},
    )

    return RedirectResponse(f'{base_url}/?invitation_token={token}', status_code=302)


@accept_router.post('/accept', response_model=AcceptInvitationResponse)
async def accept_invitation(
    request: Request,
    request_data: AcceptInvitationRequest,
    user_id: str = Depends(get_user_id),
):
    """Accept an organization invitation via authenticated POST request.

    This endpoint is called by the frontend after displaying the acceptance modal.
    Requires authentication - cookies are sent because this is a same-origin request.

    Args:
        request: FastAPI request
        request_data: Contains the invitation token
        user_id: Authenticated user ID (from dependency)

    Returns:
        AcceptInvitationResponse: Success response with organization details

    Raises:
        HTTPException 400: Invalid or expired token
        HTTPException 403: Email mismatch
        HTTPException 409: User already a member
    """
    token = request_data.token

    try:
        invitation = await OrgInvitationService.accept_invitation(token, UUID(user_id))
        await record_invitation_accepted(request, user_id, invitation)

        # Get organization and role details for response
        org = await OrgStore.get_org_by_id(invitation.org_id)
        role = await RoleStore.get_role_by_id(invitation.role_id)

        logger.info(
            'Invitation accepted via API',
            extra={
                'token_prefix': token[:10] + '...',
                'user_id': user_id,
                'org_id': str(invitation.org_id),
            },
        )

        return AcceptInvitationResponse(
            success=True,
            org_id=str(invitation.org_id),
            org_name=org.name if org else '',
            role=role.name if role else '',
        )

    except InvitationExpiredError:
        logger.warning(
            'Invitation accept failed: expired',
            extra={'token_prefix': token[:10] + '...', 'user_id': user_id},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='invitation_expired',
        )

    except InvitationInvalidError as e:
        logger.warning(
            'Invitation accept failed: invalid',
            extra={
                'token_prefix': token[:10] + '...',
                'user_id': user_id,
                'error': str(e),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='invitation_invalid',
        ) from e

    except UserAlreadyMemberError:
        logger.info(
            'Invitation accept: user already member',
            extra={'token_prefix': token[:10] + '...', 'user_id': user_id},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='already_member',
        )

    except EmailMismatchError as e:
        logger.warning(
            'Invitation accept failed: email mismatch',
            extra={
                'token_prefix': token[:10] + '...',
                'user_id': user_id,
                'error': str(e),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='email_mismatch',
        ) from e

    except Exception as e:
        logger.exception(
            'Unexpected error accepting invitation via API',
            extra={
                'token_prefix': token[:10] + '...',
                'user_id': user_id,
            },
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='An unexpected error occurred',
        ) from e
