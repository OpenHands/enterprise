"""Tests for the Resend-backed ``EmailService`` invitation email."""

from unittest.mock import MagicMock, patch

from server.constants import SIGNUP_LINK_EXPIRY_HOURS
from server.services import email_service
from server.services.email_service import EmailService


def test_invitation_email_states_the_shared_signup_link_expiry():
    resend = MagicMock()
    resend.Emails.send.return_value = {'id': 'msg-1'}

    with (
        patch.object(email_service, 'resend', resend, create=True),
        patch.object(EmailService, '_get_resend_client', return_value=True),
    ):
        EmailService.send_invitation_email(
            to_email='test@example.com',
            org_name='Acme Corp',
            inviter_name='John Doe',
            role_name='admin',
            invitation_token='inv-test-token',
            invitation_id=42,
        )

    html = resend.Emails.send.call_args.args[0]['html']
    assert f'expire in {SIGNUP_LINK_EXPIRY_HOURS} hours' in html
    assert '7 days' not in html
