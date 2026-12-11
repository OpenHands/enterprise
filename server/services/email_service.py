"""Email service for sending transactional emails via Resend."""

import os

try:
    import resend

    RESEND_AVAILABLE = True
except ImportError:
    RESEND_AVAILABLE = False

from openhands.app_server.utils.logger import openhands_logger as logger

DEFAULT_FROM_EMAIL = 'OpenHands <no-reply@openhands.dev>'
DEFAULT_WEB_HOST = 'https://app.all-hands.dev'


class EmailService:
    """Service for sending transactional emails."""

    @staticmethod
    def _get_resend_client() -> bool:
        """Initialize and return the Resend client.

        Returns:
            bool: True if client is ready, False otherwise
        """
        if not RESEND_AVAILABLE:
            logger.warning('Resend library not installed, skipping email')
            return False

        resend_api_key = os.environ.get('RESEND_API_KEY')
        if not resend_api_key:
            logger.warning('RESEND_API_KEY not configured, skipping email')
            return False

        resend.api_key = resend_api_key
        return True

    @staticmethod
    def is_configured() -> bool:
        """Whether transactional email delivery is configured.

        Mirrors the checks in _get_resend_client without logging, so callers
        can surface "email is not configured" to users instead of letting
        invitations fail silently.
        """
        return RESEND_AVAILABLE and bool(os.environ.get('RESEND_API_KEY'))

    @staticmethod
    def build_invitation_url(invitation_token: str) -> str:
        """Build the absolute acceptance URL for an invitation token.

        WEB_HOST may be configured as a bare hostname (the OHE chart sets it
        that way), so normalize to an https URL before composing the link.
        """
        web_host = os.environ.get('WEB_HOST', DEFAULT_WEB_HOST).strip().rstrip('/')
        if not web_host:
            web_host = DEFAULT_WEB_HOST
        if not web_host.startswith(('http://', 'https://')):
            web_host = f'https://{web_host}'
        return (
            f'{web_host}/api/organizations/members/invite/accept'
            f'?token={invitation_token}'
        )

    @staticmethod
    def send_invitation_email(
        to_email: str,
        org_name: str,
        inviter_name: str,
        role_name: str,
        invitation_token: str,
        invitation_id: int,
    ) -> None:
        """Send an organization invitation email.

        Args:
            to_email: Recipient's email address
            org_name: Name of the organization
            inviter_name: Display name of the person who sent the invite
            role_name: Role being offered (e.g., 'member', 'admin')
            invitation_token: The secure invitation token
            invitation_id: The invitation ID for logging
        """
        if not EmailService._get_resend_client():
            return

        invitation_url = EmailService.build_invitation_url(invitation_token)

        from_email = os.environ.get('RESEND_FROM_EMAIL', DEFAULT_FROM_EMAIL)

        params = {
            'from': from_email,
            'to': [to_email],
            'subject': f"You're invited to join {org_name} on OpenHands",
            'html': f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <p>Hi,</p>

                <p><strong>{inviter_name}</strong> has invited you to join <strong>{org_name}</strong> on OpenHands as a <strong>{role_name}</strong>.</p>

                <p>Click the button below to accept the invitation:</p>

                <p style="margin: 30px 0;">
                    <a href="{invitation_url}"
                       style="background-color: #c9b974; color: #0D0F11; padding: 8px 16px;
                              text-decoration: none; border-radius: 8px; display: inline-block;
                              font-size: 14px; font-weight: 600;">
                        Accept Invitation
                    </a>
                </p>

                <p style="color: #666; font-size: 14px;">
                    Or copy and paste this link into your browser:<br>
                    <a href="{invitation_url}" style="color: #c9b974; font-weight: 600;">{invitation_url}</a>
                </p>

                <p style="color: #666; font-size: 14px;">
                    This invitation will expire in 7 days.
                </p>

                <p style="color: #666; font-size: 14px;">
                    If you weren't expecting this invitation, you can safely ignore this email.
                </p>

                <hr style="border: none; border-top: 1px solid #eee; margin: 30px 0;">

                <p style="color: #999; font-size: 12px;">
                    Best,<br>
                    The OpenHands Team
                </p>
            </div>
            """,
        }

        try:
            response = resend.Emails.send(params)
            logger.info(
                'Invitation email sent',
                extra={
                    'invitation_id': invitation_id,
                    'email': to_email,
                    'response_id': response.get('id') if response else None,
                },
            )
        except Exception:
            logger.exception(
                'Failed to send invitation email',
                extra={
                    'invitation_id': invitation_id,
                    'email': to_email,
                },
                stack_info=True,
            )
            raise

    @staticmethod
    def send_account_deletion_email(to_email: str) -> None:
        """Notify a user that their account and data have been deleted.

        Best-effort: failures are logged, not raised, so a mail outage never
        blocks a Super Admin deletion. Returns without sending when Resend is
        not configured, matching ``send_invitation_email``'s guard.
        """
        if not EmailService._get_resend_client():
            return

        from_email = os.environ.get('RESEND_FROM_EMAIL', DEFAULT_FROM_EMAIL)

        params = {
            'from': from_email,
            'to': [to_email],
            'subject': 'Your OpenHands account has been deleted',
            'html': """
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <p>Your OpenHands account has been successfully deleted, along
                with its associated data, including your personal workspace,
                conversations, stored credentials, and linked identities.</p>

                <hr style="border: none; border-top: 1px solid #eee; margin: 30px 0;">

                <p style="color: #999; font-size: 12px;">
                    Best,<br>
                    The OpenHands Team
                </p>
            </div>
            """,
        }

        try:
            response = resend.Emails.send(params)
            logger.info(
                'Account deletion email sent',
                extra={
                    'email': to_email,
                    'response_id': response.get('id') if response else None,
                },
            )
        except Exception:
            logger.exception(
                'Failed to send account deletion email',
                extra={'email': to_email},
                stack_info=True,
            )

    @staticmethod
    def send_promotional_credits_email(to_email: str, amount: float) -> None:
        """Notify a user that promotional credits were added to their workspace.

        Best-effort: failures are logged, not raised, so a mail outage never
        blocks the credit grant. Returns without sending when Resend is not
        configured, matching ``send_account_deletion_email``'s guard.
        """
        if not EmailService._get_resend_client():
            return

        from_email = os.environ.get('RESEND_FROM_EMAIL', DEFAULT_FROM_EMAIL)
        amount_str = f'${amount:.0f}'

        params = {
            'from': from_email,
            'to': [to_email],
            'subject': f'{amount_str} in free credits added to your OpenHands account',
            'html': f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <p>Hi,</p>

                <p><strong>{amount_str}</strong> in free credits has been added to your
                OpenHands personal workspace, so you can try the platform without adding
                a payment method.</p>

                <p style="color: #666; font-size: 14px;">
                    Credits are applied automatically once you accept the terms of service.
                    You can track your usage from your workspace settings.
                </p>

                <hr style="border: none; border-top: 1px solid #eee; margin: 30px 0;">

                <p style="color: #999; font-size: 12px;">
                    Best,<br>
                    The OpenHands Team
                </p>
            </div>
            """,
        }

        try:
            response = resend.Emails.send(params)
            logger.info(
                'Promotional credits email sent',
                extra={
                    'email': to_email,
                    'amount': amount,
                    'response_id': response.get('id') if response else None,
                },
            )
        except Exception:
            logger.exception(
                'Failed to send promotional credits email',
                extra={'email': to_email, 'amount': amount},
                stack_info=True,
            )

